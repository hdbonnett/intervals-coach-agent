"""Health checks and alerting: connector down, rate limiting, recovery, transient errors,
incomplete briefings, API and Google errors. No network: the SDK, Telegram and Google are faked."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from coach.agent import AgentReply
from coach.config import load_config
from coach.health import AgentFailure, Fixes, classify_api_error, redact
from coach.main import build_runtime
from coach.scheduler import Scheduler

ROOT = Path(__file__).resolve().parents[1]
OWNER = 4242


class FakeBot:
    def __init__(self):
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))

    async def send_chat_action(self, *a, **kw):
        pass


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 3, 6, 40, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now += timedelta(**kw)


@pytest.fixture
def rt(tmp_path, monkeypatch):
    cfg_text = (ROOT / "examples" / "config.example.yaml").read_text()
    cfg_text = cfg_text.replace("allowed_chat_ids: [0]", f"allowed_chat_ids: [{OWNER}]")
    cfg_text = cfg_text.replace("default_chat_id: 0 ", f"default_chat_id: {OWNER} ")
    (tmp_path / "config.yaml").write_text(cfg_text)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:" + "A" * 35)
    monkeypatch.delenv("COACH_DATA_DIR", raising=False)
    runtime = build_runtime(load_config(tmp_path / "config.yaml"))
    bot = FakeBot()
    runtime.app = SimpleNamespace(bot=bot)
    runtime.health.sender = lambda chat_id, text: bot.send_message(chat_id, text)
    runtime.health.clock = Clock()
    runtime.scheduler = Scheduler(runtime)
    runtime.bot = bot
    return runtime


def set_status(rt, status, calls=None):
    async def mcp_status(names, timeout=30):
        if calls is not None:
            calls.append(names)
        return {"intervals": (status, None), "claude-in-chrome": ("connected", None)}
    rt.agent.mcp_status = mcp_status


def fake_ask(rt, reply: AgentReply, calls: list):
    async def ask(prompt, **kw):
        calls.append(kw.get("kind"))
        return reply
    rt.agent.ask = ask


GOOD = AgentReply("🟢 Green: sleep 7 h 40 m", "s1", 0.01, 6, tool_calls={"intervals": 5}, duration_s=25)
EMPTY = AgentReply("🟢 Green: all looks fine", "s2", 0.01, 1, tool_calls={}, duration_s=8)


def run_job(rt, name="morning_briefing"):
    asyncio.run(rt.scheduler._run_job(name))


# ------------------------------------------------------------------ connector needs-auth
def test_needs_auth_aborts_job_and_alerts_with_server_steps(rt):
    set_status(rt, "needs-auth")
    asked = []
    fake_ask(rt, GOOD, asked)
    run_job(rt)
    assert asked == [], "the job must not run degraded"
    assert len(rt.bot.sent) == 1
    chat, text = rt.bot.sent[0]
    assert chat == OWNER
    assert "Intervals.icu connector needs signing in again" in text
    assert "not in Telegram or claude.ai" in text
    assert str(rt.cfg.workdir) in text and "/mcp" in text and "Authenticate" in text
    assert "localhost" in text
    assert Fixes.bundled_cli() in text and Fixes.bundled_cli().endswith("_bundled/claude")
    runs = rt.store._exec("SELECT kind, status, detail FROM runs").fetchall()
    assert [tuple(r) for r in runs] == [("morning_briefing", "aborted", "mcp:intervals")]


def test_repeated_failures_are_rate_limited(rt):
    set_status(rt, "needs-auth")
    fake_ask(rt, GOOD, [])
    run_job(rt)
    run_job(rt, "upcoming_scan")
    rt.health.clock.advance(hours=6)
    run_job(rt)
    assert len(rt.bot.sent) == 1
    rt.health.clock.advance(hours=6, minutes=1)   # past repeat_hours (12)
    run_job(rt)
    assert len(rt.bot.sent) == 2


def test_state_survives_restart(rt):
    set_status(rt, "needs-auth")
    fake_ask(rt, GOOD, [])
    run_job(rt)
    from coach.health import HealthMonitor
    again = HealthMonitor(rt.cfg, sender=rt.health.sender, agent=rt.agent, clock=rt.health.clock)
    rt.health = again
    run_job(rt)
    assert len(rt.bot.sent) == 1, "a restart must not re-alert inside the window"


def test_recovery_message_then_normal_brief(rt):
    set_status(rt, "needs-auth")
    asked = []
    fake_ask(rt, GOOD, asked)
    run_job(rt)
    set_status(rt, "connected")
    run_job(rt)
    texts = [t for _, t in rt.bot.sent]
    assert texts[1].startswith("✅ Resolved: Intervals.icu connector needs signing in again")
    assert "Green" in texts[2] and asked == ["morning_briefing"]
    set_status(rt, "connected")
    run_job(rt)
    assert sum(t.startswith("✅") for t in [t for _, t in rt.bot.sent]) == 1, "recovered only once"


def test_failed_status_includes_error_and_network_hint(rt):
    async def mcp_status(names, timeout=30):
        return {"intervals": ("failed", "connect ECONNREFUSED")}
    rt.agent.mcp_status = mcp_status
    fake_ask(rt, GOOD, [])
    run_job(rt)
    text = rt.bot.sent[0][1]
    assert "failed to connect (connect ECONNREFUSED)" in text and "curl" in text


# ------------------------------------------------------------------ empty / fast results
def test_empty_result_briefing_sends_incomplete_notice(rt):
    set_status(rt, "connected")
    fake_ask(rt, EMPTY, [])
    run_job(rt)
    assert len(rt.bot.sent) == 1
    text = rt.bot.sent[0][1]
    assert text.startswith("⚠️ morning_briefing incomplete: no data was retrieved from intervals")
    assert "Green" not in text
    status = rt.store._exec("SELECT status FROM runs WHERE status != 'ok'").fetchone()[0]
    assert status == "incomplete"


def test_silent_scan_with_no_data_is_not_silent(rt):
    set_status(rt, "connected")
    fake_ask(rt, AgentReply("NOTHING_TO_REPORT", "s", 0, 1, tool_calls={}), [])
    run_job(rt, "upcoming_scan")
    assert "upcoming_scan incomplete" in rt.bot.sent[0][1]


def test_too_fast_run_is_incomplete(rt):
    set_status(rt, "connected")
    rt.scheduler.jobs["morning_briefing"].min_seconds = 15
    fake_ask(rt, AgentReply("🟢 Green", "s", 0, 2, tool_calls={"intervals": 1}, duration_s=8), [])
    run_job(rt)
    assert "implausibly fast (8 s)" in rt.bot.sent[0][1]


# ------------------------------------------------------------------ transient errors
def _frontend(rt):
    from telegram.ext import Application
    from coach.telegram_io import TelegramFrontEnd
    fe = TelegramFrontEnd(Application.builder().token("123456:" + "A" * 35).build(), rt)
    fe.app = rt.app
    return fe


def test_transient_bad_gateway_does_not_alert(rt, caplog):
    from telegram.error import NetworkError
    fe = _frontend(rt)
    for _ in range(3):
        asyncio.run(fe.on_error(None, SimpleNamespace(error=NetworkError("Bad Gateway"))))
        rt.health.clock.advance(seconds=20)
    assert rt.bot.sent == []
    assert any(r.levelname == "WARNING" and "Bad Gateway" in r.getMessage() for r in caplog.records)
    assert not any(r.levelname == "ERROR" for r in caplog.records)
    # Quiet for a while: the blip is forgotten without any message.
    rt.health.clock.advance(minutes=20)
    asyncio.run(rt.health.tick())
    assert rt.health.active() == {} and rt.bot.sent == []


def test_persistent_network_failure_alerts_once_then_recovers(rt):
    from telegram.error import NetworkError
    fe = _frontend(rt)
    for _ in range(40):  # one error a minute for 40 minutes
        asyncio.run(fe.on_error(None, SimpleNamespace(error=NetworkError("Bad Gateway"))))
        rt.health.clock.advance(minutes=1)
    assert len(rt.bot.sent) == 1 and "Telegram is unreachable" in rt.bot.sent[0][1]
    rt.health.clock.advance(minutes=20)
    asyncio.run(rt.health.tick())
    assert rt.bot.sent[-1][1].startswith("✅ Resolved: Telegram is unreachable")


def test_conflict_alerts_with_second_poller_hint(rt):
    from telegram.error import Conflict
    fe = _frontend(rt)
    for _ in range(4):
        asyncio.run(fe.on_error(None, SimpleNamespace(
            error=Conflict("terminated by other getUpdates request"))))
        rt.health.clock.advance(minutes=1)
    assert len(rt.bot.sent) == 1 and "pgrep -af coach.main" in rt.bot.sent[0][1]


def test_bad_request_is_not_treated_as_a_network_blip(rt):
    from telegram.error import BadRequest
    from coach.health import classify_exception
    p = classify_exception(BadRequest("Message is too long"), rt.health.fixes, "telegram bot")
    assert not p.transient and p.key == "unexpected:BadRequest"
    assert "journalctl -u coach-agent -n 100" in p.fix


# ------------------------------------------------------------------ interactive path
def test_chat_while_connector_down_replies_with_code_written_fix(rt):
    set_status(rt, "needs-auth")
    asked = []
    fake_ask(rt, GOOD, asked)
    fe = _frontend(rt)
    other_chat = 999
    asyncio.run(fe.run_agent(other_chat, "how am I looking?"))
    assert asked == []
    to_chat = [t for c, t in rt.bot.sent if c == other_chat]
    assert len(to_chat) == 1 and "/mcp" in to_chat[0]


def test_chat_in_owner_chat_gets_fix_once(rt):
    set_status(rt, "needs-auth")
    fake_ask(rt, GOOD, [])
    fe = _frontend(rt)
    asyncio.run(fe.run_agent(OWNER, "how am I looking?"))
    assert len(rt.bot.sent) == 1, "alert and reply must not duplicate"


def test_chat_preflight_is_cached(rt):
    calls = []
    set_status(rt, "connected", calls)
    fake_ask(rt, GOOD, [])
    fe = _frontend(rt)
    asyncio.run(fe.run_agent(OWNER, "one"))
    asyncio.run(fe.run_agent(OWNER, "two"))
    assert len(calls) == 1
    rt.health.clock.advance(seconds=301)
    asyncio.run(fe.run_agent(OWNER, "three"))
    assert len(calls) == 2


# ------------------------------------------------------------------ inside a run
def _sdk_stream(*messages):
    async def fake_query(prompt, options):
        for m in messages:
            yield m
    return fake_query


def test_init_guard_stops_run_when_connector_drops(rt, monkeypatch):
    from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage, TextBlock
    from coach import agent as agent_mod
    seen = []

    async def fake_query(prompt, options):
        yield SystemMessage(subtype="init", data={"mcp_servers": [
            {"name": "intervals", "status": "needs-auth"}, {"name": "coach", "status": "connected"}]})
        seen.append("model called")
        yield AssistantMessage(content=[TextBlock("Intervals is not authorised on my side")], model="m")
        yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                            num_turns=1, session_id="s", result="degraded")
    monkeypatch.setattr(agent_mod, "query", fake_query)
    with pytest.raises(AgentFailure) as e:
        asyncio.run(rt.agent.ask("brief", kind="test"))
    assert e.value.problem.key == "mcp:intervals" and seen == []


@pytest.mark.parametrize("error,status,key", [
    ("authentication_failed", None, "anthropic:auth"),
    (None, 401, "anthropic:auth"),
    ("billing_error", None, "anthropic:billing"),
    ("rate_limit", 429, "anthropic:transient"),
    (None, 529, "anthropic:transient"),
])
def test_api_errors_are_classified_from_sdk_fields(rt, monkeypatch, error, status, key):
    from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock
    from coach import agent as agent_mod
    msgs = [AssistantMessage(content=[TextBlock("API Error")], model="m", error=error),
            ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=True,
                          num_turns=1, session_id="s", result="API Error: ...", api_error_status=status)]
    monkeypatch.setattr(agent_mod, "query", _sdk_stream(*msgs))
    with pytest.raises(AgentFailure) as e:
        asyncio.run(rt.agent.ask("hi", kind="test"))
    assert e.value.problem.key == key
    if key == "anthropic:auth":
        assert str(rt.cfg.base_dir / ".env") in e.value.problem.fix
        assert "systemctl restart coach-agent" in e.value.problem.fix


def test_tool_calls_are_counted_per_server(rt, monkeypatch):
    from claude_agent_sdk import (AssistantMessage, ResultMessage, ToolResultBlock, ToolUseBlock,
                                  UserMessage)
    from coach import agent as agent_mod
    msgs = [
        AssistantMessage(content=[ToolUseBlock(id="a", name="mcp__intervals__get_wellness", input={}),
                                  ToolUseBlock(id="b", name="mcp__intervals__get_plan", input={}),
                                  ToolUseBlock(id="c", name="mcp__coach__list_notes", input={})], model="m"),
        UserMessage(content=[ToolResultBlock(tool_use_id="a", content="ok", is_error=False),
                             ToolResultBlock(tool_use_id="b", content="err", is_error=True),
                             ToolResultBlock(tool_use_id="c", content="ok", is_error=False)]),
        ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                      num_turns=2, session_id="s", result="done"),
    ]
    monkeypatch.setattr(agent_mod, "query", _sdk_stream(*msgs))
    reply = asyncio.run(rt.agent.ask("hi", kind="test"))
    assert reply.tool_calls == {"intervals": 1, "coach": 1}


# ------------------------------------------------------------------ Google journal
def _journal(rt, tmp_path, status_code):
    from coach.config import JournalConfig
    from coach.journal import Journal
    key = tmp_path / "key.json"
    key.write_text(json.dumps({"client_email": "bot@proj.iam.gserviceaccount.com"}))
    codes = [status_code]

    def handler(request):
        return httpx.Response(codes[0], json={"values": []}) if codes[0] == 200 else httpx.Response(codes[0])

    class Creds:
        valid, token = True, "tok"
    j = Journal(JournalConfig(spreadsheet_id="SHEET", credentials_file=key), rt.cfg.timezone,
                credentials=Creds(), client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    rt.cfg.journal = j.cfg
    rt.health.fixes = Fixes(rt.cfg)
    j.health = rt.health
    return j, codes


def test_google_permission_error_alerts_with_sharing_steps_then_recovers(rt, tmp_path):
    j, codes = _journal(rt, tmp_path, 403)
    assert asyncio.run(j.safe_append("Topic", "summary")) is False
    text = rt.bot.sent[0][1]
    assert "permission denied on the sheet" in text
    assert "SHEET" in text and "bot@proj.iam.gserviceaccount.com" in text
    asyncio.run(j.safe_append("Topic", "again"))
    assert len(rt.bot.sent) == 1
    codes[0] = 200
    assert asyncio.run(j.safe_append("Topic", "works")) is True
    assert rt.bot.sent[-1][1].startswith("✅ Resolved: Training journal: permission denied")


def test_google_auth_error_points_at_key(rt, tmp_path):
    j, _ = _journal(rt, tmp_path, 401)
    assert asyncio.run(j.context_block()) == ""
    assert "rejected the service-account key" in rt.bot.sent[0][1]


def test_journal_problem_does_not_abort_jobs(rt, tmp_path):
    j, _ = _journal(rt, tmp_path, 404)
    rt.agent.journal = j
    set_status(rt, "connected")
    asked = []
    fake_ask(rt, GOOD, asked)
    run_job(rt)
    assert asked == ["morning_briefing"]


# ------------------------------------------------------------------ hygiene
def test_redact_removes_credentials():
    text = ("token 123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw0 key sk-ant-api03-abc_DEF "
            "Authorization: Bearer ya29.a0AfH6SMBx url https://api.telegram.org/bot123:abc/getMe")
    out = redact(text)
    assert "AAHdqTcv" not in out and "abc_DEF" not in out and "ya29" not in out and "123:abc" not in out


def test_classify_api_error_ignores_success():
    assert classify_api_error(None, None, None) is None
