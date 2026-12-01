"""Acceptance tests: block a Jira task after the second consecutive DRI-caused failure.

Written by the independent test author from the specification, before the implementation.
Case ids (C1-C11, E1-E12, L4) refer to the code-pipeline cases of this change; tests are named
``test_c<N>_`` / ``test_e<N>_`` / ``test_l<N>_`` so one case group runs with
``pytest -k test_c<N>_``.

Everything runs offline through the public ``address_failure`` entry point:
- ``JiraRestReader`` reads (changelog, epic, author) are replaced by ``AsyncMock`` objects and
  every real HTTP request is refused;
- the workspace Jira helper is a stub interpreter in a temporary agent workspace. It records
  every argv and the content of any ``--markdown-file`` at call time, prints canned
  ``transitions`` output and can fail the Blocked transition;
- Slack is never called (the epic author resolves to nothing unless a test sets one).
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import importlib
import json
import logging
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from sloperator.automation_failure import address_failure
from sloperator.config import Settings
from sloperator.experiment_design_selector import JiraRestReader

ROOT = Path(__file__).resolve().parents[1]
JIRA_URL = "https://mu--se.atlassian.net"
SERVICE_ACCOUNT_ID = "712020:e603f3a9-4b70-4ed8-866f-280460a661c5"
HUMAN_ID = "557058:human"
PREVIOUS_ASSIGNEE = "557058:previous-assignee"
STATE_FILE = "dri_failure_streaks.json"
TASK_KEY_RE = re.compile(r"UMN-\d+")

DESIGN = "Experiment design automation failed:"
ANALYTICS = "Experiment analytics automation failed:"
FINALISATION = "Experiment finalisation failed:"
FINALIZATION = "Experiment finalization failed:"
PREFIXES = (DESIGN, ANALYTICS, FINALISATION, FINALIZATION)

BLOCK_ID = "777"
# From In Progress: a decoy transition *named* Blocked that leads elsewhere, the real one whose
# target status case-folds to "blocked" under a non-standard id, and the release targets.
TRANSITIONS_WITH_BLOCK = (
    "  92: Blocked  -> In Review\n"
    f"  {BLOCK_ID}: Put on hold  -> BLOCKED\n"
    "  231: Backlog  -> Backlog\n"
    "  241: Start working  -> To Do\n"
)
TRANSITIONS_WITHOUT_BLOCK = "  231: Backlog  -> Backlog\n  241: Start working  -> To Do\n"
BLOCKED_LINE = (
    "{link} is Blocked: second failure in a row that only the DRI can fix. "
    "Fix it now, then move the task to Backlog → To Do."
)
RETURNED_LINE = "{link} was returned to To Do; the job will take it again once fixed."

PREVIOUS_REASON = "hand-written sections occupy the write zone of page 800230747"
CURRENT_REASON = "hand-written content still occupies the write zone of page 800230747"

STUB_HELPER = """\
import json
import pathlib
import sys

state = pathlib.Path(sys.argv[1])
args = sys.argv[3:]
config = json.loads((state / "config.json").read_text(encoding="utf-8"))
record = {"argv": args}
if "--markdown-file" in args:
    index = args.index("--markdown-file")
    path = pathlib.Path(args[index + 1]) if index + 1 < len(args) else None
    record["markdown_path"] = str(path) if path else None
    try:
        record["markdown"] = path.read_text(encoding="utf-8") if path else None
    except OSError as error:
        record["markdown_error"] = str(error)
with (state / "calls.jsonl").open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(record) + "\\n")
command = args[0] if args else ""
if command == "transitions":
    sys.stdout.write(config["transitions"])
    sys.exit(0)
if command == "transition" and "--markdown-file" in args and config.get("fail_block"):
    sys.stderr.write("Jira transition failed: HTTP 400\\n")
    sys.exit(1)
sys.stdout.write("ok\\n")
"""


def link(key: str) -> str:
    return f"[{key}]({JIRA_URL}/browse/{key})"


def release_calls(key: str) -> list[tuple[str, ...]]:
    """The helper calls today's release_task makes for the fresh bot start below."""
    return [
        ("transitions", key),
        ("transition", key, "--id", "241"),
        ("set-start-date", key, "--clear"),
        ("set-assignee", key, "--account-id", PREVIOUS_ASSIGNEE),
    ]


def file_exists(path: str) -> bool:
    return Path(path).exists()


def jira_time(moment: dt.datetime) -> str:
    return moment.astimezone(dt.UTC).isoformat(timespec="milliseconds")


def status_change(moment: dt.datetime, author: str, src: str, dst: str) -> dict[str, Any]:
    return {
        "created": jira_time(moment),
        "author": {"accountId": author},
        "items": [{"field": "status", "fieldId": "status", "fromString": src, "toString": dst}],
    }


def bot_start(
    *, age: dt.timedelta = dt.timedelta(hours=1), mover: str = SERVICE_ACCOUNT_ID
) -> list[dict[str, Any]]:
    """Changelog of a To Do -> In Progress start that also assigned and dated the task."""
    started = dt.datetime.now(dt.UTC) - age
    bot = {"accountId": SERVICE_ACCOUNT_ID}
    return [
        {
            "created": jira_time(started - dt.timedelta(minutes=2)),
            "author": bot,
            "items": [
                {
                    "field": "assignee",
                    "fieldId": "assignee",
                    "from": PREVIOUS_ASSIGNEE,
                    "to": SERVICE_ACCOUNT_ID,
                }
            ],
        },
        {
            "created": jira_time(started - dt.timedelta(minutes=1)),
            "author": bot,
            "items": [
                {
                    "field": "Start date",
                    "fieldId": "customfield_10312",
                    "from": None,
                    "to": started.date().isoformat(),
                }
            ],
        },
        status_change(started, mover, "To Do", "In Progress"),
    ]


def moved_on_to_review() -> list[dict[str, Any]]:
    history = bot_start()
    later = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=20)
    return [*history, status_change(later, SERVICE_ACCOUNT_ID, "In Progress", "In Review")]


# --- state file, read without assuming one JSON layout -------------------------------------


def task_entries(data: Any) -> dict[str, Any]:
    """Return the mapping keyed by task keys, wherever the layout nests it."""
    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if any(isinstance(k, str) and TASK_KEY_RE.fullmatch(k) for k in node):
                return node
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return {}


def as_utc_time(value: Any) -> dt.datetime | None:
    """Read an ISO-8601 UTC string or a Unix epoch (seconds or milliseconds)."""
    if isinstance(value, str):
        try:
            moment = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if moment.tzinfo is None or moment.utcoffset() != dt.timedelta(0):
            return None
        return moment
    if isinstance(value, int | float) and not isinstance(value, bool):
        if 1.5e9 <= value <= 4e9:
            return dt.datetime.fromtimestamp(value, dt.UTC)
        if 1.5e12 <= value <= 4e12:
            return dt.datetime.fromtimestamp(value / 1000, dt.UTC)
    return None


def time_field(entry: Any) -> tuple[str, dt.datetime]:
    assert isinstance(entry, dict), f"a task entry must be an object, got {entry!r}"
    for name, value in entry.items():
        moment = as_utc_time(value)
        if moment is not None:
            return name, moment
    raise AssertionError(f"no UTC timestamp in the task entry {entry!r}")


def assert_entry(entry: Any, reason: str, after: dt.datetime) -> None:
    _, moment = time_field(entry)
    assert (
        after - dt.timedelta(seconds=2)
        <= moment
        <= dt.datetime.now(dt.UTC) + dt.timedelta(seconds=2)
    ), f"the recorded failure time {moment} is not the time of this failure"
    assert reason in [v for v in entry.values() if isinstance(v, str)], (
        f"the entry {entry!r} does not hold the bare reason {reason!r}"
    )


class Harness:
    """A temporary database directory, a stub agent workspace and mocked Jira reads."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.data_dir = tmp_path / "data"
        self.data_dir.mkdir()
        self.workspace = tmp_path / "workspace"
        self.stub_dir = tmp_path / "stub"
        self.stub_dir.mkdir()
        (self.stub_dir / "helper.py").write_text(STUB_HELPER, encoding="utf-8")
        interpreter = self.workspace / ".venv" / "bin" / "python"
        interpreter.parent.mkdir(parents=True)
        interpreter.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{self.stub_dir / "helper.py"}" '
            f'"{self.stub_dir}" "$@"\n',
            encoding="utf-8",
        )
        interpreter.chmod(interpreter.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)
        helper = self.workspace / ".claude" / "jira" / "jira_issue.py"
        helper.parent.mkdir(parents=True)
        helper.write_text("raise SystemExit('the stub interpreter never runs this')\n")
        self.configure()
        self.settings = Settings(
            slack_user_id="UOWNER",
            bot_token="test",
            app_token="test",
            jira_username="jira-user",
            jira_api_token="jira-token",
            database_path=self.data_dir / "sloperator.sqlite3",
            agent_workspace=self.workspace,
        )
        self.changelog = AsyncMock(return_value=bot_start())
        self.parent = AsyncMock(return_value="UMN-100")
        self.author = AsyncMock(return_value=None)
        monkeypatch.setattr(JiraRestReader, "issue_changelog", self.changelog)
        monkeypatch.setattr(JiraRestReader, "issue_parent_key", self.parent)
        monkeypatch.setattr(JiraRestReader, "issue_author", self.author)

    @property
    def state_path(self) -> Path:
        return self.data_dir / STATE_FILE

    def configure(
        self, transitions: str = TRANSITIONS_WITH_BLOCK, fail_block: bool = False
    ) -> None:
        config = {"transitions": transitions, "fail_block": fail_block}
        (self.stub_dir / "config.json").write_text(json.dumps(config), encoding="utf-8")

    def records(self) -> list[dict[str, Any]]:
        path = self.stub_dir / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def calls(self) -> list[tuple[str, ...]]:
        """Helper calls without the trailing identity flag (checked separately)."""
        return [tuple(a for a in r["argv"] if a != "--as-bot") for r in self.records()]

    def reset_calls(self) -> None:
        (self.stub_dir / "calls.jsonl").unlink(missing_ok=True)

    def entries(self) -> dict[str, Any]:
        assert self.state_path.is_file(), f"{STATE_FILE} was not written next to the database"
        return task_entries(json.loads(self.state_path.read_text(encoding="utf-8")))

    def recorded_keys(self) -> set[str]:
        """Task keys in the state file; an absent or empty file holds none."""
        if not self.state_path.is_file():
            return set()
        raw = self.state_path.read_text(encoding="utf-8").strip()
        return set(task_entries(json.loads(raw))) if raw else set()

    def set_age(self, key: str, age: dt.timedelta) -> None:
        """Make the recorded failure of `key` older, keeping the file's own representation."""
        assert self.state_path.is_file(), f"{STATE_FILE} was not written next to the database"
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        entry = task_entries(data)[key]
        name, _ = time_field(entry)
        moment = dt.datetime.now(dt.UTC) - age
        old = entry[name]
        if isinstance(old, str):
            text = moment.isoformat()
            entry[name] = text.replace("+00:00", "Z") if old.endswith("Z") else text
        elif old > 1e11:
            entry[name] = int(moment.timestamp() * 1000)
        else:
            entry[name] = moment.timestamp() if isinstance(old, float) else int(moment.timestamp())
        self.state_path.write_text(json.dumps(data), encoding="utf-8")

    async def fail(self, message: str, task_key: str | None = None) -> str:
        return await address_failure(SimpleNamespace(), self.settings, message, task_key=task_key)


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test may reach Jira, Confluence or Slack over the network."""
    import aiohttp

    monkeypatch.setattr(
        aiohttp.ClientSession,
        "_request",
        AsyncMock(side_effect=RuntimeError("network access is disabled in acceptance tests")),
    )
    monkeypatch.delenv("CONFLUENCE_PERSONAL_TOKEN", raising=False)
    monkeypatch.delenv("CONFLUENCE_TOKEN", raising=False)


@pytest.fixture
def h(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Harness:
    return Harness(tmp_path, monkeypatch)


def sloperator_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.levelno >= logging.WARNING and r.name.startswith("sloperator")
    ]


async def block_scenario(h: Harness) -> tuple[str, dict[str, Any]]:
    """Two DRI-caused failures of UMN-11776 while the bot's start is fresh."""
    key = "UMN-11776"
    await h.fail(f"{ANALYTICS} {key}: [DRI] {PREVIOUS_REASON}", task_key=key)
    h.reset_calls()
    text = await h.fail(f"{ANALYTICS} {key}: [DRI] {CURRENT_REASON}", task_key=key)
    records = h.records()
    assert records, "the second DRI-caused failure made no helper call"
    return text, records[-1]


# --- C1: tag parsing and removal for every prefix ------------------------------------------


@pytest.mark.parametrize("prefix", PREFIXES)
async def test_c1_keyed_tag_is_dri_and_removed(h: Harness, prefix: str) -> None:
    h.changelog.return_value = []
    started = dt.datetime.now(dt.UTC)
    reason = "the write zone holds hand-written sections"
    text = await h.fail(f"{prefix} UMN-101: [DRI] {reason}")
    assert text == f"{prefix} {link('UMN-101')}: {reason}"
    assert_entry(h.entries().get("UMN-101"), reason, started)


@pytest.mark.parametrize("prefix", PREFIXES)
async def test_c1_lowercase_tag_without_key_is_dri_and_removed(h: Harness, prefix: str) -> None:
    h.changelog.return_value = []
    started = dt.datetime.now(dt.UTC)
    reason = "the experiment setup contradicts the pitch"
    text = await h.fail(f"{prefix} [dri] {reason}", task_key="UMN-102")
    assert text == f"{prefix} {reason}"
    assert_entry(h.entries().get("UMN-102"), reason, started)


async def test_c1_author_address_then_prefix(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    from sloperator.slack_identity import DEFAULT_SLACK_MENTION_RESOLVER

    h.changelog.return_value = []
    h.author.return_value = "Jane Doe"
    monkeypatch.setattr(
        DEFAULT_SLACK_MENTION_RESOLVER, "user_id_for_name", AsyncMock(return_value="U123")
    )
    text = await h.fail(f"{DESIGN} UMN-103: [DRI] the pitch link is missing")
    assert (
        text
        == f"<@U123>, please take a look. {DESIGN} {link('UMN-103')}: the pitch link is missing"
    )


# --- C2: untagged or misplaced tags keep today's text ---------------------------------------

NON_DRI = [
    (f"{DESIGN} UMN-201: the page is missing and [DRI] appears later", None),
    (f"[DRI] {DESIGN} UMN-202: tag before the prefix", None),
    ("[DRI] UMN-203: no failure prefix at all", None),
    (f"{FINALISATION} agent exhausted its work-time limit.", "UMN-204"),
    (f"{ANALYTICS} UMN-205: the first line has no tag\n[DRI] the second line has one", None),
    (f"{FINALIZATION} UMN-206 Jira start verification failed", None),
]


def todays_text(message: str, key: str) -> str:
    """address_failure at f064ddd: stripped message, release line, every key linked."""
    body = f"{message.strip()}\n{key} was returned to To Do; the job will take it again once fixed."
    return TASK_KEY_RE.sub(lambda m: link(m.group(0)), body)


@pytest.mark.parametrize(("message", "task_key"), NON_DRI)
async def test_c2_non_dri_text_is_unchanged(h: Harness, message: str, task_key: str | None) -> None:
    key = task_key or TASK_KEY_RE.search(message).group(0)  # type: ignore[union-attr]
    text = await h.fail(message, task_key=task_key)
    assert text == todays_text(message, key)
    assert h.calls() == release_calls(key)
    assert not h.state_path.exists(), "a non-DRI failure must not create the state file"


# --- C3: first DRI-caused failure --------------------------------------------------------------


async def test_c3_first_dri_failure_is_recorded_and_released(h: Harness) -> None:
    key = "UMN-11776"
    started = dt.datetime.now(dt.UTC)
    text = await h.fail(f"{DESIGN} {key}: [DRI] {PREVIOUS_REASON}", task_key=key)
    assert_entry(h.entries().get(key), PREVIOUS_REASON, started)
    assert h.calls() == release_calls(key)
    assert all(r["argv"][-1] == "--as-bot" for r in h.records())
    assert text.endswith("\n" + RETURNED_LINE.format(link=link(key)))
    assert "[DRI]" not in text


# --- C4-C6: second DRI-caused failure blocks the task ------------------------------------------


async def test_c4_second_failure_transitions_to_blocked_only(h: Harness) -> None:
    key = "UMN-11776"
    _, block = await block_scenario(h)
    calls = h.calls()
    assert len(calls) == 2, f"expected transitions + Blocked transition, got {calls}"
    assert calls[0] == ("transitions", key)
    assert calls[1] == ("transition", key, "--id", BLOCK_ID, "--markdown-file", calls[1][-1])
    assert all("--as-bot" in r["argv"] for r in h.records())
    assert not any(c[0] in {"set-start-date", "set-assignee"} for c in calls)
    path = block.get("markdown_path")
    assert path and "markdown" in block, f"the comment file was not readable: {block}"
    assert not file_exists(path), "the temporary comment file must be deleted afterwards"


async def test_c5_block_comment_explains_and_tells_how_to_resume(h: Harness) -> None:
    _, block = await block_scenario(h)
    comment = block.get("markdown") or ""
    assert PREVIOUS_REASON in comment
    assert CURRENT_REASON in comment
    assert not re.search("[Ѐ-ӿ]", comment), "the comment must be in English"
    assert re.search(r"\bDRI\b", comment)
    assert re.search(r"\b(twice|two|second)\b", comment, re.IGNORECASE)
    assert re.search(r"in a row|consecutive", comment, re.IGNORECASE)
    assert re.search(r"\bfix", comment, re.IGNORECASE)
    assert "To Do" in comment
    assert "Backlog" in comment


async def test_c6_block_posts_the_blocked_line_and_clears_the_record(h: Harness) -> None:
    key = "UMN-11776"
    text, _ = await block_scenario(h)
    assert BLOCKED_LINE.format(link=link(key)) in text.splitlines()
    assert "was returned to" not in text
    assert "[DRI]" not in text
    assert text.startswith(f"{ANALYTICS} {link(key)}: {CURRENT_REASON}")
    assert key not in h.recorded_keys(), "the record must be removed after a successful block"


# --- C7: block step fails -> today's release --------------------------------------------------


@pytest.mark.parametrize("failure", ["helper-raises", "no-blocked-transition", "changelog-raises"])
async def test_c7_failed_block_falls_back_to_release(
    h: Harness, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    key = "UMN-701"
    await h.fail(f"{DESIGN} {key}: [DRI] {PREVIOUS_REASON}", task_key=key)
    h.reset_calls()
    if failure == "helper-raises":
        h.configure(fail_block=True)
    elif failure == "no-blocked-transition":
        h.configure(transitions=TRANSITIONS_WITHOUT_BLOCK)
    else:
        h.changelog.side_effect = [RuntimeError("HTTP 500"), bot_start(), bot_start()]
    caplog.clear()
    caplog.set_level(logging.WARNING)
    started = dt.datetime.now(dt.UTC)

    text = await h.fail(f"{DESIGN} {key}: [DRI] {CURRENT_REASON}", task_key=key)

    calls = h.calls()
    release = release_calls(key)
    assert calls[-len(release) :] == release, f"the release did not follow: {calls}"
    attempt = calls[: -len(release)]
    blocked_attempt = ("transition", key, "--id", BLOCK_ID, "--markdown-file")
    assert all(c == ("transitions", key) or c[:5] == blocked_attempt for c in attempt), attempt
    if failure == "helper-raises":
        assert any(c[:5] == blocked_attempt for c in attempt), "the Blocked move was not tried"
        path = next(r["markdown_path"] for r in h.records() if "markdown_path" in r)
        assert not file_exists(path), "the temporary comment file must be deleted afterwards"
    assert text.endswith("\n" + RETURNED_LINE.format(link=link(key)))
    assert "Blocked" not in text
    assert_entry(h.entries().get(key), CURRENT_REASON, started)
    assert sloperator_warnings(caplog), "the block error was not logged"


# --- C8: second failure, task not In Progress from the bot's own recent start ---------------


@pytest.mark.parametrize("situation", ["human-move", "in-review", "start-27h-ago"])
async def test_c8_no_jira_write_without_a_current_bot_start(h: Harness, situation: str) -> None:
    key = "UMN-801"
    history = {
        "human-move": bot_start(mover=HUMAN_ID),
        "in-review": moved_on_to_review(),
        "start-27h-ago": bot_start(age=dt.timedelta(hours=27)),
    }[situation]
    h.changelog.return_value = history
    await h.fail(f"{FINALISATION} [DRI] {PREVIOUS_REASON}", task_key=key)
    h.reset_calls()
    started = dt.datetime.now(dt.UTC)

    text = await h.fail(f"{FINALISATION} [DRI] {CURRENT_REASON}", task_key=key)

    writes = [c for c in h.calls() if c[0] != "transitions"]
    assert writes == [], f"no Jira write is allowed here, got {writes}"
    assert text == f"{FINALISATION} {CURRENT_REASON}"
    assert_entry(h.entries().get(key), CURRENT_REASON, started)


# --- C9: 7-day expiry ---------------------------------------------------------------------------


async def test_c9_record_seven_days_old_counts_as_absent(h: Harness) -> None:
    key = "UMN-901"
    await h.fail(f"{DESIGN} {key}: [DRI] {PREVIOUS_REASON}", task_key=key)
    h.set_age(key, dt.timedelta(days=7, minutes=1))
    h.reset_calls()
    started = dt.datetime.now(dt.UTC)

    text = await h.fail(f"{DESIGN} {key}: [DRI] {CURRENT_REASON}", task_key=key)

    assert h.calls() == release_calls(key)
    assert text.endswith("\n" + RETURNED_LINE.format(link=link(key)))
    assert_entry(h.entries().get(key), CURRENT_REASON, started)


async def test_c9_record_under_seven_days_still_counts(h: Harness) -> None:
    key = "UMN-902"
    await h.fail(f"{DESIGN} {key}: [DRI] {PREVIOUS_REASON}", task_key=key)
    h.set_age(key, dt.timedelta(days=6, hours=23))
    h.reset_calls()

    text = await h.fail(f"{DESIGN} {key}: [DRI] {CURRENT_REASON}", task_key=key)

    assert [c[:4] for c in h.calls()] == [
        ("transitions", key),
        ("transition", key, "--id", BLOCK_ID),
    ]
    assert BLOCKED_LINE.format(link=link(key)) in text.splitlines()


async def test_c9_write_drops_expired_records_of_all_tasks(h: Harness) -> None:
    for key in ("UMN-903", "UMN-904", "UMN-905"):
        await h.fail(f"{DESIGN} {key}: [DRI] {PREVIOUS_REASON}", task_key=key)
    h.set_age("UMN-903", dt.timedelta(days=8))
    h.set_age("UMN-904", dt.timedelta(days=1))

    await h.fail(f"{DESIGN} UMN-906: [DRI] {CURRENT_REASON}", task_key="UMN-906")

    entries = h.entries()
    assert "UMN-903" not in entries, "an expired record of another task survived the write"
    assert {"UMN-904", "UMN-905", "UMN-906"} <= set(entries)
    limit = dt.datetime.now(dt.UTC) - dt.timedelta(days=7)
    assert all(time_field(entry)[1] > limit for entry in entries.values())


# --- C10: non-DRI failures and bad state files ---------------------------------------------


async def test_c10_non_dri_failure_leaves_the_state_file_byte_identical(h: Harness) -> None:
    await h.fail(f"{DESIGN} UMN-1001: [DRI] {PREVIOUS_REASON}", task_key="UMN-1001")
    before = h.state_path.read_bytes() if h.state_path.exists() else None
    h.reset_calls()

    first = await h.fail(f"{DESIGN} UMN-1001: Confluence returned HTTP 503", task_key="UMN-1001")
    second = await h.fail(f"{FINALISATION} agent exhausted its work-time limit.", "UMN-1002")

    after = h.state_path.read_bytes() if h.state_path.exists() else None
    assert after == before
    assert h.calls() == release_calls("UMN-1001") + release_calls("UMN-1002")
    assert first.endswith(RETURNED_LINE.format(link=link("UMN-1001")))
    assert second.endswith(RETURNED_LINE.format(link=link("UMN-1002")))


async def test_c10_absent_state_file_stays_absent_on_non_dri_failure(h: Harness) -> None:
    await h.fail(f"{ANALYTICS} UMN-1003: BigQuery timed out", task_key="UMN-1003")
    assert not h.state_path.exists()
    assert sorted(p.name for p in h.data_dir.iterdir()) == []


@pytest.mark.parametrize("content", ["", "{not json"])
async def test_c10_bad_state_file_never_raises(h: Harness, content: str) -> None:
    h.state_path.write_text(content, encoding="utf-8")
    key = "UMN-1004"
    text = await h.fail(f"{DESIGN} {key}: [DRI] {PREVIOUS_REASON}", task_key=key)
    assert text.endswith("\n" + RETURNED_LINE.format(link=link(key)))
    assert h.calls() == release_calls(key)


async def test_c10_unwritable_directory_never_raises(h: Harness) -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    key = "UMN-1005"
    h.data_dir.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        text = await h.fail(f"{DESIGN} {key}: [DRI] {PREVIOUS_REASON}", task_key=key)
    finally:
        h.data_dir.chmod(stat.S_IRWXU)
    assert text.endswith("\n" + RETURNED_LINE.format(link=link(key)))
    assert h.calls() == release_calls(key)


# --- C11: shared prompt rule ----------------------------------------------------------------

OWNED_MODULES = (
    "sloperator.automation_failure",
    "sloperator.jira_task_release",
    "sloperator.dri_failure_streak",
    "sloperator.experiment_design_planner",
    "sloperator.experiment_analytics_planner",
    "sloperator.experiment_finalizer",
    "sloperator.crm_finalizer",
)


async def recovery_prompt(monkeypatch: pytest.MonkeyPatch) -> str:
    from sloperator.agents import HeadlessAgentRun
    from sloperator.experiment_finalizer import recover_missing_project_page

    page = "https://alice.mu.se/pages/viewpage.action?pageId=822915848"
    jira = SimpleNamespace(
        issue_parent_key=AsyncMock(return_value="UMN-12542"),
        epic_page_links=AsyncMock(return_value=[page]),
    )
    monkeypatch.setattr("sloperator.experiment_finalizer.JiraRestReader", lambda *_: jira)
    recovered = HeadlessAgentRun(
        "claude", "opus", "s", f"FINALIZATION_STARTED: 7940 | {page} | Iteration 2 | UMN-13460"
    )
    agent = SimpleNamespace(execute_once=AsyncMock(return_value=recovered))
    failed = HeadlessAgentRun(
        "claude",
        "opus",
        "s",
        "Experiment finalisation failed: experiment 7940's Results task UMN-13460 passed every "
        "other gate, but its epic UMN-12542 has no Confluence project-page link.",
    )
    settings = Settings(
        slack_user_id="U",
        bot_token="t",
        app_token="t",
        jira_username="jira-user",
        jira_api_token="jira-token",
    )
    await recover_missing_project_page(settings, agent, failed)
    prompt = agent.execute_once.await_args.args[0]
    assert isinstance(prompt, str)
    return prompt


async def all_failure_prompts(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    from sloperator import crm_finalizer as crm
    from sloperator import experiment_analytics_planner as analytics
    from sloperator import experiment_design_planner as design
    from sloperator import experiment_finalizer as finalizer
    from sloperator.experiment_design_selector import DesignCandidate

    candidate = DesignCandidate(
        task_key="UMN-12312",
        epic_key="UMN-12310",
        pitch_key="UMN-12311",
        task_created_at="2026-08-01T10:00:30+00:00",
        pitch_reviewed_at="2026-08-01T10:00:00+00:00",
        project_page_id="123",
    )
    prompts = {}
    for name, module in (("design", design), ("analytics", analytics)):
        prompts[f"{name}.preparation_prompt"] = module.preparation_prompt(candidate)
        prompts[f"{name}.start_prompt"] = module.start_prompt(candidate)
        prompts[f"{name}.review_prompt"] = module.review_prompt("UMN-12312", "UMN-12310", "123")
    for constant in ("FINALIZATION_PROMPT", "START_PROMPT", "REVIEW_PROMPT"):
        prompts[f"finalizer.{constant}"] = getattr(finalizer, constant)
    prompts["finalizer.recovery_prompt"] = await recovery_prompt(monkeypatch)
    for constant in (
        "CRM_FIRST_READ_START_PROMPT",
        "CRM_FIRST_READ_PROMPT",
        "CRM_FIRST_READ_REVIEW_PROMPT",
        "CRM_POST_ANALYSIS_START_PROMPT",
        "CRM_POST_ANALYSIS_PROMPT",
        "CRM_POST_ANALYSIS_REVIEW_PROMPT",
    ):
        prompts[f"crm.{constant}"] = getattr(crm, constant)
    return prompts


def shared_rules(prompts: dict[str, str]) -> list[str]:
    """Module-level string constants of the owned modules that mention [DRI] and sit in every
    listed prompt."""
    found = []
    for name in OWNED_MODULES:
        for value in vars(importlib.import_module(name)).values():
            if (
                isinstance(value, str)
                and "[DRI]" in value
                and all(value in prompt for prompt in prompts.values())
            ):
                found.append(value)
    return found


async def test_c11_every_failure_prompt_carries_one_shared_dri_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sloperator.automated_session_policy import AUTOMATED_RESPONSE_STYLE

    prompts = await all_failure_prompts(monkeypatch)
    assert len(prompts) == 16
    missing = [name for name, prompt in prompts.items() if "[DRI]" not in prompt]
    assert missing == [], f"prompts without the [DRI] rule: {missing}"
    assert shared_rules(prompts), "no single rule constant is contained in every prompt"
    without_style = [n for n, p in prompts.items() if AUTOMATED_RESPONSE_STYLE not in p]
    assert without_style == [], f"prompts that lost AUTOMATED_RESPONSE_STYLE: {without_style}"


# --- edge cases ------------------------------------------------------------------------------


async def test_e1_non_dri_failure_between_does_not_reset_the_count(h: Harness) -> None:
    key = "UMN-1101"
    await h.fail(f"{DESIGN} {key}: [DRI] {PREVIOUS_REASON}", task_key=key)
    await h.fail(f"{DESIGN} {key}: Confluence returned HTTP 503", task_key=key)
    h.reset_calls()
    text = await h.fail(f"{DESIGN} {key}: [DRI] {CURRENT_REASON}", task_key=key)
    assert [c[:4] for c in h.calls()] == [
        ("transitions", key),
        ("transition", key, "--id", BLOCK_ID),
    ]
    assert BLOCKED_LINE.format(link=link(key)) in text.splitlines()


async def test_e2_failures_of_different_tasks_do_not_add_up(h: Harness) -> None:
    await h.fail(f"{DESIGN} UMN-1201: [DRI] {PREVIOUS_REASON}", task_key="UMN-1201")
    h.reset_calls()
    text = await h.fail(f"{DESIGN} UMN-1202: [DRI] {CURRENT_REASON}", task_key="UMN-1202")
    assert h.calls() == release_calls("UMN-1202")
    assert text.endswith("\n" + RETURNED_LINE.format(link=link("UMN-1202")))
    assert {"UMN-1201", "UMN-1202"} <= set(h.entries())


async def test_e3_after_a_block_the_next_dri_failure_counts_as_first(h: Harness) -> None:
    key = "UMN-11776"
    await block_scenario(h)
    h.reset_calls()
    started = dt.datetime.now(dt.UTC)
    text = await h.fail(f"{ANALYTICS} {key}: [DRI] the third reason", task_key=key)
    assert h.calls() == release_calls(key)
    assert text.endswith("\n" + RETURNED_LINE.format(link=link(key)))
    assert_entry(h.entries().get(key), "the third reason", started)


async def test_e4_no_task_key_means_no_record_and_no_jira(h: Harness) -> None:
    text = await h.fail(f"{FINALISATION} [DRI] the project page link is missing")
    assert text == f"{FINALISATION} the project page link is missing"
    assert not h.state_path.exists()
    assert h.records() == []
    h.changelog.assert_not_awaited()


async def test_e5_no_jira_credentials_still_records_but_never_calls_jira(h: Harness) -> None:
    h.settings = dataclasses.replace(h.settings, jira_username=None, jira_api_token=None)
    key = "UMN-1501"
    started = dt.datetime.now(dt.UTC)
    first = await h.fail(f"{DESIGN} {key}: [DRI] {PREVIOUS_REASON}", task_key=key)
    assert_entry(h.entries().get(key), PREVIOUS_REASON, started)
    second = await h.fail(f"{DESIGN} {key}: [DRI] {CURRENT_REASON}", task_key=key)
    assert h.records() == []
    h.changelog.assert_not_awaited()
    assert first == f"{DESIGN} {link(key)}: {PREVIOUS_REASON}"
    assert second == f"{DESIGN} {link(key)}: {CURRENT_REASON}"


async def test_e6_invalid_json_is_treated_as_empty_with_a_warning(
    h: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    h.state_path.write_text("{not json", encoding="utf-8")
    key = "UMN-1601"
    started = dt.datetime.now(dt.UTC)
    await h.fail(f"{DESIGN} {key}: [DRI] {PREVIOUS_REASON}", task_key=key)
    assert sloperator_warnings(caplog), "an invalid state file must log a warning"
    assert h.calls() == release_calls(key)
    assert_entry(h.entries().get(key), PREVIOUS_REASON, started)


async def test_e7_empty_file_is_treated_as_empty(h: Harness) -> None:
    h.state_path.write_text("", encoding="utf-8")
    key = "UMN-1701"
    started = dt.datetime.now(dt.UTC)
    await h.fail(f"{DESIGN} {key}: [DRI] {PREVIOUS_REASON}", task_key=key)
    assert h.calls() == release_calls(key)
    assert_entry(h.entries().get(key), PREVIOUS_REASON, started)


async def test_e8_write_failure_is_logged(h: Harness, caplog: pytest.LogCaptureFixture) -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    caplog.set_level(logging.WARNING)
    key = "UMN-1801"
    h.data_dir.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        text = await h.fail(f"{DESIGN} {key}: [DRI] {PREVIOUS_REASON}", task_key=key)
    finally:
        h.data_dir.chmod(stat.S_IRWXU)
    assert sloperator_warnings(caplog), "a failed state-file write must be logged"
    assert "[DRI]" not in text


@pytest.mark.parametrize(
    ("message", "task_key", "expected"),
    [
        (
            f"  \n{FINALIZATION}[Dri]the Jira structure is wrong\n",
            "UMN-1901",
            f"{FINALIZATION}the Jira structure is wrong",
        ),
        (
            f"{DESIGN} UMN-1902:   [DRI]   the epic has no pitch",
            None,
            f"{DESIGN} {link('UMN-1902')}:   the epic has no pitch",
        ),
    ],
)
async def test_e9_whitespace_and_case_variants_are_dri(
    h: Harness, message: str, task_key: str | None, expected: str
) -> None:
    h.changelog.return_value = []
    text = await h.fail(message, task_key=task_key)
    assert text == expected
    key = task_key or "UMN-1902"
    assert key in h.entries()


async def test_e10_atomic_write_leaves_no_stray_files(h: Harness) -> None:
    await h.fail(f"{DESIGN} UMN-2001: [DRI] {PREVIOUS_REASON}", task_key="UMN-2001")
    await h.fail(f"{DESIGN} UMN-2002: [DRI] {PREVIOUS_REASON}", task_key="UMN-2002")
    names = sorted(p.name for p in h.data_dir.iterdir() if not p.name.endswith(".lock"))
    assert names == [STATE_FILE]


def test_e11_overdue_sweep_prompts_do_not_ask_for_the_tag() -> None:
    from sloperator import crm_finalizer as crm
    from sloperator import experiment_finalizer as finalizer

    assert "[DRI]" not in crm.CRM_OVERDUE_SWEEP_PROMPT
    assert "[DRI]" not in finalizer.overdue_sweep_prompt(dt.date(2026, 12, 1))


async def test_e12_empty_message_posts_empty_text_without_side_effects(h: Harness) -> None:
    assert await h.fail("   ") == ""
    assert h.records() == []
    assert not h.state_path.exists()


# --- L4: static checks that need a count or an optional file ------------------------------

BASELINE_RUFF_VIOLATIONS = {
    "src/sloperator/experiment_analytics_planner.py": 6,
    "src/sloperator/experiment_finalizer.py": 14,
}
NEW_FILES = ("src/sloperator/dri_failure_streak.py", "tests/test_dri_failure_streak.py")


def ruff(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(ROOT / ".venv" / "bin" / "ruff"), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_l4_known_e501_files_get_no_new_violations() -> None:
    for path, limit in BASELINE_RUFF_VIOLATIONS.items():
        result = ruff("check", "--output-format", "json", path)
        violations = json.loads(result.stdout or "[]")
        assert len(violations) <= limit, f"{path}: {len(violations)} ruff violations > {limit}"


def test_l4_new_files_pass_ruff_check_and_format() -> None:
    present = [p for p in NEW_FILES if (ROOT / p).is_file()]
    if not present:
        pytest.skip("no optional new file was created")
    checked = ruff("check", *present)
    assert checked.returncode == 0, checked.stdout + checked.stderr
    formatted = ruff("format", "--check", *present)
    assert formatted.returncode == 0, formatted.stdout + formatted.stderr
