"""Acceptance tests: Claude limits are readable under a login and under a long-lived token.

A fake `claude` executable stands in for the CLI; no real Claude, network or server is used.
"""

import asyncio
import contextlib
import datetime as dt
import json
import os
import signal
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from sloperator import claude_usage
from sloperator.agents import (
    authentication_failure_notice,
    automated_quota_allows_launch,
    wait_for_automated_quota_admission,
    wait_for_claude_quota_reset,
)
from sloperator.claude_usage import (
    QUOTA_RESET_BUFFER,
    ClaudeUsage,
    ClaudeUsageError,
    parse_reset_at,
    quota_retry_at,
    read_usage,
)
from sloperator.config import Settings
from sloperator.daily_activity_digest import digest_quota_allows_launch
from sloperator.jira_task_automation import weekly_quota_allows_launch

FIVE_HOUR_RESET = 1798202400  # 2026-12-25 12:40 UTC
WEEK_RESET = 1798236000  # 2026-12-25 22:00 UTC
NOW = dt.datetime(2026, 12, 25, 11, 0, tzinfo=dt.UTC)
SECRET = "sk-ant-oat01-not-a-real-token"
ABSENT: Any = object()

FAKE_CLAUDE = r"""#!/bin/sh
D=$(dirname "$0")
kind=minimal
for arg in "$@"; do
  case "$arg" in
    auth) kind=auth ;;
    /usage) kind=usage ;;
  esac
done
{ printf '%s\037' "$kind" "$(pwd -P)" "$@"; printf '\036'; } >> "$D/calls"
echo $$ > "$D/$kind.pid"
if [ -e "$D/$kind.hang" ]; then exec sleep 30; fi
if [ -e "$D/$kind.reads_stdin" ]; then cat > /dev/null; fi
cat "$D/$kind.err" >&2
cat "$D/$kind.out"
exit "$(cat "$D/$kind.code")"
"""


class FakeClaude:
    """A `claude` executable whose answer to each kind of call is set by the test."""

    def __init__(self, directory: Path, script: Path) -> None:
        self.directory = directory
        self.cli = directory / "claude"
        self.cli.symlink_to(script)
        self.login()
        self.answer("usage", usage_reply("You are using your subscription"))
        self.answer("minimal", "")

    def answer(self, kind: str, out: str | bytes, *, code: int = 0, err: str = "") -> None:
        data = out if isinstance(out, bytes) else out.encode()
        (self.directory / f"{kind}.out").write_bytes(data)
        (self.directory / f"{kind}.err").write_text(err)
        (self.directory / f"{kind}.code").write_text(str(code))
        (self.directory / f"{kind}.hang").unlink(missing_ok=True)

    def hang(self, kind: str) -> None:
        (self.directory / f"{kind}.hang").touch()

    def login(self) -> None:
        self.answer("auth", json.dumps({"loggedIn": True, "authMethod": "claude.ai"}))

    def token(self) -> None:
        self.answer("auth", json.dumps({"loggedIn": True, "authMethod": "oauth_token"}))

    def calls(self) -> list[tuple[str, str, list[str]]]:
        """Every call so far as (kind, working directory, arguments)."""
        path = self.directory / "calls"
        records = path.read_text().split("\036")[:-1] if path.exists() else []
        fields = [record.split("\037")[:-1] for record in records]
        return [(kind, cwd, argv) for kind, cwd, *argv in fields]

    def kinds(self) -> list[str]:
        return [kind for kind, _, _ in self.calls()]

    def pid(self, kind: str) -> int | None:
        path = self.directory / f"{kind}.pid"
        text = path.read_text() if path.exists() else ""
        return int(text) if text.endswith("\n") else None

    def is_gone(self, kind: str) -> bool:
        pid = self.pid(kind)
        assert pid is not None, f"the {kind} call was never started"
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    async def read(self) -> ClaudeUsage | Exception:
        """Return what `read_usage` returned or raised, so tests can assert on either."""
        try:
            return await read_usage(self.cli, model="claude-opus-5-5", cwd=self.directory)
        except (ClaudeUsageError, TimeoutError) as error:
            return error


@pytest.fixture(scope="module")
def fake_script(tmp_path_factory: pytest.TempPathFactory) -> Path:
    # One shared file: macOS checks every new executable, which costs about 0.3 s each.
    script = tmp_path_factory.mktemp("fake-claude").resolve() / "claude"
    script.write_text(FAKE_CLAUDE)
    script.chmod(0o755)
    return script


@pytest.fixture
def claude(tmp_path: Path, fake_script: Path) -> Iterator[FakeClaude]:
    fake = FakeClaude(tmp_path.resolve(), fake_script)
    yield fake
    for kind in ("auth", "usage", "minimal"):
        if (fake.directory / f"{kind}.hang").exists() and (pid := fake.pid(kind)) is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


@pytest.fixture
def short_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cap every asyncio timeout at two seconds, whatever limit the code asks for."""
    wait_for, timeout = asyncio.wait_for, asyncio.timeout

    def cap(delay: float | None) -> float:
        return 2.0 if delay is None else min(delay, 2.0)

    def capped_wait_for(awaitable: Any, timeout: float | None = None) -> Any:
        return wait_for(awaitable, cap(timeout))

    monkeypatch.setattr(asyncio, "wait_for", capped_wait_for)
    monkeypatch.setattr(asyncio, "timeout", lambda delay: timeout(cap(delay)))


def usage_reply(text: str) -> str:
    return json.dumps({"type": "result", "result": text})


LOGIN_USAGE = usage_reply(
    "Current session: 25% used · resets Dec 25, 12:40pm (UTC)\n"
    "Current week (all models): 12% used · resets Dec 25, 10pm (UTC)\n"
)
LOGIN_RESULT = ClaudeUsage(25, 12, "Dec 25, 12:40pm (UTC)", "Dec 25, 10pm (UTC)")


def window(
    utilization: Any, resets_at: Any = ABSENT, status: Any = "allowed"
) -> dict[str, Any]:
    fields = {"utilization": utilization, "resetsAt": resets_at, "status": status}
    return {key: value for key, value in fields.items() if value is not ABSENT}


def event(
    five_hour: Any = ABSENT,
    seven_day: Any = ABSENT,
    *,
    status: str = "allowed",
    limit_type: Any = "five_hour",
    resets_at: Any = FIVE_HOUR_RESET,
) -> str:
    windows = {"five_hour": five_hour, "seven_day": seven_day}
    info = {
        "status": status,
        "resetsAt": resets_at,
        "rateLimitType": limit_type,
        "unifiedWindows": {key: item for key, item in windows.items() if item is not ABSENT},
    }
    info = {key: value for key, value in info.items() if value is not ABSENT}
    return json.dumps({"type": "rate_limit_event", "rate_limit_info": info})


FIVE_HOUR = window(0.4, FIVE_HOUR_RESET)
SEVEN_DAY = window(0.41, WEEK_RESET)
MEASURED = event(FIVE_HOUR, SEVEN_DAY)


def instant(timestamp: int) -> dt.datetime:
    return dt.datetime.fromtimestamp(timestamp, dt.UTC)


def every_gate_is_closed(usage: ClaudeUsage) -> bool:
    return not (
        digest_quota_allows_launch(usage)
        or automated_quota_allows_launch(usage, now=NOW, check_weekly=False)
        or automated_quota_allows_launch(usage, now=NOW)
        or weekly_quota_allows_launch(usage, now=NOW)
    )


# --- Mode selection ---------------------------------------------------------------------------


async def test_login_mode_reads_the_usage_command(claude: FakeClaude) -> None:
    claude.answer("usage", LOGIN_USAGE)
    claude.answer("minimal", MEASURED)

    assert await claude.read() == LOGIN_RESULT
    assert claude.kinds() == ["auth", "usage"]
    assert claude.calls()[0][2][:2] == ["auth", "status"]
    assert claude.calls()[1][2] == [
        "-p", "--model", "claude-opus-5-5", "--output-format", "json", "/usage",
    ]


async def test_token_mode_reads_the_measured_event(claude: FakeClaude) -> None:
    claude.token()
    claude.answer("minimal", MEASURED)

    usage = await claude.read()

    assert isinstance(usage, ClaudeUsage), f"limits were not read: {usage!r}"
    assert (usage.session_used_percent, usage.week_used_percent) == (40, 41)
    assert parse_reset_at(usage.session_reset_text, now=NOW) == instant(FIVE_HOUR_RESET)
    assert parse_reset_at(usage.week_reset_text, now=NOW) == instant(WEEK_RESET)
    assert claude.kinds() == ["auth", "minimal"]
    assert claude_usage.parse_rate_limit_events(MEASURED) == usage

    _, cwd, argv = claude.calls()[1]
    options = {name: argv[argv.index(name) + 1] for name in argv[:-1] if name.startswith("--")}
    assert cwd == str(claude.directory)
    assert "-p" in argv
    assert options["--model"] == "claude-haiku-4-5"
    assert options["--tools"] == ""
    assert options["--system-prompt"].strip()
    assert options["--output-format"] == "stream-json"
    assert {"--verbose", "--no-session-persistence"} <= set(argv)
    assert argv[-1].strip() and not argv[-1].startswith("-")


async def test_minimal_request_does_not_wait_for_the_callers_stdin(
    claude: FakeClaude, short_timeouts: None
) -> None:
    claude.token()
    claude.answer("minimal", MEASURED)
    (claude.directory / "minimal.reads_stdin").touch()
    open_pipe, writer = os.pipe()
    saved = os.dup(0)
    os.dup2(open_pipe, 0)
    try:
        usage = await claude.read()
    finally:
        os.dup2(saved, 0)
        for descriptor in (saved, open_pipe, writer):
            os.close(descriptor)

    assert isinstance(usage, ClaudeUsage), f"the request waited for stdin: {usage!r}"


@pytest.mark.parametrize(
    ("status", "code"),
    [
        pytest.param("", 1, id="failed"),
        pytest.param(json.dumps({"loggedIn": False, "authMethod": "none"}), 1, id="logged-out"),
        pytest.param("", 0, id="empty"),
        pytest.param("Logged in with oauth_token", 0, id="plain-text"),
        pytest.param(b"\xff\xfe\x00", 0, id="not-utf8"),
        pytest.param('["oauth_token"]', 0, id="not-an-object"),
        pytest.param('{"loggedIn": true}', 0, id="no-method"),
        pytest.param('{"authMethod": null}', 0, id="null-method"),
        pytest.param('{"authMethod": ["oauth_token"]}', 0, id="list-method"),
        pytest.param('{"authMethod": "claude.ai", "was": "oauth_token"}', 0, id="other-field"),
    ],
)
async def test_unreadable_auth_status_falls_back_to_usage(
    claude: FakeClaude, status: str | bytes, code: int
) -> None:
    claude.answer("auth", status, code=code)
    claude.answer("usage", LOGIN_USAGE)

    assert await claude.read() == LOGIN_RESULT
    assert claude.kinds() == ["auth", "usage"]


async def test_hung_auth_status_is_killed_and_falls_back_to_usage(
    claude: FakeClaude, short_timeouts: None
) -> None:
    claude.hang("auth")
    claude.answer("usage", LOGIN_USAGE)

    assert await claude.read() == LOGIN_RESULT
    assert claude.kinds() == ["auth", "usage"]
    assert claude.is_gone("auth")


async def test_every_read_determines_the_mode_again(claude: FakeClaude) -> None:
    claude.answer("usage", LOGIN_USAGE)
    claude.answer("minimal", MEASURED)
    sessions = []
    for switch in (claude.login, claude.token, claude.login):
        switch()
        usage = await claude.read()
        sessions.append(getattr(usage, "session_used_percent", usage))

    assert sessions == [25, 40, 25]


# --- Reading the event ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("utilization", "percent"),
    [(0, 0), (1, 100), (0.29, 29), (0.404, 40), (0.996, 100), (1.3, 100), (-0.1, 0)],
)
async def test_utilization_becomes_a_whole_percentage(
    claude: FakeClaude, utilization: float, percent: int
) -> None:
    claude.token()
    claude.answer("minimal", event(window(utilization, FIVE_HOUR_RESET), SEVEN_DAY))

    usage = await claude.read()

    assert isinstance(usage, ClaudeUsage), f"limits were not read: {usage!r}"
    assert (usage.session_used_percent, usage.week_used_percent) == (percent, 41)


async def test_last_event_wins_and_other_lines_are_ignored(claude: FakeClaude) -> None:
    claude.token()
    older = event(window(0.1, FIVE_HOUR_RESET), window(0.2, WEEK_RESET))
    noise = ["", "Warning: slow network", "null", "42", '["rate_limit_event"]', "{broken"]
    after = json.dumps({"type": "result", "result": "ok"})
    claude.answer("minimal", "\n".join([*noise, older, *noise, MEASURED, after, *noise]))

    usage = await claude.read()

    assert isinstance(usage, ClaudeUsage), f"limits were not read: {usage!r}"
    assert (usage.session_used_percent, usage.week_used_percent) == (40, 41)


async def test_unused_session_may_have_no_reset(claude: FakeClaude) -> None:
    claude.token()
    claude.answer("minimal", event(window(0), SEVEN_DAY, resets_at=ABSENT))

    usage = await claude.read()

    assert isinstance(usage, ClaudeUsage), f"limits were not read: {usage!r}"
    assert (usage.session_used_percent, usage.session_reset_text) == (0, "")


@pytest.mark.parametrize(
    "reset",
    [
        pytest.param(dt.datetime(2026, 12, 25, 12, 40, tzinfo=dt.UTC), id="minutes"),
        pytest.param(dt.datetime(2026, 12, 25, 22, 0, tzinfo=dt.UTC), id="whole-hour"),
        pytest.param(dt.datetime(2026, 12, 5, 0, 5, tzinfo=dt.UTC), id="after-midnight"),
        pytest.param(dt.datetime(2026, 12, 5, 12, 0, tzinfo=dt.UTC), id="noon"),
        pytest.param(dt.datetime(2027, 1, 1, 0, 0, tzinfo=dt.UTC), id="new-year"),
    ],
)
async def test_reset_text_gives_every_parser_the_same_instant(
    claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, reset: dt.datetime
) -> None:
    claude.token()
    timestamp = int(reset.timestamp())
    claude.answer("minimal", event(window(0.1, timestamp), window(0.9, timestamp)))
    with monkeypatch.context() as patch:
        patch.setenv("TZ", "Asia/Tokyo")  # the host's zone must not leak into the text
        time.tzset()
        try:
            usage = await claude.read()
        finally:
            patch.undo()
            time.tzset()

    assert isinstance(usage, ClaudeUsage), f"limits were not read: {usage!r}"
    a_day_before = reset - dt.timedelta(days=1)
    assert parse_reset_at(usage.session_reset_text, now=a_day_before) == reset
    assert parse_reset_at(usage.week_reset_text, now=a_day_before) == reset
    # With 10% left the weekly gate opens exactly when less than a day remains to the reset.
    assert not weekly_quota_allows_launch(usage, now=a_day_before)
    assert weekly_quota_allows_launch(usage, now=a_day_before + dt.timedelta(minutes=1))


# --- Refused requests -------------------------------------------------------------------------


@pytest.mark.parametrize("code", [0, 1])
@pytest.mark.parametrize(
    ("output", "used", "reset"),
    [
        pytest.param(
            event(window(0.97, FIVE_HOUR_RESET, "rejected"), SEVEN_DAY, status="rejected"),
            (100, 41), FIVE_HOUR_RESET, id="five-hour",
        ),
        pytest.param(
            event(FIVE_HOUR, window(0.97, WEEK_RESET, "rejected"), status="rejected",
                  limit_type="seven_day", resets_at=WEEK_RESET),
            (40, 100), WEEK_RESET, id="weekly",
        ),
        pytest.param(
            event(FIVE_HOUR, window(0.97, WEEK_RESET, "rejected")),
            (40, 100), WEEK_RESET, id="only-the-window-says-rejected",
        ),
        pytest.param(
            event(window(0.5, FIVE_HOUR_RESET, ABSENT), SEVEN_DAY, status="rejected"),
            (100, 41), FIVE_HOUR_RESET, id="only-the-event-says-rejected",
        ),
        pytest.param(
            event(FIVE_HOUR, window(0.97), status="rejected",
                  limit_type="seven_day", resets_at=WEEK_RESET),
            (40, 100), WEEK_RESET, id="reset-only-on-the-event",
        ),
    ],
)
async def test_rejected_window_is_fully_used(
    claude: FakeClaude, output: str, used: tuple[int, int], reset: int, code: int
) -> None:
    claude.token()
    claude.answer("minimal", output, code=code, err="limit reached")

    usage = await claude.read()

    assert isinstance(usage, ClaudeUsage), f"limits were not read: {usage!r}"
    assert (usage.session_used_percent, usage.week_used_percent) == used
    assert quota_retry_at(usage, now=NOW) == instant(reset) + QUOTA_RESET_BUFFER


@pytest.mark.parametrize(
    ("output", "reset", "missing_reset"),
    [
        pytest.param(
            event(window(1, FIVE_HOUR_RESET, "rejected"), status="rejected"),
            FIVE_HOUR_RESET, "week_reset_text", id="weekly-omitted",
        ),
        pytest.param(
            event(seven_day=window(1, WEEK_RESET, "rejected"), status="rejected",
                  limit_type="seven_day", resets_at=WEEK_RESET),
            WEEK_RESET, "session_reset_text", id="five-hour-omitted",
        ),
        pytest.param(
            event(status="rejected", limit_type="seven_day", resets_at=WEEK_RESET),
            WEEK_RESET, "session_reset_text", id="both-omitted",
        ),
    ],
)
async def test_window_omitted_by_a_refusal_never_counts_as_free(
    claude: FakeClaude, output: str, reset: int, missing_reset: str
) -> None:
    claude.token()
    claude.answer("minimal", output, code=1)

    usage = await claude.read()

    assert isinstance(usage, ClaudeUsage), f"limits were not read: {usage!r}"
    assert (usage.session_used_percent, usage.week_used_percent) == (100, 100)
    assert getattr(usage, missing_reset) == ""
    assert every_gate_is_closed(usage)
    assert quota_retry_at(usage, now=NOW) == instant(reset) + QUOTA_RESET_BUFFER


@pytest.mark.parametrize(
    "limit_type", ["seven_day_opus", "five_hour_extra", "overage", "", None, ABSENT]
)
async def test_refusal_on_an_unknown_window_is_an_error(
    claude: FakeClaude, limit_type: Any
) -> None:
    claude.token()
    refused = event(FIVE_HOUR, SEVEN_DAY, status="rejected", limit_type=limit_type)
    claude.answer("minimal", refused, code=1)

    assert isinstance(await claude.read(), ClaudeUsageError)
    assert claude.kinds() == ["auth", "minimal"]


# --- Unusable answers -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "output",
    [
        pytest.param("", id="empty"),
        pytest.param(json.dumps({"type": "result", "result": "ok"}), id="no-event"),
        pytest.param('{"type": "rate_limit_event"}', id="no-info"),
        pytest.param('{"type": "rate_limit_event", "rate_limit_info": []}', id="info-is-a-list"),
        pytest.param(event(), id="no-windows"),
        pytest.param(event(FIVE_HOUR), id="no-weekly"),
        pytest.param(event(seven_day=SEVEN_DAY), id="no-five-hour"),
        pytest.param(event(None, SEVEN_DAY), id="null-window"),
        pytest.param(event(FIVE_HOUR, 0.41), id="window-is-a-number"),
        pytest.param(event(window(ABSENT, FIVE_HOUR_RESET), SEVEN_DAY), id="no-utilization"),
        pytest.param(event(window("40%", FIVE_HOUR_RESET), SEVEN_DAY), id="text-utilization"),
        pytest.param(event(window(True, FIVE_HOUR_RESET), SEVEN_DAY), id="bool-utilization"),
        pytest.param(event(window(float("nan"), FIVE_HOUR_RESET), SEVEN_DAY), id="nan"),
        pytest.param(event(FIVE_HOUR, window(0.41)), id="no-weekly-reset"),
        pytest.param(event(FIVE_HOUR, window(0.41, "soon")), id="text-weekly-reset"),
        pytest.param(event(FIVE_HOUR, window(0.41, 10**20)), id="impossible-weekly-reset"),
        pytest.param(
            event(window(1, FIVE_HOUR_RESET, "rejected")), id="omission-without-event-refusal"
        ),
        pytest.param(MEASURED + "\n" + event(), id="last-event-is-unusable"),
    ],
)
async def test_unusable_answer_is_an_error_not_zero(claude: FakeClaude, output: str) -> None:
    claude.token()
    claude.answer("minimal", output)

    assert isinstance(await claude.read(), ClaudeUsageError)
    assert claude.kinds() == ["auth", "minimal"]


@pytest.mark.parametrize("code", [0, 1])
async def test_error_does_not_repeat_raw_cli_output(claude: FakeClaude, code: int) -> None:
    claude.token()
    claude.answer(
        "minimal",
        f"Current session: {SECRET}\n" + json.dumps({"type": "result", "result": SECRET}),
        code=code,
        err=f"401 stderr-marker {SECRET}",
    )

    error = await claude.read()

    assert claude.kinds() == ["auth", "minimal"]
    assert isinstance(error, ClaudeUsageError)
    for leaked in (SECRET, "stderr-marker", "Current session"):
        assert leaked not in f"{error} {error.diagnostic}"


# --- Hangs, cancellation and recovery ---------------------------------------------------------


async def test_hung_minimal_request_times_out_and_the_next_read_recovers(
    claude: FakeClaude, short_timeouts: None
) -> None:
    claude.token()
    claude.hang("minimal")

    assert isinstance(await claude.read(), TimeoutError)
    assert claude.kinds() == ["auth", "minimal"]
    assert claude.is_gone("minimal")

    claude.answer("minimal", MEASURED)
    assert getattr(await claude.read(), "session_used_percent", None) == 40


@pytest.mark.parametrize(
    ("kind", "expected_calls"),
    [("auth", ["auth"]), ("minimal", ["auth", "minimal"])],
)
async def test_cancellation_kills_the_running_child(
    claude: FakeClaude, kind: str, expected_calls: list[str]
) -> None:
    claude.token()
    claude.hang(kind)
    reading = asyncio.create_task(claude.read())
    for _ in range(500):
        if claude.pid(kind) is not None or reading.done():
            break
        await asyncio.sleep(0.01)
    assert claude.pid(kind) is not None, f"the {kind} call was never started"

    reading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reading

    assert claude.is_gone(kind)
    assert claude.kinds() == expected_calls


@pytest.mark.parametrize(
    ("wait", "delay"),
    [(wait_for_claude_quota_reset, 300), (wait_for_automated_quota_admission, 600)],
)
async def test_waiting_run_continues_after_a_revoked_token_is_replaced(
    claude: FakeClaude, monkeypatch: pytest.MonkeyPatch, wait: Callable[..., Any], delay: int
) -> None:
    claude.token()
    claude.answer("minimal", json.dumps({"type": "result", "result": "401"}), code=1, err="401")
    settings = Settings(
        slack_user_id="UOWNER", bot_token="xoxb-test", app_token="xapp-test",
        claude_cli=claude.cli,
    )
    soon = int(time.time()) + 3600
    delays: list[float] = []

    async def replace_token_on_second_sleep(seconds: float) -> None:
        delays.append(seconds)
        assert len(delays) <= 3, "the run kept waiting after the token was replaced"
        if len(delays) == 2:
            claude.answer("minimal", event(window(0.05, soon), window(0.05, soon)))

    monkeypatch.setattr("sloperator.agents.asyncio.sleep", replace_token_on_second_sleep)

    await wait(settings, context="test run")

    assert delays[:2] == [delay, delay]
    assert claude.kinds() == ["auth", "minimal"] * 3


# --- Operator notice --------------------------------------------------------------------------


def test_authentication_notice_names_both_renewal_commands() -> None:
    notice = authentication_failure_notice("claude", "UOWNER")

    assert "<@UOWNER>" in notice
    assert "claude auth login" in notice
    assert "claude setup-token" in notice


def test_codex_authentication_notice_is_unchanged() -> None:
    assert authentication_failure_notice("codex", "UOWNER") == (
        "<@UOWNER> ⚠️ Codex потерял авторизацию, поэтому агент остановлен сразу "
        "без повторных попыток. Выполните `codex login`, проверьте вход и запустите "
        "задачу повторно."
    )


# --- Login path as it worked before -----------------------------------------------------------


@pytest.mark.parametrize(
    ("output", "code"),
    [
        pytest.param(LOGIN_USAGE, 1, id="non-zero-exit"),
        pytest.param("not json", 0, id="malformed-json"),
        pytest.param(usage_reply("Current session: unavailable"), 0, id="no-limits"),
    ],
)
async def test_login_path_still_rejects_bad_usage_output(
    claude: FakeClaude, output: str, code: int
) -> None:
    claude.answer("usage", output, code=code)

    assert isinstance(await claude.read(), ClaudeUsageError)


async def test_login_path_still_kills_a_hung_usage_command(
    claude: FakeClaude, short_timeouts: None
) -> None:
    claude.hang("usage")

    assert isinstance(await claude.read(), TimeoutError)
    assert claude.is_gone("usage")


async def test_missing_cli_is_still_an_os_error(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        await read_usage(tmp_path / "absent", cwd=tmp_path)
