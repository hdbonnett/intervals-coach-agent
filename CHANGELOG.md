# Changelog

All notable changes to this project are recorded here. The project uses
[semantic versioning](https://semver.org/); while it is 0.x, minor versions may change
configuration.

## [0.4.2] - 2026-12-03

### Fixed
- `install.sh` aborted with "MCP server intervals already exists in user config" before restarting
  the service. Parsing `claude mcp list` failed when its health check produced no output in time,
  so the installer tried to register the server again. It now uses `claude mcp get intervals`
  (exit code for registered, `Status:` line for sign-in), and none of its checks can abort the
  install.
- The installer restarts the service unless an essential is missing (API key, bot token, chat id,
  or the service user unable to run the package). Connector and journal problems are listed as
  warnings: the running service checks them before every job and alerts in Telegram.

## [0.4.1] - 2026-12-03

### Fixed
- `install.sh` stopped after "Journal key present" with `coach-as: command not found` when root's
  `PATH` lacked `/usr/local/bin` (common on Rocky/RHEL), leaving the service stopped. The
  installer now calls the helper by its full path.
- The venv could be built on a per-user interpreter (for example a uv-managed Python in
  `/root/.local/bin`), which the service user cannot reach ("bad interpreter: Permission denied").
  The installer now prefers the system Python in `/usr/bin`, resolves symlinks, skips interpreters
  the service user can't reach, and checks before building that `coach` can run it.
- The installer sets `umask 022` and normalises package permissions, so a hardened root umask
  can't make the package unreadable, and its final checks confirm the service user can run it.

## [0.4.0] - 2026-12-03

Failures are now loud and specific. Prompted by an incident in which the Intervals.icu connector
lost its sign-in and every job ran without data while reporting success.

### Added
- Preflight before every scheduled job and chat message: the live status of each required MCP
  server comes from the Claude CLI (`get_mcp_status()`, no API cost). If a server is not
  `connected`, the job is aborted rather than run degraded. Chat messages reuse a passing check
  for 5 minutes.
- A second guard inside each run: if the `system/init` message shows a required server is not
  connected, the run stops before the first model call.
- Owner alerts in Telegram, written by code rather than the model, that say what is wrong, where
  to fix it and the exact steps, with paths built from the live installation. They cover MCP
  needs-auth/failed, Anthropic key and billing errors (from the SDK's typed `error` and
  `api_error_status` fields), Telegram token and 409 conflicts, Google journal key, permission and
  not-found errors, and anything unexpected (exception class plus a `journalctl` hint).
- Rate limiting (one alert per problem per `health.repeat_hours`), a one-off "Resolved" message
  on recovery, and state kept in `health.json` across restarts.
- Transient errors (Bad Gateway, timeouts, API overload) are logged at WARNING and alert only if
  they persist for `health.transient_alert_minutes`.
- `require_data_from` and `min_seconds` job options: a job that made no successful calls to a
  required server, or finished implausibly fast, sends an "incomplete" notice instead of a reply.
- `coach-agent --check` reports the connectors, the Telegram token and webhook, and the journal,
  and exits 1 if anything is wrong.
- New config block `health:`; see `examples/config.example.yaml`.

### Changed
- Jobs log `completed`, `ABORTED` or `INCOMPLETE` themselves, and aborted and incomplete runs are
  recorded in the `runs` table. APScheduler's own "executed successfully" INFO line is silenced,
  because it only means the function returned.
- A rejected Telegram token at startup logs CRITICAL with fix steps and exits 78; the systemd unit
  no longer restart-loops on it (`RestartPreventExitStatus=78`).
- Secrets are redacted from alerts and error messages.

## [0.3.0] - 2026-11-05

First public release.

### Added
- Shared journal: an optional Google Sheet that bridges Telegram and claude.ai conversations.
  Delivered job output (`journal_topic`) and every successful Intervals.icu write are logged by
  code; the `journal_add` tool logs decisions from chat; recent rows are loaded into every
  conversation.
- `install.sh` for any Linux distribution with systemd (dnf/yum, apt, zypper, pacman). It is safe
  to re-run, never overwrites instance or state files, and ends with a checklist.
- Install guide for Linux, macOS, Windows (WSL2) and foreground use (`docs/INSTALL.md`).
- Architecture guide (`docs/ARCHITECTURE.md`) with editable diagrams.

### Changed
- The distribution is now named `intervals-coach-agent`. The import package (`coach`) and the
  command (`coach-agent`) are unchanged.
- The example config defaults to `timezone: UTC` and chat id `0` (not set).
- `coach-as` uses `runuser` when available, so `sudo` is no longer required.

## [0.2.1] - 2026-11-02

### Added
- Telegram `ipv4_only`, `connect_timeout`, `read_timeout` and `proxy` options.
- Indefinite retry of the initial Telegram connection.

## [0.2.0] - 2026-11-02

### Changed
- Split into package, instance (`/etc/coach-agent`) and state (`/var/lib/coach-agent`), with
  instance-first prompt resolution, so the code carries no personal data.
- Uses the official Intervals.icu Connector (`https://mcp.intervals.icu/mcp`) with OAuth.

## [0.1.0] - 2026-11-02

### Added
- Telegram chat with the Claude Agent SDK and an Intervals.icu MCP server.
- Morning brief with retry until wellness data has synced; evening upcoming-events scan.
- Reminders and notes as in-process tools; SQLite store; cost log; systemd unit.
