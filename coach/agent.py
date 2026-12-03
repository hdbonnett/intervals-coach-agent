"""Thin wrapper around the Claude Agent SDK: builds options, keeps per-chat sessions."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ClaudeSDKError,
    ResultError,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    query,
)

from .config import Config
from .health import AgentFailure, Fixes, classify_api_error
from .store import Store

log = logging.getLogger(__name__)


@dataclass
class AgentReply:
    text: str
    session_id: str | None
    cost_usd: float | None
    num_turns: int | None
    is_error: bool = False
    # Successful calls to journal-logged tools: (short tool name, input arguments)
    writes: list[tuple[str, dict]] = field(default_factory=list)
    # Successful tool calls per MCP server, e.g. {"intervals": 5}
    tool_calls: dict[str, int] = field(default_factory=dict)
    duration_s: float = 0.0


class Agent:
    def __init__(self, cfg: Config, store: Store, coach_server, journal=None):
        self.cfg = cfg
        self.store = store
        self.coach_server = coach_server
        self.journal = journal
        self.fixes = Fixes(cfg)
        self._locks: dict[int, asyncio.Lock] = {}
        cfg.workdir.mkdir(parents=True, exist_ok=True)

    @property
    def required_servers(self) -> list[str]:
        return list(self.cfg.health.required_mcp_servers) if self.cfg.health else []

    def lock_for(self, chat_id: int) -> asyncio.Lock:
        return self._locks.setdefault(chat_id, asyncio.Lock())

    # ------------------------------------------------------------------
    def system_prompt(self, journal_text: str = "") -> str:
        cfg = self.cfg
        base = (cfg.resolve(cfg.system_prompt_file).read_text()
                .replace("{{ATHLETE_NAME}}", cfg.athlete_name)
                .replace("{{LANGUAGE}}", cfg.language)
                .replace("{{TIMEZONE}}", cfg.timezone.key))
        parts = [base]
        for name in cfg.context_files:
            f = cfg.resolve(name)
            if f.exists():
                parts.append(f"\n\n# Context: {f.stem}\n\n{f.read_text()}")
        notes = self.store.list_notes()
        if notes:
            parts.append("\n\n# Notes saved from earlier chats (athlete-stated)\n"
                         + "\n".join(f"- (#{i}) {t}" for i, t in notes))
        if journal_text:
            parts.append(journal_text)
        return "".join(parts)

    def _options(self, model: str | None, resume: str | None, journal_text: str = "") -> ClaudeAgentOptions:
        servers = dict(self.cfg.mcp_servers)
        servers["coach"] = self.coach_server
        return ClaudeAgentOptions(
            system_prompt=self.system_prompt(journal_text),
            model=model or self.cfg.model,
            mcp_servers=servers,
            allowed_tools=self.cfg.allowed_tools,
            disallowed_tools=self.cfg.disallowed_tools,
            permission_mode="default",       # anything not in allowed_tools is denied headless
            max_turns=self.cfg.max_turns,
            max_budget_usd=self.cfg.max_budget_usd,
            resume=resume,
            cwd=str(self.cfg.workdir),
            setting_sources=self.cfg.setting_sources,  # default []: ignore host CLAUDE.md / settings
        )

    async def mcp_status(self, names: list[str], timeout: float = 30) -> dict[str, tuple[str, str | None]]:
        """Live status of MCP servers, without sending a prompt (no API cost).

        Starts the CLI with the same options as a real run, then polls until no required server is
        'pending' (or `timeout`). Returns {name: (status, error)}.
        """
        deadline = time.monotonic() + timeout
        statuses: dict[str, tuple[str, str | None]] = {}
        async with ClaudeSDKClient(options=self._options(None, None)) as client:
            while True:
                reply = await client.get_mcp_status()
                statuses = {s["name"]: (s["status"], s.get("error")) for s in reply.get("mcpServers", [])}
                waiting = [n for n in names if statuses.get(n, ("pending",))[0] == "pending"]
                if not waiting or time.monotonic() >= deadline:
                    return statuses
                await asyncio.sleep(0.5)

    def _stamp(self, prompt: str) -> str:
        now = datetime.now(self.cfg.timezone)
        return f"[Now: {now:%A %d %B %Y %H:%M} {now.tzname()}, {self.cfg.timezone.key}]\n{prompt}"

    # ------------------------------------------------------------------
    async def ask(self, prompt: str, *, chat_id: int | None = None, model: str | None = None,
                  continue_session: bool = True, kind: str = "chat") -> AgentReply:
        resume = None
        if chat_id is not None and continue_session:
            resume = self.store.get_session(chat_id, self.cfg.session_max_age_hours)
        journal_text = await self.journal.context_block() if self.journal else ""
        try:
            reply = await self._run(self._stamp(prompt), model, resume, journal_text)
        except ClaudeSDKError as e:
            if resume:  # stale/missing session on disk: start fresh once
                log.warning("Resume of %s failed (%s); starting a new session", resume, e)
                reply = await self._run(self._stamp(prompt), model, None, journal_text)
            else:
                raise
        self.store.log_run(kind, "error" if reply.is_error else "ok", reply.session_id,
                           reply.cost_usd, reply.num_turns)
        await self._journal_writes(reply)
        return reply

    def _logged_tool(self, name: str) -> str | None:
        """Short name if `name` is an Intervals tool whose successful calls are journalled."""
        if not self.journal or not name.startswith("mcp__intervals__"):
            return None
        short = name.removeprefix("mcp__intervals__")
        return short if short in self.cfg.journal.log_tools else None

    async def _journal_writes(self, reply: AgentReply) -> None:
        """Deterministically log every successful change the agent made in Intervals."""
        for short, args in reply.writes:
            shown = {k: v for k, v in args.items() if k not in ("context", "llm_model", "confirmation_token")}
            await self.journal.safe_append(
                f"Intervals: {short}", json.dumps(shown, ensure_ascii=False, separators=(", ", ": ")))

    def _check_init(self, data: dict) -> None:
        """Second line of defence: a required server dropped between preflight and this run."""
        statuses = {s.get("name"): s.get("status") for s in data.get("mcp_servers") or []}
        for name in self.required_servers:
            status = statuses.get(name, "missing")
            if status != "connected":
                log.error("Run stopped before the model call: MCP server %s is %s", name, status)
                raise AgentFailure(self.fixes.mcp(name, status))

    async def _run(self, prompt: str, model: str | None, resume: str | None,
                   journal_text: str = "") -> AgentReply:
        started = time.monotonic()
        texts: list[str] = []
        result: ResultMessage | None = None
        api_error: str | None = None
        pending: dict[str, tuple[str, dict]] = {}   # tool_use_id -> (short name, input)
        server_of: dict[str, str] = {}               # tool_use_id -> MCP server name
        writes: list[tuple[str, dict]] = []
        calls: dict[str, int] = {}
        stream = query(prompt=prompt, options=self._options(model, resume, journal_text))
        try:
            async for msg in stream:
                if isinstance(msg, SystemMessage) and msg.subtype == "init":
                    self._check_init(msg.data)
                elif isinstance(msg, AssistantMessage):
                    api_error = getattr(msg, "error", None) or api_error
                    for block in msg.content:
                        if isinstance(block, TextBlock):
                            texts.append(block.text)
                        elif isinstance(block, ToolUseBlock):
                            if block.name.startswith("mcp__"):
                                server_of[block.id] = block.name.split("__")[1]
                            short = self._logged_tool(block.name)
                            if short:
                                pending[block.id] = (short, dict(block.input or {}))
                elif isinstance(msg, UserMessage) and isinstance(msg.content, list):
                    for block in msg.content:
                        if not isinstance(block, ToolResultBlock):
                            continue
                        server = server_of.pop(block.tool_use_id, None)
                        if server and not block.is_error:
                            calls[server] = calls.get(server, 0) + 1
                        if block.tool_use_id in pending:
                            call = pending.pop(block.tool_use_id)
                            if not block.is_error:
                                writes.append(call)
                elif isinstance(msg, ResultMessage):
                    result = msg
        except ResultError as e:
            problem = classify_api_error(api_error, e.api_error_status, self.fixes)
            if problem:
                raise AgentFailure(problem) from e
            raise
        finally:
            # Stop the CLI at once if we bail out early (e.g. a connector is down), before any
            # further model calls are made.
            aclose = getattr(stream, "aclose", None)
            if aclose:
                await aclose()
        duration = time.monotonic() - started
        if result is None:
            return AgentReply("\n".join(texts).strip() or "(no reply)", None, None, None, True, writes,
                              calls, duration)
        if result.is_error or api_error:
            problem = classify_api_error(api_error, result.api_error_status, self.fixes)
            if problem:
                raise AgentFailure(problem)
        text = (result.result or (texts[-1] if texts else "")).strip()
        if result.is_error and not text:
            text = f"Agent stopped: {result.subtype}"
        return AgentReply(text, result.session_id, result.total_cost_usd, result.num_turns,
                          result.is_error, writes, calls, duration)
