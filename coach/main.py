"""Entry point: wires config, store, tools, agent, Telegram and the scheduler."""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from dataclasses import dataclass

import httpx
from telegram.error import InvalidToken
from telegram.ext import Application
from telegram.request import HTTPXRequest

from .agent import Agent
from .config import Config, load_config
from .health import AgentFailure, HealthMonitor
from .journal import Journal
from .scheduler import Scheduler, render_prompt
from .store import Store
from .telegram_io import TelegramFrontEnd, send_plain
from .tools import ToolContext, build_coach_server


@dataclass
class Runtime:
    cfg: Config
    store: Store
    agent: Agent
    app: Application | None = None
    scheduler: Scheduler | None = None
    frontend: TelegramFrontEnd | None = None
    health: HealthMonitor | None = None


def build_runtime(cfg: Config, journal=None) -> Runtime:
    store = Store(cfg.db_path)
    if journal is None and cfg.journal is not None:
        journal = Journal(cfg.journal, cfg.timezone)
    server = build_coach_server(ToolContext(store=store, tz=cfg.timezone,
                                            default_chat_id=cfg.default_chat_id, journal=journal))
    agent = Agent(cfg, store, server, journal)
    health = HealthMonitor(cfg, agent=agent)
    if journal is not None:
        journal.health = health
    return Runtime(cfg=cfg, store=store, agent=agent, health=health)


def telegram_request(cfg: Config, pool_size: int) -> HTTPXRequest:
    """HTTP client for the Telegram Bot API, with configurable timeouts, proxy and IPv4-only mode."""
    extra = {}
    if cfg.tg_ipv4_only:
        # Binding to 0.0.0.0 makes every connection IPv4: avoids hangs on hosts whose IPv6
        # route is advertised but broken (Python, unlike curl, does not fall back quickly).
        extra["transport"] = httpx.AsyncHTTPTransport(local_address="0.0.0.0")
    return HTTPXRequest(
        connection_pool_size=pool_size,
        connect_timeout=cfg.tg_connect_timeout,
        read_timeout=cfg.tg_read_timeout,
        write_timeout=cfg.tg_read_timeout,
        pool_timeout=cfg.tg_connect_timeout,
        proxy=cfg.tg_proxy,
        httpx_kwargs=extra or None,
    )


def run() -> None:
    ap = argparse.ArgumentParser(description="Telegram training coach agent")
    ap.add_argument("-c", "--config", default=None,
                    help="Default: $COACH_CONFIG, ./config.yaml, or /etc/coach-agent/config.yaml")
    ap.add_argument("--ask", help="Ask one question on the console and exit (no Telegram)")
    ap.add_argument("--job", help="Render and run a job once, print the result, and exit (no Telegram)")
    ap.add_argument("--check", action="store_true",
                    help="Check connectors, Telegram and the journal, print the result, and exit")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # APScheduler logs "executed successfully" whenever a job function returns, even when the job
    # aborted; our own "completed" / "ABORTED" / "INCOMPLETE" lines are the authoritative ones.
    logging.getLogger("apscheduler.executors").setLevel(logging.WARNING)

    cfg = load_config(args.config)
    rt = build_runtime(cfg)

    if args.check:
        sys.exit(asyncio.run(_check(rt)))
    if args.ask or args.job:
        asyncio.run(_console(rt, args))
        return

    app = (Application.builder().token(cfg.telegram_token)
           .request(telegram_request(cfg, pool_size=8))
           .get_updates_request(telegram_request(cfg, pool_size=1))
           .build())
    rt.app = app
    rt.health.sender = lambda chat_id, text: send_plain(app.bot, chat_id, text)
    rt.frontend = TelegramFrontEnd(app, rt)
    rt.scheduler = Scheduler(rt)

    async def post_init(_: Application) -> None:
        await rt.frontend.register_commands()
        rt.scheduler.start()

    app.post_init = post_init
    # bootstrap_retries=-1: keep retrying the initial connection (e.g. network not up yet at boot)
    # instead of exiting after the first timeout.
    try:
        app.run_polling(allowed_updates=["message"], drop_pending_updates=True, bootstrap_retries=-1)
    except InvalidToken:
        # Telegram itself is the alert channel, so this can only go to the log.
        problem = rt.health.fixes.telegram_token()
        logging.critical("%s %s", problem.title, problem.fix)
        sys.exit(78)  # EX_CONFIG: the unit's RestartPreventExitStatus stops a restart loop


async def _check(rt: Runtime) -> int:
    """Report the health of every external resource; exit status 1 if anything is wrong."""
    bad = 0
    statuses = await rt.agent.mcp_status(rt.cfg.health.required_mcp_servers,
                                         rt.cfg.health.preflight_timeout_seconds)
    for name in rt.cfg.health.required_mcp_servers:
        status, error = statuses.get(name, ("missing", None))
        print(f"MCP {name}: {status}" + (f" ({error})" if error else ""))
        if status != "connected":
            bad += 1
            print("\n" + rt.health.fixes.mcp(name, status, error).message() + "\n")
    try:
        app = Application.builder().token(rt.cfg.telegram_token).request(telegram_request(rt.cfg, 1)).build()
        async with app:
            me = await app.bot.get_me()
            hook = await app.bot.get_webhook_info()
        print(f"Telegram: ok (@{me.username})" + (f", but a webhook is set: {hook.url}" if hook.url else ""))
        bad += bool(hook.url)
    except Exception as e:  # noqa: BLE001
        bad += 1
        from .health import classify_exception
        print("Telegram: FAILED\n" + classify_exception(e, rt.health.fixes, "telegram bot").message())
    if rt.agent.journal:
        try:
            rows = await rt.agent.journal.recent_rows()
            print(f"Journal: ok ({len(rows)} recent rows)")
        except Exception as e:  # noqa: BLE001
            bad += 1
            from .health import classify_exception
            print("Journal: FAILED\n" + classify_exception(e, rt.health.fixes, "google journal").message())
    else:
        print("Journal: not configured")
    print("Anthropic API: not checked here (it costs a request); --ask tests it.")
    return 1 if bad else 0


async def _console(rt: Runtime, args) -> None:
    """Smoke-test the agent and MCP wiring without Telegram."""
    if args.ask:
        prompt, model = args.ask, None
    else:
        job = next(j for j in rt.cfg.jobs if j.name == args.job)
        prompt = render_prompt(rt.cfg, job, attempt=job.max_retries)
        model = job.model
    try:
        reply = await rt.agent.ask(prompt, model=model, continue_session=False, kind="console")
    except AgentFailure as e:
        print(e.problem.message())
        sys.exit(1)
    print(reply.text)
    print(f"\n--- session {reply.session_id}, turns {reply.num_turns}, cost US${reply.cost_usd or 0:.4f}")


if __name__ == "__main__":
    run()
