"""The "Recalculate" button of the UG CRM alerts, driven through the real Slack app.

Only the Slack Web API transport is fake. The recalculation script is a real process started
from a temporary workspace, so its arguments, environment, output and end are observed for real.
"""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import os
import re
import sqlite3
import sys
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
import pytest_asyncio
from slack_bolt.request.async_request import AsyncBoltRequest
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from sloperator.automation_controls import AutomationControls
from sloperator.bot import create_app
from sloperator.config import Settings
from sloperator.store import EventStore

CHANNEL = "CCRM"
USER = "UANYONE"
MESSAGE = "1790000000.000100"
DAY = "2026-12-10"
OTHER_DAY = "2026-12-11"
TEXT = "*Revenue digest*\n\n• Total: $1,234 &amp; more <https://example.com|details>\n```a  b```"
RUNNING = f"Recalculating 10.12… requested by <@{USER}>"
FAILED = "Recalculation failed."
BUSY = "Already recalculating."
NOT_LOADED = "Revenue for 10.12 is still not fully loaded, the numbers may change."
WAIT_SECONDS = 20.0

FAKE_PYTHON = f'#!/bin/sh\nFAKE_VENV=workspace exec "{sys.executable}" "$@"\n'
FAKE_SCRIPT = '''
import json, os, signal, subprocess, sys, time
from pathlib import Path

root = Path(__file__).resolve().parent.parent
log = root / "calls.jsonl"


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


plan = json.loads((root / "plan.json").read_text())
step = plan.get(sys.argv[-1]) or plan["default"]
if step.get("ignore_sigterm"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
earlier = [json.loads(line)["pid"] for line in log.read_text().splitlines()]
child = None
if step.get("child"):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
call = {
    "child": child and child.pid,
    "pid": os.getpid(),
    "argv": sys.argv[1:],
    "in_workspace": Path.cwd() == root,
    "venv": os.environ.get("FAKE_VENV"),
    "preflight": os.environ.get("UG_SKIP_PREFLIGHT"),
    "still_alive": [pid for pid in earlier if alive(pid)],
}
with log.open("a") as stream:
    stream.write(json.dumps(call) + "\\n")
gate = step.get("gate")
give_up = time.monotonic() + 60
while gate and not any((root / name).exists() for name in (gate, "teardown")):
    if time.monotonic() > give_up:
        break
    time.sleep(0.01)
sys.stderr.write(step.get("stderr", ""))
sys.stderr.flush()
sys.stdout.buffer.write(step["stdout"].encode("utf-8", "surrogateescape"))
sys.stdout.flush()
sys.exit(step.get("exit", 0))
'''

Hook = Callable[[dict[str, Any]], Awaitable[None]]


def result(text: str = TEXT, *, loaded: bool = True, **step: Any) -> dict[str, Any]:
    return {"stdout": json.dumps({"text": text, "loaded": loaded}) + "\n", **step}


def failure(code: int, error: str | None = None, **step: Any) -> dict[str, Any]:
    stdout = "" if error is None else json.dumps({"error": error}) + "\n"
    return {"stdout": stdout, "exit": code, **step}


def slack_error(code: str) -> SlackApiError:
    return SlackApiError(f"Slack error {code}", {"ok": False, "error": code})


class FakeSlack:
    """Slack Web API: keeps the visible messages and can fail or wait per method."""

    def __init__(self) -> None:
        self.messages: dict[str, dict[str, Any]] = {}
        self.ephemerals: list[dict[str, Any]] = []
        self.hooks: dict[str, Hook] = {}
        self.update_limit = 4_000
        self._numbers = count(1)

    async def api_call(
        self, client: AsyncWebClient, api_method: str, **kwargs: Any
    ) -> AsyncSlackResponse:
        payload: dict[str, Any] = {}
        for part in ("params", "data", "json"):
            payload.update(kwargs.get(part) or {})
        if (hook := self.hooks.get(api_method)) is not None:
            await hook(payload)
        data: dict[str, Any] = {"ok": True}
        if api_method == "auth.test":
            data |= {"user_id": "UBOT", "bot_id": "BBOT", "team_id": "T1", "user": "bot"}
        elif api_method == "users.list":
            data["members"] = []
        elif api_method == "chat.postMessage":
            ts = f"1790009999.{next(self._numbers):06d}"
            self.messages[ts] = payload
            data |= {"ts": ts, "channel": payload["channel"]}
        elif api_method == "chat.postEphemeral":
            self.ephemerals.append(payload)
        elif api_method == "chat.update":
            message = self.messages.get(payload["ts"])
            if message is None or message["channel"] != payload["channel"]:
                raise slack_error("message_not_found")
            if len(payload["text"]) > self.update_limit:
                raise slack_error("msg_too_long")
            message["text"] = payload["text"]
            data |= {"ts": payload["ts"], "channel": payload["channel"]}
        else:
            raise AssertionError(f"unexpected Slack call {api_method}")
        return AsyncSlackResponse(
            client=client, http_verb="POST", api_url=api_method, req_args={},
            data=data, headers={}, status_code=200,
        )

    def texts(self) -> list[str]:
        return [message["text"] for message in self.messages.values()]

    def fail(self, method: str, error: Exception, *, after: int = 0) -> None:
        """Make a method fail once it has been called `after` times."""
        calls = count()

        async def hook(payload: dict[str, Any]) -> None:
            if next(calls) >= after:
                raise error

        self.hooks[method] = hook


class Clock:
    """Move the event loop's clock without waiting, whatever asyncio timer the code uses."""

    def __init__(self) -> None:
        loop = asyncio.get_running_loop()
        real = loop.time
        self.offset = 0.0
        loop.time = lambda: real() + self.offset  # type: ignore[method-assign]

    async def advance(self, seconds: float) -> None:
        self.offset += seconds
        await asyncio.sleep(0.05)


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.workspace = tmp_path / "workspace"
        python = self.workspace / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text(FAKE_PYTHON)
        python.chmod(0o755)
        self.script = self.workspace / "scripts" / "crm_alerts.py"
        self.script.parent.mkdir()
        self.script.write_text(FAKE_SCRIPT)
        self.log = self.workspace / "calls.jsonl"
        self.log.touch()
        self.plan(default=result())
        self.settings = Settings(
            slack_user_id="UOWNER",
            bot_token="xoxb-test",
            app_token="xapp-test",
            database_path=tmp_path / "state.sqlite3",
            agent_workspace=self.workspace,
        )
        self.store = EventStore(self.settings.database_path)
        self.store.initialize()
        self.controls = AutomationControls(tmp_path / "automation-controls.json")
        self.slack = FakeSlack()
        self.crashes: list[dict[str, Any]] = []
        self.orchestrator = MagicMock(submit=AsyncMock())
        self.start_app()

    def start_app(self) -> None:
        self.app = create_app(
            self.settings, self.store, self.orchestrator, MagicMock(),
            automation_controls=self.controls,
        )

    def plan(self, **steps: dict[str, Any]) -> None:
        """Set what the script does: `default`, or per day as `d2026_12_10`."""
        named = {key.removeprefix("d").replace("_", "-") if key != "default" else key: value
                 for key, value in steps.items()}
        (self.workspace / "plan.json").write_text(json.dumps({"default": result(), **named}))

    def release(self, gate: str) -> None:
        (self.workspace / gate).touch()

    def calls(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def runs(self) -> dict[str, str]:
        """Calendar rows of this trigger: message ts -> status."""
        rows = [row for row in self.store.list_slack_trigger_runs()
                if row["trigger"] == "crm-recalc"]
        found = {row["message_ts"]: row["status"] for row in rows}
        assert len(found) == len(rows)
        assert {row["channel_id"] for row in rows} <= {CHANNEL}
        return found

    async def press(
        self,
        value: Any = f"digest:{DAY}",
        *,
        user: str = USER,
        ts: str = MESSAGE,
        thread_ts: str | None = None,
        action_id: str = "crm_alerts_recalc",
    ) -> int:
        """Deliver one press through the real app and return the acknowledgement status."""
        message: dict[str, Any] = {"type": "message", "ts": ts, "text": "digest", "bot_id": "BBOT"}
        container = {"type": "message", "message_ts": ts, "channel_id": CHANNEL}
        if thread_ts is not None:
            message["thread_ts"] = container["thread_ts"] = thread_ts
        action = {"type": "button", "action_id": action_id, "block_id": "b", "action_ts": "1.2"}
        if value is not None:
            action["value"] = value
        body = {
            "type": "block_actions",
            "team": {"id": "T1", "domain": "example"},
            "user": {"id": user, "username": "someone", "team_id": "T1"},
            "api_app_id": "A1",
            "channel": {"id": CHANNEL, "name": "ug-crm-alerts"},
            "container": container,
            "message": message,
            "actions": [action],
        }
        request = AsyncBoltRequest(body=body, mode="socket_mode")
        dispatch = asyncio.ensure_future(self.app.async_dispatch(request))
        done, _ = await asyncio.wait({dispatch}, timeout=WAIT_SECONDS / 4)
        if not done:
            dispatch.cancel()
            pytest.fail("the press is not acknowledged while the work is still going on")
        return dispatch.result().status

    async def until(self, condition: Callable[[], Any], what: str) -> None:
        for _ in range(int(WAIT_SECONDS / 0.02)):
            if condition():
                return
            await asyncio.sleep(0.02)
        pytest.fail(f"timed out waiting for: {what}; Slack shows {self.slack.texts()}")

    async def drain(self) -> None:
        """Wait for every background task; none of them may end with an unhandled error."""
        others = asyncio.all_tasks() - {asyncio.current_task()}
        if others:
            _, pending = await asyncio.wait(others, timeout=WAIT_SECONDS)
            assert not pending, f"background work never ends; Slack shows {self.slack.texts()}"
        del others
        gc.collect()
        await asyncio.sleep(0)
        assert self.crashes == []

    def cancel_everything(self) -> None:
        """Cancel every task at once, as `asyncio.run` does when the service stops."""
        for task in asyncio.all_tasks() - {asyncio.current_task()}:
            task.cancel()

    async def stop_service(self) -> None:
        self.cancel_everything()
        await self.drain()


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def squashed(text: str) -> str:
    return "".join(text.split())


@pytest_asyncio.fixture
async def crm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Harness]:
    harness = Harness(tmp_path)

    async def api_call(client: AsyncWebClient, api_method: str, **kwargs: Any) -> Any:
        return await harness.slack.api_call(client, api_method, **kwargs)

    monkeypatch.setattr(AsyncWebClient, "api_call", api_call)
    asyncio.get_running_loop().set_exception_handler(
        lambda loop, context: harness.crashes.append(context)
    )
    yield harness
    harness.release("teardown")


# --- The press and its answer ---


@pytest.mark.parametrize("thread_ts", [None, "1789999999.000001"])
async def test_c1_press_is_acknowledged_first_and_answered_in_the_thread(
    crm: Harness, thread_ts: str | None
) -> None:
    crm.plan(default=result(gate="go"))

    assert await crm.press(thread_ts=thread_ts) == 200
    await crm.until(crm.calls, "the script to start")

    assert crm.slack.texts() == [RUNNING]
    (status,) = crm.slack.messages.values()
    assert status["channel"] == CHANNEL
    assert status["thread_ts"] == (thread_ts or MESSAGE)
    crm.release("go")
    await crm.drain()
    assert len(crm.slack.messages) == 1
    assert crm.slack.texts()[0].endswith(TEXT)


@pytest.mark.parametrize("kind", ["digest", "watch"])
async def test_c2_script_gets_exact_arguments_in_the_workspace_virtualenv(
    crm: Harness, kind: str
) -> None:
    assert await crm.press(f"{kind}:{DAY}") == 200
    await crm.drain()

    (call,) = crm.calls()
    assert call["argv"] == ["--recalc", kind, "--date", DAY]
    assert call["in_workspace"] is True
    assert call["venv"] == "workspace"
    assert call["preflight"] == "1"


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "digest",
        f"weekly:{DAY}",
        f"Digest:{DAY}",
        f" digest:{DAY}",
        f"digest:{DAY}\n",
        f"digest:{DAY}; touch pwned",
        f"digest:{DAY} --force",
        "digest:2026-12-1",
        "digest:10.12.2026",
        "digest:2026-13-45",
        "digest:٢٠٢٦-12-10",
    ],
)
async def test_c2_malformed_value_is_acknowledged_and_ignored(crm: Harness, value: Any) -> None:
    assert await crm.press(value) == 200
    await crm.drain()

    assert crm.calls() == []
    assert crm.slack.messages == {} and crm.slack.ephemerals == []
    assert crm.runs() == {}


@pytest.mark.parametrize("loaded", [True, False])
async def test_c3_result_replaces_the_status_message(crm: Harness, loaded: bool) -> None:
    crm.plan(default=result(loaded=loaded))
    before = datetime.now(UTC)

    assert await crm.press() == 200
    await crm.drain()

    (text,) = crm.slack.texts()
    minutes = {
        f"{before + timedelta(minutes=step):%H:%M}" for step in range(3)
    }
    header, rest = text.split("\n", 1)
    match = re.fullmatch(rf"Recalculated (\d\d:\d\d) UTC, requested by <@{USER}>", header)
    assert match is not None and match.group(1) in minutes
    assert rest == ("" if loaded else f"{NOT_LOADED}\n") + f"\n{TEXT}"


async def test_c5_a_press_after_the_end_gives_a_new_answer(crm: Harness) -> None:
    assert await crm.press() == 200
    await crm.drain()
    crm.plan(default=result("new numbers"))
    assert await crm.press(user="UOTHER") == 200
    await crm.drain()

    first, second = crm.slack.texts()
    assert first.endswith(TEXT)
    assert "<@UOTHER>" in second and second.endswith("\n\nnew numbers")
    assert crm.slack.ephemerals == []
    assert crm.runs() == dict.fromkeys(crm.slack.messages, "completed")


async def test_c6_switched_off_trigger_only_tells_the_person(crm: Harness) -> None:
    crm.controls.set_enabled("triggers", "crm-recalc", False)

    assert await crm.press() == 200
    await crm.drain()

    (notice,) = crm.slack.ephemerals
    assert (notice["channel"], notice["user"]) == (CHANNEL, USER)
    assert notice["text"] == "Recalculation is switched off."
    assert crm.calls() == [] and crm.slack.messages == {} and crm.runs() == {}

    crm.slack.fail("chat.postEphemeral", slack_error("user_not_in_channel"))
    assert await crm.press() == 200
    await crm.drain()
    assert crm.calls() == [] and crm.slack.messages == {}


# --- Failures of the script ---

UNREACHABLE = ("unreachable", "try again later")


@pytest.mark.parametrize(
    ("step", "phrases"),
    [
        (failure(75, "ClickHouse"), UNREACHABLE),
        (failure(75), UNREACHABLE),
        (failure(2, "bad date"), ("too old",)),
        (failure(1, "no data"), ("no data",)),
    ],
    ids=["75", "75-silent", "bad-date", "no-data"],
)
async def test_c4_known_failures_name_the_reason(
    crm: Harness, step: dict[str, Any], phrases: tuple[str, ...]
) -> None:
    crm.plan(default=step)
    assert await crm.press() == 200
    await crm.drain()

    (text,) = crm.slack.texts()
    assert all(phrase in text.lower() for phrase in phrases), text
    assert "\n" not in text and "Recalculating" not in text and "/" not in text
    assert crm.runs() == dict.fromkeys(crm.slack.messages, "failed")


@pytest.mark.parametrize(
    "step",
    [
        failure(1, "ValueError"),
        failure(1, "bad date"),
        failure(2, "ValueError"),
        failure(2, stderr="usage: crm_alerts.py [-h]\nerror: unrecognized arguments: --recalc\n"),
        {"stdout": "usage: crm_alerts.py [-h]\nbad date\n", "exit": 2},
        failure(0, "no data"),
        {"stdout": ""},
        {"stdout": "done\n"},
        {"stdout": '["text", "loaded"]\n'},
        {"stdout": json.dumps({"text": "", "loaded": True})},
        {"stdout": json.dumps({"loaded": True})},
        {"stdout": json.dumps({"text": ["a"], "loaded": True})},
        {"stdout": json.dumps({"text": TEXT})},
        {"stdout": json.dumps({"text": TEXT, "loaded": "false"})},
        {"stdout": json.dumps({"text": TEXT, "loaded": 1})},
        {"stdout": json.dumps({"text": TEXT, "loaded": True}) + "\nTraceback: late crash\n"},
    ],
    ids=[
        "error-type", "bad-date-exit-1", "exit-2-other-error", "old-script", "usage-on-stdout",
        "error-with-exit-0", "silent", "not-json", "list", "empty-text", "no-text", "text-type",
        "no-loaded", "loaded-string", "loaded-number", "json-not-last",
    ],
)
async def test_c4_other_failures_are_general(crm: Harness, step: dict[str, Any]) -> None:
    crm.plan(default=step)
    assert await crm.press() == 200
    await crm.drain()

    assert crm.slack.texts() == [FAILED]
    assert crm.runs() == dict.fromkeys(crm.slack.messages, "failed")


@pytest.mark.parametrize("missing", ["script", "virtualenv"])
async def test_f6_incomplete_checkout_is_a_general_failure(crm: Harness, missing: str) -> None:
    path = crm.script if missing == "script" else crm.workspace / ".venv" / "bin" / "python"
    path.unlink()

    assert await crm.press() == 200
    await crm.drain()

    assert crm.slack.texts() == [FAILED]


async def test_c4_detail_of_a_failure_is_logged_not_posted(
    crm: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    trace = 'Traceback (most recent call last):\n  File "/srv/crm_alerts.py"\nKeyError: secret\n'
    crm.plan(default=failure(1, "KeyError", stderr=trace))
    assert await crm.press() == 200
    await crm.drain()

    assert crm.slack.texts() == [FAILED]
    assert "KeyError" in caplog.text


async def test_f7_only_the_last_line_of_stdout_is_the_result(crm: Harness) -> None:
    noise = 'warning {not json}\n{"text": "stale", "loaded": false}\nbyte \udcff\n'
    step = result(stderr='{"text": "from stderr", "loaded": true}\nTraceback\n')
    crm.plan(default={**step, "stdout": noise + step["stdout"]})

    assert await crm.press() == 200
    await crm.drain()

    (text,) = crm.slack.texts()
    assert text.split("\n", 1)[1] == f"\n{TEXT}"


# --- Several presses ---


async def test_c5_second_press_on_a_running_message_starts_nothing(crm: Harness) -> None:
    crm.plan(default=result(gate="go"))
    assert await crm.press() == 200
    await crm.until(crm.calls, "the script to start")

    assert await crm.press(user="UOTHER") == 200
    await crm.until(lambda: crm.slack.ephemerals, "the busy notice")
    crm.release("go")
    await crm.drain()

    (notice,) = crm.slack.ephemerals
    assert (notice["channel"], notice["user"], notice["text"]) == (CHANNEL, "UOTHER", BUSY)
    assert len(crm.calls()) == 1 and len(crm.slack.messages) == 1


async def test_c5_two_messages_run_one_after_the_other(crm: Harness) -> None:
    crm.plan(d2026_12_10=result("first", gate="go"), d2026_12_11=result("second"))
    assert await crm.press() == 200
    await crm.until(crm.calls, "the first script to start")

    assert await crm.press(f"watch:{OTHER_DAY}", ts="1790000000.000200") == 200
    await crm.until(lambda: len(crm.slack.messages) == 2, "the waiting status message")
    await asyncio.sleep(0.3)
    assert len(crm.calls()) == 1
    assert crm.slack.texts()[1] == f"Recalculating 11.12… requested by <@{USER}>"
    crm.release("go")
    await crm.drain()

    assert [call["argv"][-1] for call in crm.calls()] == [DAY, OTHER_DAY]
    assert crm.calls()[1]["still_alive"] == []
    first, second = crm.slack.messages.values()
    assert first["text"].endswith("\n\nfirst") and first["thread_ts"] == MESSAGE
    assert second["text"].endswith("\n\nsecond")
    assert second["thread_ts"] == "1790000000.000200"


async def test_f3_simultaneous_presses_before_the_status_message(crm: Harness) -> None:
    posting = asyncio.Event()

    async def slow_post(payload: dict[str, Any]) -> None:
        await posting.wait()

    crm.slack.hooks["chat.postMessage"] = slow_post
    statuses = await asyncio.gather(crm.press(), crm.press())
    assert statuses == [200, 200]
    await crm.until(lambda: crm.slack.ephemerals, "the busy notice")
    posting.set()
    await crm.drain()

    assert [notice["text"] for notice in crm.slack.ephemerals] == [BUSY]
    assert len(crm.calls()) == 1
    (text,) = crm.slack.texts()
    assert text.endswith(TEXT)


async def test_f8_hung_script_is_gone_before_the_waiting_one_gets_its_full_time(
    crm: Harness,
) -> None:
    clock = Clock()
    crm.plan(
        d2026_12_10=result("late", gate="never", ignore_sigterm=True),
        d2026_12_11=result("second", gate="go"),
    )
    assert await crm.press() == 200
    await crm.until(crm.calls, "the first script to start")
    assert await crm.press(f"digest:{OTHER_DAY}", ts="1790000000.000200") == 200
    await crm.until(lambda: len(crm.slack.messages) == 2, "the waiting status message")
    assert await crm.press(f"digest:{OTHER_DAY}", ts="1790000000.000200") == 200
    await crm.until(lambda: crm.slack.ephemerals, "the busy notice")
    assert [notice["text"] for notice in crm.slack.ephemerals] == [BUSY]

    hung = crm.calls()[0]["pid"]
    await clock.advance(290)
    assert alive(hung) and crm.slack.texts()[0] == RUNNING
    await clock.advance(11)
    # The script ignores SIGTERM: let any grace period before the kill pass too.
    for _ in range(12):
        for _ in range(25):
            if len(crm.calls()) == 2:
                break
            await asyncio.sleep(0.04)
        else:
            await clock.advance(5)
            continue
        break
    assert len(crm.calls()) == 2, "the waiting run never started"
    waiting = crm.calls()[1]
    assert waiting["still_alive"] == []
    await crm.until(lambda: crm.slack.texts()[0] != RUNNING, "the timeout answer")
    assert all(phrase in crm.slack.texts()[0].lower() for phrase in UNREACHABLE)

    await clock.advance(285)
    assert alive(waiting["pid"])
    crm.release("go")
    await crm.drain()
    assert crm.slack.texts()[1].endswith("\n\nsecond")
    assert list(crm.runs().values()).count("failed") == 1


async def test_f8_child_process_of_a_hung_script_is_gone_too(crm: Harness) -> None:
    clock = Clock()
    crm.plan(default=result(gate="never", child=True))
    assert await crm.press() == 200
    await crm.until(crm.calls, "the script to start")
    (call,) = crm.calls()
    assert alive(call["pid"]) and alive(call["child"])

    await clock.advance(301)
    await crm.until(lambda: crm.slack.texts() != [RUNNING], "the timeout answer")
    await crm.until(lambda: not alive(call["child"]), "the end of the child process")
    await crm.drain()
    assert not alive(call["pid"])


async def test_f1_stop_while_the_running_row_is_still_being_written(
    crm: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = crm.store.record_pipeline_trigger_run
    started, go_on, written = threading.Event(), threading.Event(), threading.Event()
    failed = threading.Event()

    def slow_running_write(key: str, channel: str, ts: str, status: str, *rest: Any) -> None:
        if status == "running":
            started.set()
            go_on.wait(WAIT_SECONDS)
        write(key, channel, ts, status, *rest)
        (written if status == "running" else failed).set()

    monkeypatch.setattr(crm.store, "record_pipeline_trigger_run", slow_running_write)
    try:
        assert await crm.press() == 200
        await crm.until(started.is_set, "the write of the running row")
        crm.cancel_everything()
        # Code that does not wait for the first write gets its "failed" row in here, and the
        # late "running" row then replaces it. Correct code only waits, however long this takes.
        for _ in range(50):
            if failed.is_set():
                break
            await asyncio.sleep(0.02)
    finally:
        go_on.set()
    await crm.drain()
    await crm.until(written.is_set, "the end of the slow write")

    assert crm.slack.texts() == [FAILED]
    assert crm.runs() == dict.fromkeys(crm.slack.messages, "failed")
    assert crm.calls() == []


async def test_f1_stopping_the_service_ends_running_and_waiting_presses(crm: Harness) -> None:
    crm.plan(default=result(gate="never"))
    assert await crm.press() == 200
    await crm.until(crm.calls, "the script to start")
    assert await crm.press(f"digest:{OTHER_DAY}", ts="1790000000.000200") == 200
    await crm.until(lambda: len(crm.slack.messages) == 2, "the waiting status message")
    await asyncio.sleep(0.3)  # let the second press reach its place in the queue

    await crm.stop_service()

    (call,) = crm.calls()
    assert not alive(call["pid"])
    assert crm.slack.texts() == [FAILED, FAILED]
    assert crm.runs() == dict.fromkeys(crm.slack.messages, "failed")

    crm.start_app()
    crm.plan(default=result())
    assert await crm.press() == 200
    await crm.drain()
    assert crm.slack.texts()[2].endswith(TEXT)


# --- Slack and bookkeeping errors ---


@pytest.mark.parametrize(
    ("step", "status"), [(result(), "completed"), (failure(1, "boom"), "failed")]
)
async def test_f4_answer_is_posted_anew_when_the_status_cannot_be_updated(
    crm: Harness, step: dict[str, Any], status: str
) -> None:
    crm.plan(default=step)
    crm.slack.fail("chat.update", slack_error("message_not_found"))
    assert await crm.press(thread_ts="1789999999.000001") == 200
    await crm.drain()

    first, second = crm.slack.messages.values()
    assert second["thread_ts"] == first["thread_ts"] == "1789999999.000001"
    assert second["text"].endswith(TEXT if status == "completed" else FAILED)
    assert crm.runs() == {next(iter(crm.slack.messages)): status}


async def test_f4_undeliverable_answer_is_logged_and_a_new_press_works(
    crm: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    crm.slack.fail("chat.update", slack_error("message_not_found"))
    crm.slack.fail("chat.postMessage", slack_error("channel_is_archived"), after=1)
    assert await crm.press() == 200
    await crm.drain()

    assert list(crm.runs().values()) == ["failed"]
    assert [record for record in caplog.records if record.levelno >= logging.WARNING]

    crm.slack.hooks.clear()
    assert await crm.press() == 200
    await crm.drain()
    assert crm.slack.texts()[-1].endswith(TEXT)


@pytest.mark.parametrize(
    ("text", "limit"),
    [
        ("\n".join(f"row {number}: {number * 7}" for number in range(700)), 4_000),
        ("".join(f"{number:05d}" for number in range(2_000)), 4_000),
        ("\n".join(f"row {number}: {number * 7}" for number in range(250)), 3_000),
    ],
    ids=["lines", "one-line", "rejected-by-slack"],
)
async def test_f5_long_result_reaches_the_thread_whole(
    crm: Harness, text: str, limit: int
) -> None:
    assert len(text) > limit
    crm.slack.update_limit = limit
    crm.plan(default=result(text, loaded=False))
    assert await crm.press() == 200
    await crm.drain()

    shown = "\n".join(crm.slack.texts())
    assert squashed(text) in squashed(shown)
    assert "Recalculating" not in shown
    assert shown.count("Recalculated ") == 1 and shown.count(NOT_LOADED) == 1
    assert {message["thread_ts"] for message in crm.slack.messages.values()} == {MESSAGE}
    assert list(crm.runs().values()) == ["completed"]


@pytest.mark.parametrize(
    "error", [slack_error("not_in_channel"), aiohttp.ClientConnectionError("down")]
)
async def test_b9_without_a_status_message_the_script_is_not_run(
    crm: Harness, error: Exception
) -> None:
    crm.slack.fail("chat.postMessage", error)
    assert await crm.press() == 200
    await crm.drain()
    assert crm.calls() == [] and crm.runs() == {}

    crm.slack.hooks.clear()
    assert await crm.press() == 200
    await crm.drain()
    assert len(crm.calls()) == 1 and crm.slack.ephemerals == []


async def test_b9_failed_busy_notice_does_not_disturb_the_run(crm: Harness) -> None:
    crm.plan(default=result(gate="go"))
    crm.slack.fail("chat.postEphemeral", slack_error("user_not_in_channel"))
    assert await crm.press() == 200
    await crm.until(crm.calls, "the script to start")
    assert await crm.press() == 200
    crm.release("go")
    await crm.drain()

    (text,) = crm.slack.texts()
    assert text.endswith(TEXT) and len(crm.calls()) == 1


async def test_b8_run_is_in_the_calendar_from_start_to_end(crm: Harness) -> None:
    crm.plan(default=result(gate="go"))
    assert await crm.press() == 200
    await crm.until(crm.calls, "the script to start")
    (status_ts,) = crm.slack.messages
    assert crm.runs() == {status_ts: "running"}
    crm.release("go")
    await crm.drain()
    assert crm.runs() == {status_ts: "completed"}


async def test_b8_bookkeeping_error_does_not_break_the_answer(
    crm: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = MagicMock(side_effect=sqlite3.OperationalError("database is locked"))
    monkeypatch.setattr(crm.store, "record_pipeline_trigger_run", broken)
    assert await crm.press() == 200
    await crm.drain()

    broken.assert_called()
    (text,) = crm.slack.texts()
    assert text.endswith(TEXT)


async def test_b8_responder_works_without_a_store(crm: Harness) -> None:
    from sloperator.crm_recalc import CrmRecalcResponder

    body = {
        "type": "block_actions",
        "user": {"id": USER},
        "channel": {"id": CHANNEL},
        "container": {"type": "message", "message_ts": MESSAGE, "channel_id": CHANNEL},
        "message": {"ts": MESSAGE},
        "actions": [{"action_id": "crm_alerts_recalc", "value": f"digest:{DAY}"}],
    }
    await CrmRecalcResponder(crm.settings).handle(body, AsyncWebClient(token="xoxb-test"))

    (text,) = crm.slack.texts()
    assert text.endswith(TEXT)
