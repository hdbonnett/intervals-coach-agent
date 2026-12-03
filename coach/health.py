"""Health checks and owner alerts.

Every failure the agent can hit is turned into a `Problem` by code (never by the model):
what broke, where it is fixed, and the exact steps. `HealthMonitor` decides whether to alert:

- a hard problem (connector needs sign-in, API key rejected, sheet not shared) alerts at once,
  then at most once per `repeat_hours`;
- a transient problem (Bad Gateway, timeouts, overload) is logged at WARNING and alerts only if
  it keeps happening for `transient_alert_minutes`;
- when a problem that was alerted clears, one "resolved" message is sent.

State is kept in `<data_dir>/health.json`, so a restart neither re-alerts nor forgets an outage.
"""
from __future__ import annotations

import asyncio
import getpass
import json
import logging
import os
import re
import socket
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Awaitable, Callable

log = logging.getLogger(__name__)

TELEGRAM_LIMIT = 4000
_SECRET_PATTERNS = [
    (re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"), "<telegram-token>"),
    (re.compile(r"sk-ant-[A-Za-z0-9_-]+"), "sk-ant-<redacted>"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1<redacted>"),
    (re.compile(r"(/bot)[^/\s]+"), r"\1<token>"),
]


def redact(text: str) -> str:
    """Remove anything that looks like a credential before logging or sending."""
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Problem:
    key: str              # rate-limit key, e.g. "mcp:intervals", "anthropic:auth"
    title: str            # one line: what is wrong
    fix: str              # where and how to fix it; plain text
    transient: bool = False
    alert_after_minutes: float | None = None  # transient only; None = config default
    abort: bool = True    # should the current job/message stop?

    def message(self) -> str:
        text = f"⚠️ {self.title}\n\n{self.fix}"
        return redact(text)[:TELEGRAM_LIMIT]


class AgentFailure(Exception):
    """Raised by the agent when a run cannot (or must not) produce a normal reply."""

    def __init__(self, problem: Problem):
        super().__init__(problem.title)
        self.problem = problem


# ---------------------------------------------------------------------------- fix texts
class Fixes:
    """Builds fix instructions from the live deployment, so paths and names are always right."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.env_file = cfg.base_dir / ".env"
        self.user = _current_user()
        self.home = Path.home()
        self.host = socket.gethostname()

    @staticmethod
    def bundled_cli() -> str:
        try:
            import claude_agent_sdk
            return os.path.join(os.path.dirname(claude_agent_sdk.__file__), "_bundled", "claude")
        except Exception:  # noqa: BLE001
            return "<venv>/lib/python3.x/site-packages/claude_agent_sdk/_bundled/claude"

    def mcp(self, name: str, status: str, error: str | None = None) -> Problem:
        url = (self.cfg.mcp_servers.get(name) or {}).get("url", "")
        label = "Intervals.icu connector" if name == "intervals" else f"MCP server '{name}'"
        cli, work = self.bundled_cli(), self.cfg.workdir
        signin = (
            f"Fix it on the server {self.host}, in a terminal (not in Telegram or claude.ai):\n"
            f"1. Start the bot's Claude CLI as user {self.user}:\n"
            f"   sudo -u {self.user} -H bash -c 'cd {work} && HOME={self.home} {cli}'\n"
            f"2. Type /mcp, choose {name}, then Authenticate.\n"
            f"3. Open the URL it shows in a browser on any computer and approve.\n"
            f"4. The browser ends on a localhost page that does not load. Copy that whole URL from the "
            f"address bar, paste it into the terminal and press Enter.\n"
            f"5. Type /exit. The next job or message checks again by itself.\n"
        )
        if url:
            signin += (f"If {name} is not listed under /mcp, register it first:\n"
                       f"   sudo -u {self.user} -H bash -c 'cd {work} && HOME={self.home} {cli} mcp add "
                       f"--scope user --transport http {name} {url}'")
        if status == "needs-auth":
            return Problem(f"mcp:{name}", f"{label} needs signing in again; jobs are paused.", signin)
        if status == "failed":
            detail = f" ({error})" if error else ""
            return Problem(f"mcp:{name}", f"{label} failed to connect{detail}; jobs are paused.",
                           f"Check that {self.host} can reach {url or 'the server'} "
                           f"(curl -sS -o /dev/null -w '%{{http_code}}' {url or '<url>'}). "
                           f"If the network is fine, sign in again:\n\n{signin}")
        return Problem(f"mcp:{name}", f"{label} is '{status}', not connected; jobs are paused.", signin)

    def anthropic_auth(self) -> Problem:
        return Problem("anthropic:auth", "The Anthropic API rejected the API key.",
                       f"Fix on the server {self.host}: put a valid key in {self.env_file} as "
                       f"ANTHROPIC_API_KEY=..., then run: sudo systemctl restart coach-agent")

    def anthropic_billing(self) -> Problem:
        return Problem("anthropic:billing", "The Anthropic API refused the request: billing or credit.",
                       "Add credit or raise the spend limit for the key's workspace in the Claude Console "
                       f"(Settings > Billing / Limits). If you change keys, edit {self.env_file} and run: "
                       "sudo systemctl restart coach-agent")

    def anthropic_transient(self, what: str) -> Problem:
        return Problem("anthropic:transient", f"The Anthropic API is having trouble ({what}).",
                       "Usually a provider overload or outage. Nothing to fix locally; the next run "
                       "retries. Status: https://status.anthropic.com",
                       transient=True)

    def telegram_token(self) -> Problem:
        return Problem("telegram:token", "Telegram rejected the bot token.",
                       "In Telegram, ask @BotFather for the bot's token (/token, or /revoke for a new one). "
                       f"Put it in {self.env_file} as TELEGRAM_BOT_TOKEN=..., then run: "
                       "sudo systemctl restart coach-agent")

    def telegram_conflict(self, detail: str) -> Problem:
        if "webhook" in detail.lower():
            fix = ("A webhook is set on this bot, so polling is refused. Remove it with "
                   "curl -s https://api.telegram.org/bot<TOKEN>/deleteWebhook "
                   "(check first with .../getWebhookInfo), then: sudo systemctl restart coach-agent")
        else:
            fix = (f"Another program is polling this bot with the same token. On {self.host} run "
                   "pgrep -af coach.main and stop any copy that is not the service (for example a "
                   "foreground test). Also check other machines that might run this bot.")
        return Problem("telegram:conflict", "Telegram reports a conflict (409): a second bot instance.",
                       fix, transient=True, alert_after_minutes=2)

    def telegram_transient(self, detail: str) -> Problem:
        return Problem("telegram:network", f"Telegram is unreachable ({detail}).",
                       f"Usually a Telegram or network blip; it retries by itself. If it continues, check "
                       f"{self.host}'s internet access and https://api.telegram.org from the server.",
                       transient=True)

    def google(self, kind: str, detail: str = "") -> Problem:
        j = self.cfg.journal
        sheet = j.spreadsheet_id if j else "<spreadsheet_id>"
        keyfile = j.credentials_file if j else "<credentials_file>"
        email = _client_email(keyfile) or "the service account's client_email"
        if kind == "missing-key":
            return Problem("google:key", "Training journal: the Google key file is missing or unreadable.",
                           f"Install the service-account JSON key as {keyfile} (root:{self.user}, mode 640), "
                           "for example with ./install.sh --key FILE, or set journal.enabled: false.",
                           abort=False)
        if kind == "auth":
            return Problem("google:auth", "Training journal: Google rejected the service-account key.",
                           f"The key in {keyfile} was probably deleted or disabled in Google Cloud. Create a new "
                           "JSON key for the service account (IAM & Admin > Service Accounts > Keys), install it "
                           "with ./install.sh --key FILE, then: sudo systemctl restart coach-agent",
                           abort=False)
        if kind == "permission":
            return Problem("google:permission", "Training journal: permission denied on the sheet.",
                           f"Share the sheet (ID {sheet}) with {email} as Editor, and check the Google Sheets "
                           "API is enabled in that Cloud project.", abort=False)
        if kind == "not-found":
            return Problem("google:not-found", "Training journal: sheet or tab not found.",
                           f"Check journal.spreadsheet_id ({sheet}) and journal.sheet "
                           f"('{j.sheet if j else 'Journal'}') in {self.cfg.base_dir / 'config.yaml'}.",
                           abort=False)
        return Problem("google:network", f"Training journal: Google is unreachable ({detail}).",
                       "Usually temporary; the journal is skipped until it is back.",
                       transient=True, abort=False)

    def unexpected(self, where: str, exc: BaseException) -> Problem:
        return Problem(f"unexpected:{type(exc).__name__}",
                       f"{where}: unexpected error {type(exc).__name__}.",
                       f"See the log on {self.host}: journalctl -u coach-agent -n 100")

    def incomplete(self, job: str, missing: list[str], seconds: float) -> str:
        why = (f"no data was retrieved from {', '.join(missing)}" if missing
               else f"it finished implausibly fast ({seconds:.0f} s)")
        return redact(f"⚠️ {job} incomplete: {why}. No briefing was sent, because it would not be based "
                      "on your data. If an alert about a connector arrived, follow it; otherwise see "
                      "journalctl -u coach-agent -n 100")


def _current_user() -> str:
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001
        return "coach"


def _client_email(keyfile) -> str | None:
    try:
        return json.loads(Path(keyfile).read_text()).get("client_email")
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------- classification
def classify_exception(exc: BaseException, fixes: Fixes, where: str) -> Problem:
    """Map an exception to a Problem. Never relies on the model's wording."""
    if isinstance(exc, AgentFailure):
        return exc.problem
    name = type(exc).__name__
    text = str(exc)
    try:
        from telegram import error as tg
        if isinstance(exc, tg.InvalidToken):
            return fixes.telegram_token()
        if isinstance(exc, tg.Conflict):
            return fixes.telegram_conflict(text)
        # BadRequest subclasses NetworkError in python-telegram-bot but is not a network problem.
        if isinstance(exc, (tg.TimedOut, tg.NetworkError)) and not isinstance(exc, tg.BadRequest):
            return fixes.telegram_transient(text.splitlines()[0][:80] if text else name)
    except ImportError:  # pragma: no cover
        pass
    try:
        import httpx
        if isinstance(exc, httpx.HTTPStatusError) and "googleapis.com" in str(exc.request.url):
            code = exc.response.status_code
            return fixes.google({401: "auth", 403: "permission", 404: "not-found"}.get(code, "network"),
                                f"HTTP {code}")
        if isinstance(exc, httpx.TransportError) and "google" in where.lower():
            return fixes.google("network", name)
    except ImportError:  # pragma: no cover
        pass
    if name == "RefreshError":  # google.auth.exceptions.RefreshError
        return fixes.google("auth")
    if isinstance(exc, FileNotFoundError) and "google" in where.lower():
        return fixes.google("missing-key")
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError)):
        return Problem(f"network:{where}", f"{where}: network timeout ({name}).",
                       "Usually temporary; it retries.", transient=True)
    return fixes.unexpected(where, exc)


def classify_api_error(assistant_error: str | None, status: int | None, fixes: Fixes) -> Problem | None:
    """Map the SDK's typed API error fields (AssistantMessage.error, api_error_status) to a Problem."""
    if assistant_error == "authentication_failed" or status in (401, 403):
        return fixes.anthropic_auth()
    if assistant_error == "billing_error" or status == 402:
        return fixes.anthropic_billing()
    if assistant_error in ("rate_limit", "server_error") or (status is not None and (status == 429 or status >= 500)):
        return fixes.anthropic_transient(assistant_error or f"HTTP {status}")
    return None


# ---------------------------------------------------------------------------- monitor
Sender = Callable[[int, str], Awaitable[None]]


class HealthMonitor:
    def __init__(self, cfg, sender: Sender | None = None, agent=None, clock=utcnow):
        self.cfg = cfg
        self.hc = cfg.health
        self.fixes = Fixes(cfg)
        self.sender = sender
        self.agent = agent
        self.clock = clock
        self.path = cfg.db_path.parent / "health.json"
        self.state: dict[str, dict] = self._load()
        self._last_ok_check: datetime | None = None
        self._lock = asyncio.Lock()

    @property
    def alert_chat_id(self) -> int:
        return self.hc.alert_chat_id

    # --- persistence -------------------------------------------------------
    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}
        except Exception:  # noqa: BLE001
            log.warning("Ignoring unreadable %s", self.path)
            return {}

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1))
        tmp.replace(self.path)

    # --- reporting ---------------------------------------------------------
    async def report(self, problem: Problem, where: str = "") -> bool:
        """Record a problem; alert the owner if due. Returns True if an alert was sent."""
        async with self._lock:
            now = self.clock()
            entry = self.state.get(problem.key) or {"first": now.isoformat(), "alerted": None}
            entry.update(last=now.isoformat(), title=problem.title, transient=problem.transient)
            self.state[problem.key] = entry
            level = logging.WARNING if problem.transient else logging.ERROR
            log.log(level, "%s%s", f"[{where}] " if where else "", redact(problem.title))

            due = True
            if problem.transient:
                threshold = problem.alert_after_minutes
                if threshold is None:
                    threshold = self.hc.transient_alert_minutes
                due = now - datetime.fromisoformat(entry["first"]) >= timedelta(minutes=threshold)
            if due and entry["alerted"]:
                due = now - datetime.fromisoformat(entry["alerted"]) >= timedelta(hours=self.hc.repeat_hours)
            sent = False
            if due:
                sent = await self._send(problem.message())
                if sent:
                    entry["alerted"] = now.isoformat()
            self._save()
            return sent

    async def resolve(self, prefix: str) -> None:
        """A success was observed: clear matching problems; announce those that were alerted."""
        async with self._lock:
            keys = [k for k in self.state if k.startswith(prefix)]
            if not keys:
                return
            for key in keys:
                entry = self.state.pop(key)
                log.info("Resolved: %s", entry.get("title", key))
                if entry.get("alerted"):
                    await self._send(f"✅ Resolved: {entry.get('title', key)}")
            self._save()

    async def tick(self) -> None:
        """Called every minute: transient problems that went quiet are over."""
        now = self.clock()
        quiet = timedelta(minutes=max(5.0, self.hc.transient_alert_minutes / 2))
        for key, entry in list(self.state.items()):
            if entry.get("transient") and now - datetime.fromisoformat(entry["last"]) >= quiet:
                await self.resolve(key)

    async def _send(self, text: str) -> bool:
        if self.sender is None:
            log.error("ALERT (no sender): %s", text)
            return False
        try:
            await self.sender(self.alert_chat_id, text)
            return True
        except Exception as e:  # noqa: BLE001 - alerting must never crash the caller
            log.error("Could not send alert (%s): %s", type(e).__name__, redact(text.splitlines()[0]))
            return False

    def active(self) -> dict[str, dict]:
        return dict(self.state)

    def alerted_recently(self, problem: Problem, seconds: float = 60) -> bool:
        """True if the owner was alerted about this problem moments ago (avoids double messages)."""
        alerted = (self.state.get(problem.key) or {}).get("alerted")
        return bool(alerted) and self.clock() - datetime.fromisoformat(alerted) < timedelta(seconds=seconds)

    def already_told(self, problem: Problem, chat_id: int) -> bool:
        return chat_id == self.alert_chat_id and self.alerted_recently(problem)

    # --- preflight ----------------------------------------------------------
    async def preflight(self, where: str, use_cache: bool = False) -> Problem | None:
        """Check every required MCP server is connected. Returns the first Problem, or None."""
        required = self.hc.required_mcp_servers
        if not required or self.agent is None:
            return None
        now = self.clock()
        if use_cache and self._last_ok_check and \
                now - self._last_ok_check < timedelta(seconds=self.hc.preflight_cache_seconds):
            return None
        try:
            statuses = await self.agent.mcp_status(required, self.hc.preflight_timeout_seconds)
        except Exception as e:  # noqa: BLE001
            problem = classify_exception(e, self.fixes, f"{where} preflight")
            await self.report(problem, where)
            return problem
        for name in required:
            status, error = statuses.get(name, ("missing", None))
            if status != "connected":
                self._last_ok_check = None
                problem = self.fixes.mcp(name, status, error)
                await self.report(problem, where)
                return problem
        self._last_ok_check = now
        await self.resolve("mcp:")
        return None
