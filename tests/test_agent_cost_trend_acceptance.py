"""Acceptance tests for the weekly agent cost trend report (UMN-14204).

Written by the independent test author from the approved specification, before the
implementation. Test names carry the acceptance criterion (``cNN``) and the case id of the
code-pipeline run (``modules/main/cases.md``).

The tests use public behaviour only: the scheduled-jobs registry, ``main.serve`` with a stubbed
Slack client and a patched scheduler clock (as in ``tests/test_main_startup.py``), rows in the
SQLite table ``agent_usage_invocations``, two git checkouts and the README. They never import the
new module directly.

Script modes (run without pytest):

``--scenario <json>``
    Run ``serve`` scenarios in a child process and print their outcomes as JSON. The git cases
    use it with ``PYTHONPATH`` pointing at a temporary git copy of the package, so that the
    "sloperator checkout" (the repository containing the running package) is a repository the
    test controls.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
COPY_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc")

import asyncio  # noqa: E402
import datetime as dt  # noqa: E402
import logging  # noqa: E402
import re  # noqa: E402
import sqlite3  # noqa: E402
import uuid  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from typing import Any, Self  # noqa: E402
from unittest.mock import AsyncMock, Mock  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

import pytest  # noqa: E402
from slack_sdk.errors import SlackApiError  # noqa: E402

import sloperator  # noqa: E402
from sloperator import (  # noqa: E402
    automation_error_audit,
    crm_finalizer,
    daily_activity_digest,
    experiment_analytics_planner,
    experiment_design_planner,
    experiment_finalizer,
    main,
    mysql_docs_sync,
    scheduler_catchup,
    skill_docs_sync,
)
from sloperator.automation_controls import AutomationControls  # noqa: E402
from sloperator.config import Settings  # noqa: E402
from sloperator.crm_finalizer import CrmRunOutcome  # noqa: E402
from sloperator.scheduled_jobs import EMBEDDED_SCHEDULED_JOBS_BY_JOB_NAME as REGISTRY  # noqa: E402
from sloperator.store import EventStore  # noqa: E402

PACKAGE_FILE = os.path.realpath(sloperator.__file__)
NIC = ZoneInfo("Asia/Nicosia")
UTC = dt.UTC
JOB_NAME = "agent-cost-trend"
DISPLAY_NAME = "agent-cost-trend (sloperator.service)"
TASK_NAME = "weekly-agent-cost-trend"
NEXT_LINE = "Next agent cost trend report scheduled for"
OPERATOR = "UOPERATOR42"
CHANNEL = "DCOSTTREND1"
OTHER_NEXT_LINES = (
    "Next experiment finalizer run scheduled for",
    "Next CRM finalizer run scheduled for",
    "Next experiment design run scheduled for",
    "Next experiment analytics run scheduled for",
    "Next automation error audit scheduled for",
    "Next daily activity digest scheduled for",
    "Next skill docs sync scheduled for",
    "Next MySQL docs sync scheduled for",
)
DATETIME = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}")
WHOLE_DOLLARS = re.compile(r"\$\d+(?![\d.,])")
MONEY = re.compile(r"\$\d+\.\d{2}(?!\d)")
DASH = "\u2014"  # em dash: a missing figure
EN_DASH = "\u2013"  # between the dates of a week

# Standard report: slot Monday 2027-02-01 10:00 Nicosia (UTC+2). Report week 2027-01-25..31,
# previous week 2027-01-18..24. No commit of the real checkout falls into these weeks.
SLOT = dt.datetime(2027, 2, 1, 10, tzinfo=NIC)
PREVIOUS_SLOT = dt.datetime(2027, 1, 25, 10, tzinfo=NIC)


def week(first: str, last: str) -> str:
    """A week as the report names it: ``YYYY-MM-DD<en dash>YYYY-MM-DD``."""
    return f"{first}{EN_DASH}{last}"


# --------------------------------------------------------------------------------------------
# Service harness (shared by in-process tests and the --scenario child process)
# --------------------------------------------------------------------------------------------


class Patcher:
    """setattr with undo; works without pytest so the child process can use it too."""

    def __init__(self) -> None:
        self._undo: list[tuple[object, str, object]] = []

    def set(self, target: object, name: str, value: object, *, required: bool = True) -> None:
        if not hasattr(target, name):
            if required:
                raise RuntimeError(f"harness: {target!r} has no attribute {name}")
            return
        self._undo.append((target, name, getattr(target, name)))
        setattr(target, name, value)

    def undo(self) -> None:
        while self._undo:
            target, name, value = self._undo.pop()
            setattr(target, name, value)


class Events(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.records: list[dict[str, Any]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(
            {
                "logger": record.name,
                "level": record.levelno,
                "message": record.getMessage(),
                "exc": record.exc_info is not None,
            }
        )

    def count(self, text: str) -> int:
        return sum(text in r["message"] for r in self.records)

    def has(self, text: str) -> bool:
        return self.count(text) > 0


class SlackResponse(dict[str, Any]):
    @property
    def data(self) -> dict[str, Any]:
        return self


def jsonable(value: object) -> object:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    return repr(value)


def insert_rows(db: Path, rows: list[dict[str, Any]]) -> None:
    with sqlite3.connect(db) as connection:
        for row in rows:
            connection.execute(
                """
                INSERT INTO agent_usage_invocations(
                    invocation_id, agent_name, workflow, role, source, provider, model,
                    external_session_id, status, cost_usd, provider_turns, started_at
                ) VALUES (?, ?, 'acceptance', 'worker', 'test', ?, 'model', ?, ?, ?, ?, ?)
                """,
                (
                    uuid.uuid4().hex,
                    row["agent"],
                    row.get("provider", "claude"),
                    row.get("session"),
                    row.get("status", "completed"),
                    None if row.get("cost") is None else float(row["cost"]),
                    row.get("turns"),
                    row["at"],
                ),
            )


REPORT_MODULE = "sloperator.agent_cost_trend"  # the module the spec's ## Files creates
USAGE_TABLE = "agent_usage_invocations"


def _called_from_report_module() -> bool:
    frame = sys._getframe(2)
    while frame is not None:
        if frame.f_globals.get("__name__") == REPORT_MODULE:
            return True
        frame = frame.f_back  # type: ignore[assignment]
    return False


class ProbeCursor(sqlite3.Cursor):
    def execute(self, sql: str, parameters: Any = (), /) -> Self:
        probe = getattr(self.connection, "probe_write", None)
        if probe is not None:
            probe(sql)
        return super().execute(sql, parameters)


class ProbeConnection(sqlite3.Connection):
    """A connection opened by the report: before its first read of the usage table, try a write.

    The write goes to ``metadata`` inside a savepoint that is rolled back, so it leaves nothing
    behind on a writable connection; on a read-only connection it fails with "readonly".
    """

    results: list[str]

    def probe_write(self, sql: str) -> None:
        if USAGE_TABLE not in sql or getattr(self, "_probed", False):
            return
        self._probed = True
        result = "writable"
        try:
            super().execute("SAVEPOINT acceptance_probe")
            super().execute("INSERT INTO metadata(key, value) VALUES ('acceptance-probe', 'x')")
        except sqlite3.Error as error:
            result = f"refused: {error}"
        finally:
            for statement in ("ROLLBACK TO acceptance_probe", "RELEASE acceptance_probe"):
                with contextlib.suppress(sqlite3.Error):
                    super().execute(statement)
        self.results.append(result)

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        self.probe_write(sql)
        return super().execute(sql, parameters)

    def cursor(self, factory: Any = ProbeCursor) -> Any:
        return super().cursor(factory)


def _probe_connections(patcher: Patcher, db: Path, results: list[str]) -> None:
    """Give connections that the report module opens to ``db`` a write probe."""
    original = sqlite3.connect

    def connect(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        if (
            db.name in str(database)
            and "factory" not in kwargs
            and not args[4:5]
            and _called_from_report_module()
        ):
            connection: ProbeConnection = original(
                database, *args, factory=ProbeConnection, **kwargs
            )
            connection.results = results
            return connection
        plain: sqlite3.Connection = original(database, *args, **kwargs)
        return plain

    patcher.set(sqlite3, "connect", connect)
    module = sys.modules.get(REPORT_MODULE)
    for name, value in list(vars(module).items()) if module is not None else []:
        if value is original:  # ``from sqlite3 import connect`` style
            patcher.set(module, name, connect)


def usage_rows(db: Path) -> list[tuple[Any, ...]]:
    with sqlite3.connect(db) as connection:
        return connection.execute(f"SELECT * FROM {USAGE_TABLE} ORDER BY invocation_id").fetchall()


def prepare(spec: dict[str, Any]) -> Path:
    """Create the database with the scenario's rows, slot record and admin toggle."""
    db = Path(spec["db"])
    db.parent.mkdir(parents=True, exist_ok=True)
    store = EventStore(db)
    store.initialize()
    insert_rows(db, spec.get("rows", []))
    if spec.get("record"):
        store.record_scheduler_slot(JOB_NAME, spec["record"])
    controls_path = db.parent / "automation-controls.json"
    AutomationControls(controls_path).set_enabled("crons", DISPLAY_NAME, not spec.get("disabled"))
    return db


async def execute(spec: dict[str, Any]) -> dict[str, Any]:
    """Start ``main.serve`` once with the given clock, data and Slack behaviour; stop it."""
    db = prepare(spec)

    clock = SimpleNamespace(now=dt.datetime.fromisoformat(spec["now"]).astimezone(UTC))
    advance_to = dt.datetime.fromisoformat(spec["advance_to"]) if spec.get("advance_to") else None
    advanced = {"done": False}

    async def sleep_until(target: dt.datetime, _now: dt.datetime) -> None:
        if advance_to is not None and not advanced["done"] and target == advance_to:
            advanced["done"] = True
            clock.now = target.astimezone(UTC) + dt.timedelta(seconds=1)
            return
        await asyncio.Event().wait()

    settings = Settings(
        spec.get("user", OPERATOR),
        "xoxb-test",
        "xapp-test",
        database_path=db,
        agent_workspace=Path(spec["workspace"]),
    )
    client = AsyncMock()
    channel = spec.get("channel", CHANNEL)
    client.conversations_open.return_value = SlackResponse(ok=True, channel={"id": channel})
    client.chat_postMessage.return_value = SlackResponse(ok=True, channel=channel, ts="1.000100")
    failure = SlackApiError(  # type: ignore[no-untyped-call]
        "channel_not_found", {"ok": False, "error": "channel_not_found"}
    )
    if spec.get("fail") == "open":
        client.conversations_open.side_effect = failure
    if spec.get("fail") == "post":
        client.chat_postMessage.side_effect = failure
    app = SimpleNamespace(client=client)

    patcher = Patcher()
    probes: list[str] = []
    events = Events()
    logger = logging.getLogger("sloperator")
    old_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(events)
    try:
        _patch_service(patcher, app, clock, sleep_until, db, bool(spec.get("drop_usage_table")))
        if spec.get("probe_readonly"):
            _probe_connections(patcher, db, probes)
        serve_task = asyncio.create_task(main.serve(settings))
        loop = asyncio.get_running_loop()
        started = loop.time()
        others_seen: float | None = None
        job_task: asyncio.Task[Any] | None = None
        want = int(spec.get("want_next", 1))
        while True:
            for task in asyncio.all_tasks():
                if task.get_name() == TASK_NAME:
                    job_task = task
            if events.count(NEXT_LINE) >= want or serve_task.done():
                break
            now = loop.time()
            if now - started > float(spec.get("limit", 20.0)):
                break
            if others_seen is None and all(events.has(line) for line in OTHER_NEXT_LINES):
                others_seen = now
            if others_seen is not None and job_task is None and now - others_seen > 1.5:
                break  # every other loop has started; the report loop does not exist
            await asyncio.sleep(0.01)
        await asyncio.sleep(float(spec.get("settle", 0.4)))
        task_alive = job_task is not None and not job_task.done()
        serve_error = None
        serve_task.cancel()
        try:
            await serve_task
        except asyncio.CancelledError:
            pass
        except Exception as error:  # reported to the test
            serve_error = repr(error)
        await asyncio.sleep(0)
    finally:
        patcher.undo()
        logger.removeHandler(events)
        logger.setLevel(old_level)
    return {
        "sloperator_file": PACKAGE_FILE,
        "opens": [
            {"args": jsonable(c.args), "kwargs": jsonable(c.kwargs)}
            for c in client.conversations_open.call_args_list
        ],
        "posts": [
            {"args": jsonable(c.args), "kwargs": jsonable(c.kwargs)}
            for c in client.chat_postMessage.call_args_list
        ],
        "logs": events.records,
        "task_seen": job_task is not None,
        "task_alive": task_alive,
        "task_cancelled": job_task is not None and job_task.cancelled(),
        "serve_error": serve_error,
        "slot_record": EventStore(db).scheduler_slot(JOB_NAME),
        "readonly_probes": probes,
    }


def _patch_service(
    patcher: Patcher,
    app: SimpleNamespace,
    clock: SimpleNamespace,
    sleep_until: Any,
    db: Path,
    drop_usage_table: bool,
) -> None:
    patcher.set(scheduler_catchup, "utcnow", lambda: clock.now)
    patcher.set(scheduler_catchup, "sleep_until", sleep_until)
    patcher.set(scheduler_catchup, "GATE_RECHECK_SECONDS", 0.01)
    for module in (
        automation_error_audit,
        daily_activity_digest,
        experiment_analytics_planner,
        experiment_design_planner,
        experiment_finalizer,
        mysql_docs_sync,
        skill_docs_sync,
    ):
        patcher.set(module, "run_once", AsyncMock(return_value="done"))
    patcher.set(experiment_finalizer, "sweep_overdue_results", AsyncMock())
    patcher.set(experiment_finalizer, "aix_paused", lambda _settings: False, required=False)
    patcher.set(
        crm_finalizer,
        "run_crm_once",
        AsyncMock(return_value=CrmRunOutcome("noop", "noop", "sweep")),
    )
    if drop_usage_table:
        original = scheduler_catchup.RecoveryGate.snapshot

        async def snapshot_then_break_the_table(*args: Any, **kwargs: Any) -> object:
            gate = await original(*args, **kwargs)
            # Runs after store.initialize: the report's read of the usage table now fails.
            with sqlite3.connect(db) as connection:
                connection.execute("DROP TABLE agent_usage_invocations")
            return gate

        patcher.set(scheduler_catchup.RecoveryGate, "snapshot", snapshot_then_break_the_table)

    class Orchestrator:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            self.resume_interrupted_headless = AsyncMock(return_value=[])
            self.close = AsyncMock()

        def set_notification_client(self, _client: object) -> None:
            pass

        async def resume_interrupted(self, _client: object) -> None:
            return None

    class SocketHandler:
        def __init__(self, *_args: object) -> None:
            self.connect_async = AsyncMock()
            self.close_async = AsyncMock()

    class Runner:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            self.setup = AsyncMock()
            self.cleanup = AsyncMock()

    class Site:
        def __init__(self, *_args: object) -> None:
            self.start = AsyncMock()

    async def forever(*_args: object, **_kwargs: object) -> None:
        await asyncio.Event().wait()

    async def nothing(*_args: object, **_kwargs: object) -> None:
        return None

    def noop(*_args: object, **_kwargs: object) -> None:
        return None

    for name, value in {
        "validate_agent_runtime": noop,
        "configure_operations": noop,
        "VpnManager": lambda _settings: SimpleNamespace(configured=False),
        "SlackCommunicationLayer": noop,
        "AgentOrchestrator": Orchestrator,
        "SubscriptionFlowResponder": noop,
        "PaymentLayerResponder": noop,
        "ExperimentConfigResponder": noop,
        "AirflowOwnerResponder": noop,
        "create_app": lambda *_a, **_k: app,
        "AsyncSocketModeHandler": SocketHandler,
        "create_health_app": lambda: SimpleNamespace(router=Mock()),
        "create_admin_routes": noop,
        "ClaudeUsageAlert": noop,
        "rerun_interrupted_overdue_sweep": AsyncMock(),
        "recover_interrupted_crm_runs": AsyncMock(),
        "resume_daily_activity_digest": AsyncMock(return_value=0),
        "synchronize_archive": nothing,
        "periodically_synchronize_archive": forever,
        "run_scratch_sweep": forever,
        "configure_disk_tmp": lambda path: path,
    }.items():
        patcher.set(main, name, value, required=False)
    web = getattr(main, "web")  # noqa: B009 - not re-exported for the type checker
    patcher.set(web, "AppRunner", Runner)
    patcher.set(web, "TCPSite", Site)


# --------------------------------------------------------------------------------------------
# Helpers for tests
# --------------------------------------------------------------------------------------------


def git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
    )
    return completed.stdout.strip()


def init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "-c", "init.defaultBranch=main", "init", "-q")
    git(repo, "config", "user.name", "Acceptance Test")
    git(repo, "config", "user.email", "acceptance@example.invalid")
    git(repo, "config", "commit.gpgsign", "false")


def commit(
    repo: Path,
    files: dict[str, str],
    subject: str,
    committed: str,
    authored: str | None = None,
) -> str:
    for relative, content in files.items():
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(content)
    git(repo, "add", "-A")
    git(
        repo,
        "commit",
        "-q",
        "-m",
        subject,
        env={"GIT_COMMITTER_DATE": committed, "GIT_AUTHOR_DATE": authored or committed},
    )
    return git(repo, "rev-parse", "HEAD")


def repo_state(repo: Path) -> dict[str, str]:
    return {
        "head": git(repo, "rev-parse", "HEAD"),
        "symbolic": git(repo, "symbolic-ref", "-q", "HEAD"),
        "refs": git(repo, "for-each-ref", "--format=%(refname) %(objectname)"),
        "status": git(repo, "status", "--porcelain", "--untracked-files=all"),
    }


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """A valid agent workspace checkout with one old commit and no report-week commits."""
    repo = tmp_path / "workspace"
    init_repo(repo)
    commit(repo, {"README.md": "workspace\n"}, "acc workspace initial", "2026-01-05T12:00:00+00:00")
    return repo


def spec(
    tmp_path: Path, workspace: Path, rows: list[dict[str, Any]], **extra: Any
) -> dict[str, Any]:
    """A catch-up run of the standard slot (Monday 2027-02-01 10:05 Nicosia)."""
    base = {
        "db": str(tmp_path / "data" / "db.sqlite3"),
        "now": (SLOT + dt.timedelta(minutes=5)).isoformat(),
        "record": PREVIOUS_SLOT.isoformat(),
        "rows": rows,
        "workspace": str(workspace),
    }
    base.update(extra)
    return base


def row(
    agent: str, at: str, cost: float | None, session: str | None = None, **extra: Any
) -> dict[str, Any]:
    return {"agent": agent, "at": at, "cost": cost, "session": session, **extra}


def text_of(outcome: dict[str, Any]) -> str:
    posts = outcome["posts"]
    assert len(posts) == 1, f"expected exactly one report DM, got {len(posts)}"
    kwargs = posts[0]["kwargs"]
    text = kwargs.get("markdown_text")
    assert isinstance(text, str) and text.strip(), "the report is posted as markdown_text"
    return text


def lines_with(text: str, name: str) -> list[str]:
    return [line for line in text.splitlines() if name in line]


def agent_row(text: str, name: str) -> str:
    """The agent table row: the one line naming the agent that carries no start time."""
    rows = [line for line in lines_with(text, name) if not DATETIME.search(line)]
    assert len(rows) == 1, f"expected one agent table row for {name}, got {rows!r}"
    return rows[0]


def top_lines(text: str) -> list[str]:
    """Top-10 lines: lines with a Nicosia start time (YYYY-MM-DD HH:MM) and a session cost."""
    return [line for line in text.splitlines() if DATETIME.search(line) and MONEY.search(line)]


def has_number(line: str, number: str) -> bool:
    return re.search(rf"(?<![\w.$:\-\u2013/,]){re.escape(number)}(?![\w.:%,])", line) is not None


def has_money(text: str, amount: str) -> bool:
    """``amount`` like ``$3.05`` or ``$12`` as a whole token."""
    return re.search(re.escape(amount) + r"(?![\d.,])", text) is not None


def next_times(outcome: dict[str, Any]) -> list[dt.datetime]:
    times = []
    for record in outcome["logs"]:
        if NEXT_LINE in record["message"]:
            logged = record["message"].split(NEXT_LINE, 1)[1].strip()
            times.append(dt.datetime.fromisoformat(logged))
    return times


# Existing loops that warn on every start in this harness (no Jira credentials configured).
NOISY_LOGGERS = {"sloperator.jira_task_automation"}


def warnings_of(outcome: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        r
        for r in outcome["logs"]
        if r["level"] == logging.WARNING and r["logger"] not in NOISY_LOGGERS
    ]


def errors(outcome: dict[str, Any]) -> list[dict[str, Any]]:
    return [r for r in outcome["logs"] if r["level"] >= logging.ERROR]


def logged_by_job(outcome: dict[str, Any], text: str) -> bool:
    job = REGISTRY[JOB_NAME]
    return any(r["logger"] == job.logger_name and text in r["message"] for r in outcome["logs"])


def build_sloperator_checkout(dest: Path) -> Path:
    """A git repository holding a copy of the package under test, as the sloperator checkout."""
    package = Path(sloperator.__file__).resolve().parent
    shutil.copytree(package, dest / "src" / "sloperator", ignore=COPY_IGNORE)
    (dest / ".gitignore").write_text("__pycache__/\n*.pyc\ndata/\n", encoding="utf-8")
    (dest / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
    init_repo(dest)
    commit(dest, {}, "acc sloperator initial", "2027-01-10T12:00:00+00:00")
    return dest


def run_child(checkout: Path, runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    env = {
        **os.environ,
        "PYTHONPATH": str(checkout / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    completed = subprocess.run(
        [sys.executable, str(HERE), "--scenario", json.dumps(runs)],
        cwd=checkout.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=150,
        check=False,
    )
    marker = "SCENARIO-RESULT "
    found = [line for line in completed.stdout.splitlines() if line.startswith(marker)]
    if not found:
        raise RuntimeError(
            "scenario child failed: " + completed.stderr[-3000:] + completed.stdout[-1000:]
        )
    outcomes: list[dict[str, Any]] = json.loads(found[-1][len(marker) :])
    for outcome in outcomes:
        if not outcome["sloperator_file"].startswith(str(checkout.resolve())):
            raise RuntimeError(f"child imported the wrong package: {outcome['sloperator_file']}")
    return outcomes


# --------------------------------------------------------------------------------------------
# Criterion 1: registry, loop task, log line, shutdown, README
# --------------------------------------------------------------------------------------------


def test_c01_c1_registry_entry() -> None:
    assert JOB_NAME in REGISTRY, "agent-cost-trend is registered for the admin"
    job = REGISTRY[JOB_NAME]
    assert job.job_name == JOB_NAME
    assert job.display_name == DISPLAY_NAME
    assert job.schedule(Settings(OPERATOR, "xoxb-test", "xapp-test")) == (
        "weekly Mon 10:00 Asia/Nicosia"
    )
    for field in ("prompt_source", "condition", "prompt"):
        assert str(getattr(job, field)).strip(), f"{field} is filled"
    assert NEXT_LINE in job.scheduled_prefix


async def test_c01_c2_serve_starts_and_cancels_the_loop(tmp_path: Path, workspace: Path) -> None:
    outcome = await execute(
        spec(tmp_path, workspace, [], now="2027-02-03T09:00:00+00:00", record=SLOT.isoformat())
    )
    assert outcome["task_seen"], "a task named weekly-agent-cost-trend runs after serve starts"
    assert next_times(outcome), "the loop logs 'Next agent cost trend report scheduled for'"
    assert outcome["task_cancelled"], "the loop task is cancelled on shutdown"
    assert outcome["serve_error"] is None
    assert not errors(outcome)
    assert not outcome["posts"] and not outcome["opens"]


async def test_c01_c3_log_lines_match_the_admin_history_registry(
    tmp_path: Path, workspace: Path
) -> None:
    rows = [row("acc-hist", "2027-01-26 10:00:00", 1.0, "hist-1")]
    ok = await execute(spec(tmp_path / "ok", workspace, rows))
    assert len(ok["posts"]) == 1, "the catch-up slot sends the report"
    assert JOB_NAME in REGISTRY
    job = REGISTRY[JOB_NAME]
    assert logged_by_job(ok, job.scheduled_prefix.strip())
    assert logged_by_job(ok, job.started_message)
    assert logged_by_job(ok, job.completed_message)
    broken = await execute(spec(tmp_path / "broken", workspace, rows, drop_usage_table=True))
    assert logged_by_job(broken, job.failed_message)


def test_c01_c4_readme_names_the_report_and_nine_jobs() -> None:
    readme = Path(sloperator.__file__).resolve().parents[2] / "README.md"
    text = readme.read_text(encoding="utf-8")
    match = re.search(r"^## Scheduled jobs across restarts\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    assert match, "README keeps the section"
    section = match.group(1)
    paragraphs = [p for p in re.split(r"\n\s*\n", section) if p.strip()]
    loops = paragraphs[0]
    slots = next(p for p in paragraphs if p.startswith("Slots and catch-up"))
    pattern = re.compile(r"agent[ -]cost[ -]trend", re.I)
    assert pattern.search(loops), "the embedded loops list names the agent cost trend report"
    assert pattern.search(slots), "the slotted jobs name the agent cost trend report"
    assert re.search(r"\bnine jobs\b", slots, re.I), "the slotted job count reads nine"
    assert not re.search(r"\beight jobs\b", section, re.I)


# --------------------------------------------------------------------------------------------
# Criterion 2: next slot, summer, winter, DST changes, exactly at a slot
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("now", "record", "expected_utc"),
    [
        # C5: Friday in winter (UTC+2) -> Monday 2026-11-30 10:00 Nicosia = 08:00 UTC.
        ("2026-11-27T12:00:00+00:00", None, "2026-11-30T08:00:00+00:00"),
        # C6: Wednesday in summer (UTC+3) -> Monday 2026-07-06 10:00 Nicosia = 07:00 UTC.
        ("2026-07-01T12:00:00+00:00", None, "2026-07-06T07:00:00+00:00"),
        # E1: across the October DST end (2026-10-25) -> UTC+2 on Monday.
        ("2026-10-23T12:00:00+00:00", None, "2026-10-26T08:00:00+00:00"),
        # E2: across the March DST start (2027-03-28) -> UTC+3 on Monday.
        ("2027-03-26T12:00:00+00:00", None, "2027-03-29T07:00:00+00:00"),
        # C7: exactly at a recorded Monday 10:00 slot -> the following Monday.
        ("2026-11-30T08:00:00+00:00", "2026-11-30T10:00:00+02:00", "2026-12-07T08:00:00+00:00"),
        # E3: one second before the slot on Monday -> the same Monday 10:00.
        ("2026-11-30T07:59:59+00:00", "2026-11-23T10:00:00+02:00", "2026-11-30T08:00:00+00:00"),
    ],
)
async def test_c02_next_slot_is_monday_10_nicosia(
    tmp_path: Path, workspace: Path, now: str, record: str | None, expected_utc: str
) -> None:
    outcome = await execute(spec(tmp_path, workspace, [], now=now, record=record))
    times = next_times(outcome)
    assert times, "the loop logs its next slot"
    logged = times[0]
    assert logged.tzinfo is not None
    assert logged == dt.datetime.fromisoformat(expected_utc)
    local = logged.astimezone(NIC)
    assert (local.weekday(), local.hour, local.minute) == (0, 10, 0)
    assert not outcome["posts"]


# --------------------------------------------------------------------------------------------
# Criterion 3: cumulative cost per session, NULL / empty session ids, sessions without cost
# --------------------------------------------------------------------------------------------


def criterion3_rows() -> list[dict[str, Any]]:
    rows = [
        # C8: one session, cumulative 1.00 -> 2.50 -> (running NULL) -> 4.00; the last row starts
        # after the report week ended but before the report runs (E4).
        row("acc-one", "2027-01-31 20:00:00", 1.00, "sess-x"),
        row("acc-one", "2027-01-31 21:30:00", 2.50, "sess-x"),
        row("acc-one", "2027-01-31 21:45:00", None, "sess-x", status="running"),
        row("acc-one", "2027-02-01 07:00:00", 4.00, "sess-x"),
        # C9 / E5: NULL and empty session ids are sessions on their own.
        row("acc-two", "2027-01-26 06:00:00", 0.30, None),
        row("acc-two", "2027-01-26 06:10:00", 0.90, None),
        row("acc-two", "2027-01-26 06:20:00", 0.50, ""),
        row("acc-two", "2027-01-26 06:30:00", 0.70, ""),
        # E6: the session's agent is the agent of its earliest row.
        row("acc-three", "2027-01-27 10:00:00", 1.10, "sess-y"),
        row("acc-other", "2027-01-27 11:00:00", 2.20, "sess-y"),
    ]
    # C10: seven report-week sessions without cost (nine rows), two in the previous week.
    rows += [
        row("acc-codex", f"2027-01-28 0{i}:00:00", None, "cx-1", provider="codex") for i in range(3)
    ]
    rows += [
        row("acc-codex", f"2027-01-29 1{i}:00:00", None, f"cx-{i + 2}", provider="codex")
        for i in range(6)
    ]
    rows += [
        row("acc-codex", f"2027-01-20 1{i}:00:00", None, f"cx-p{i}", provider="codex")
        for i in range(2)
    ]
    return rows


async def test_c03_sessions_use_the_maximum_cost_and_skip_uncosted(
    tmp_path: Path, workspace: Path
) -> None:
    text = text_of(await execute(spec(tmp_path, workspace, criterion3_rows())))
    one = agent_row(text, "acc-one")
    assert has_money(one, "$4.00"), "one session costing its maximum, $4.00"
    assert has_money(one, "$4")
    for wrong in ("$7.50", "$2.50", "$8", "$3.75"):
        assert not has_money(text, wrong), f"{wrong} would sum or cut the cumulative session"
    two = agent_row(text, "acc-two")
    assert has_money(two, "$0.60"), "four single-row sessions: 2.40 / 4"
    assert has_money(two, "$2")
    assert len([line for line in top_lines(text) if "acc-two" in line]) == 4
    three = agent_row(text, "acc-three")
    assert has_money(three, "$2.20"), "the session belongs to its earliest row's agent"
    assert "acc-other" not in text
    assert "acc-codex" not in text, "sessions without cost are not agents' sessions"
    assert len(top_lines(text)) == 6, "six costed report-week sessions"
    assert any(has_number(line, "7") for line in text.splitlines()), (
        "the report week has 7 sessions without cost data"
    )
    assert not any(has_number(line, "9") for line in text.splitlines()), (
        "9 would count rows, or both weeks, instead of report-week sessions"
    )


# --------------------------------------------------------------------------------------------
# Criterion 4: week assignment by the earliest row, in Nicosia time
# --------------------------------------------------------------------------------------------


async def test_c04_winter_week_boundary(tmp_path: Path, workspace: Path) -> None:
    rows = [
        row("acc-dawn", "2026-11-29 22:30:00", 1.00, "dawn"),  # Mon 2026-11-30 00:30 Nicosia
        row("acc-dusk", "2026-11-29 21:59:59", 2.00, "dusk"),  # Sun 2026-11-29 23:59:59
        row("acc-early", "2026-11-15 10:00:00", 3.00, "early"),  # two weeks back
        row("acc-late", "2026-12-07 05:00:00", 4.00, "late"),  # after the report week
        # E7: a session counts in the week of its earliest row (outside both weeks here).
        row("acc-cross", "2026-11-22 21:30:00", 0.50, "cross"),
        row("acc-cross", "2026-11-24 10:00:00", 5.00, "cross"),
    ]
    text = text_of(
        await execute(
            spec(
                tmp_path,
                workspace,
                rows,
                now="2026-12-07T08:05:00+00:00",
                record="2026-11-30T10:00:00+02:00",
            )
        )
    )
    assert week("2026-11-30", "2026-12-06") in text and week("2026-11-23", "2026-11-29") in text
    dawn = [line for line in top_lines(text) if "acc-dawn" in line]
    assert len(dawn) == 1 and "2026-11-30 00:30" in dawn[0], "dawn is a report-week session"
    agent_row(text, "acc-dusk")
    assert not [line for line in top_lines(text) if "acc-dusk" in line], "dusk is previous week"
    for absent in ("acc-early", "acc-late", "acc-cross"):
        assert absent not in text, f"{absent} is outside both weeks"


async def test_c04_summer_week_boundary(tmp_path: Path, workspace: Path) -> None:
    rows = [
        row("acc-dawn", "2026-07-05 21:00:00", 1.00, "dawn"),  # Mon 2026-07-06 00:00 Nicosia
        row("acc-dusk", "2026-07-05 20:59:59", 2.00, "dusk"),  # Sun 2026-07-05 23:59:59
    ]
    text = text_of(
        await execute(
            spec(
                tmp_path,
                workspace,
                rows,
                now="2026-07-13T07:05:00+00:00",
                record="2026-07-06T10:00:00+03:00",
            )
        )
    )
    assert week("2026-07-06", "2026-07-12") in text and week("2026-06-29", "2026-07-05") in text
    dawn = [line for line in top_lines(text) if "acc-dawn" in line]
    assert len(dawn) == 1 and "2026-07-06 00:00" in dawn[0]
    agent_row(text, "acc-dusk")
    assert not [line for line in top_lines(text) if "acc-dusk" in line]


# --------------------------------------------------------------------------------------------
# Criterion 5: per-agent figures, change %, missing weeks, sort order
# --------------------------------------------------------------------------------------------


def criterion5_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    def sessions(agent: str, day: str, costs: list[float], week: str) -> None:
        for index, cost in enumerate(costs):
            rows.append(row(agent, f"{day} 1{index}:00:00", cost, f"{agent}-{week}-{index}"))

    sessions("acc-alpha", "2027-01-19", [2.00, 3.00, 2.50, 2.50], "p")
    sessions("acc-alpha", "2027-01-26", [3.00, 3.05, 3.05], "r")
    rows.append(row("acc-alpha", "2027-01-27 08:00:00", 1.00, "alpha-multi"))
    rows.append(row("acc-alpha", "2027-01-27 09:00:00", 3.10, "alpha-multi"))
    sessions("acc-beta", "2027-01-26", [0.50], "r")  # report week only
    sessions("acc-gamma", "2027-01-19", [0.75], "p")  # previous week only
    sessions("acc-flat", "2027-01-19", [1.00], "p")
    sessions("acc-flat", "2027-01-27", [1.00], "r")
    sessions("acc-zero", "2027-01-19", [0.00], "p")  # previous cost per session 0
    sessions("acc-zero", "2027-01-28", [1.00], "r")
    sessions("acc-down", "2027-01-20", [2.00, 2.00], "p")
    sessions("acc-down", "2027-01-28", [1.938, 1.938], "r")  # -3.10%, total 3.876
    sessions("acc-four", "2027-01-29", [4.20], "r")  # total 4.20, shown $4 like acc-down
    return rows


async def test_c05_agent_rows_figures_and_change(tmp_path: Path, workspace: Path) -> None:
    text = text_of(await execute(spec(tmp_path, workspace, criterion5_rows())))
    alpha = agent_row(text, "acc-alpha")
    for token in ("$2.50", "$10", "$3.05", "$12"):
        assert has_money(alpha, token), f"acc-alpha row shows {token}"
    assert "+22.00%" in alpha
    assert has_number(alpha, "4")
    for only_one_week in ("acc-beta", "acc-gamma"):
        line = agent_row(text, only_one_week)
        assert line.count(DASH) >= 4, "three figures of the missing week and the change show a dash"
        assert "%" not in line
    assert has_money(agent_row(text, "acc-beta"), "$0.50")
    assert has_money(agent_row(text, "acc-gamma"), "$0.75")
    assert "+0.00%" in agent_row(text, "acc-flat"), "an unchanged cost shows +0.00%"
    zero = agent_row(text, "acc-zero")
    assert "%" not in zero and DASH in zero, "change is a dash when the previous cost is 0"
    assert has_money(zero, "$0.00") and has_money(zero, "$1.00")
    assert "-3.10%" in agent_row(text, "acc-down")


async def test_c05_e08_rows_sorted_by_unrounded_report_total_then_name(
    tmp_path: Path, workspace: Path
) -> None:
    text = text_of(await execute(spec(tmp_path, workspace, criterion5_rows())))
    order = ["acc-alpha", "acc-four", "acc-down", "acc-flat", "acc-zero", "acc-beta"]
    positions = [text.splitlines().index(agent_row(text, name)) for name in order]
    assert positions == sorted(positions), f"agent rows follow {order}"


# --------------------------------------------------------------------------------------------
# Criterion 6: highlight marker
# --------------------------------------------------------------------------------------------


def prefix(line: str, name: str) -> str:
    return re.sub(r"\s+", "", line[: line.index(name)])


async def test_c06_highlight_only_above_twenty_percent_with_three_sessions(
    tmp_path: Path, workspace: Path
) -> None:
    rows: list[dict[str, Any]] = []

    def sessions(agent: str, day: str, costs: list[float]) -> None:
        for index, cost in enumerate(costs):
            rows.append(row(agent, f"{day} 1{index}:00:00", cost, f"{agent}-{day}-{index}"))

    sessions("acc-even", "2027-01-19", [2.50] * 3)  # +20.00% exactly
    sessions("acc-even", "2027-01-26", [3.00] * 3)
    sessions("acc-pair", "2027-01-19", [1.00] * 2)  # +50%, 2 previous sessions
    sessions("acc-pair", "2027-01-26", [1.50] * 3)
    sessions("acc-few", "2027-01-20", [1.00] * 3)  # +50%, 2 report sessions
    sessions("acc-few", "2027-01-27", [1.50] * 2)
    sessions("acc-fall", "2027-01-20", [2.00] * 3)  # decrease
    sessions("acc-fall", "2027-01-27", [1.00] * 3)
    sessions("acc-solo", "2027-01-28", [3.00] * 5)  # report week only
    sessions("acc-jump", "2027-01-21", [1.00] * 3)  # +20.01%, 3 and 3 sessions
    sessions("acc-jump", "2027-01-28", [1.2001] * 3)
    text = text_of(await execute(spec(tmp_path, workspace, rows)))
    assert "+20.00%" in agent_row(text, "acc-even")
    assert "+20.01%" in agent_row(text, "acc-jump")
    unmarked = ["acc-even", "acc-pair", "acc-few", "acc-fall", "acc-solo"]
    prefixes = {name: prefix(agent_row(text, name), name) for name in unmarked}
    assert len(set(prefixes.values())) == 1, f"unmarked rows share one prefix: {prefixes}"
    plain = next(iter(prefixes.values()))
    jump = prefix(agent_row(text, "acc-jump"), "acc-jump")
    assert jump != plain, "acc-jump carries a marker before its name"
    assert len(jump) > len(plain)


# --------------------------------------------------------------------------------------------
# Criterion 7: totals are sums of per-session maxima, whole dollars, half up
# --------------------------------------------------------------------------------------------


async def test_c07_totals_sum_session_maxima(tmp_path: Path, workspace: Path) -> None:
    rows = [
        row("acc-tot", "2027-01-26 10:00:00", 0.20, "t1"),
        row("acc-tot", "2027-01-26 10:30:00", 0.40, "t1"),
        row("acc-tot", "2027-01-27 10:00:00", 0.40, "t2"),
        row("acc-tot", "2027-01-28 10:00:00", 0.60, "t3"),
        row("acc-tot", "2027-01-28 10:20:00", 0.65, "t3"),
        row("acc-tot", "2027-01-28 10:40:00", 0.70, "t3"),
        row("acc-prev", "2027-01-20 10:00:00", 7.00, "p1"),
    ]
    text = text_of(await execute(spec(tmp_path, workspace, rows)))
    found = set(WHOLE_DOLLARS.findall(text))
    # 0.40 + 0.40 + 0.70 = 1.50 -> $2 (half up). Row sums (2.95 -> $3) or truncation ($1) fail.
    assert found == {"$2", "$7"}, f"whole-dollar totals are $2 and $7, got {sorted(found)}"
    assert any("$2" in line and "acc-tot" not in line for line in text.splitlines()), (
        "a totals line outside the agent row shows $2"
    )


async def test_c07_e09_half_up_rounding_of_money(tmp_path: Path, workspace: Path) -> None:
    rows = [
        row("acc-round", "2027-01-26 10:00:00", 0.125, "r1"),  # $0.13 half up (not $0.12)
        row("acc-round", "2027-01-19 10:00:00", 0.375, "r0"),  # $0.38 half up (not $0.37)
        row("acc-half", "2027-01-27 10:00:00", 2.50, "h1"),  # total $3 half up (not $2)
        row("acc-half", "2027-01-20 10:00:00", 2.00, "h0"),
    ]
    text = text_of(await execute(spec(tmp_path, workspace, rows)))
    assert has_money(text, "$0.13") and not has_money(text, "$0.12")
    assert has_money(text, "$0.38") and not has_money(text, "$0.37")
    half = agent_row(text, "acc-half")
    assert has_money(half, "$3"), "2.50 shows as $3 (half up)"
    assert "+25.00%" in half
    assert "-66.67%" in agent_row(text, "acc-round")


async def test_c07_e10_no_costed_sessions_still_sends(tmp_path: Path, workspace: Path) -> None:
    rows = [row("acc-codex", "2027-01-26 10:00:00", None, "cx", provider="codex")]
    text = text_of(await execute(spec(tmp_path, workspace, rows)))
    assert week("2027-01-25", "2027-01-31") in text and week("2027-01-18", "2027-01-24") in text
    assert "$0" in WHOLE_DOLLARS.findall(text), "zero totals"
    assert not top_lines(text), "no top-10 session"
    assert "acc-codex" not in text


async def test_c13_report_reads_the_database_read_only(tmp_path: Path, workspace: Path) -> None:
    """Ruling R3: the report reads the database read-only and leaves the usage rows unchanged."""
    rows = [
        row("acc-ro", "2027-01-26 10:00:00", 1.00, "ro-1"),
        row("acc-ro", "2027-01-26 11:00:00", 2.00, "ro-1"),
        row("acc-ro", "2027-01-19 10:00:00", 1.50, "ro-0"),
    ]
    case = spec(tmp_path, workspace, rows, probe_readonly=True)
    prepare(case)
    before = usage_rows(Path(case["db"]))
    case["rows"] = []
    outcome = await execute(case)
    text = text_of(outcome)
    assert "acc-ro" in text
    probes = outcome["readonly_probes"]
    assert probes, "the report opens its own connection to the database and reads the usage table"
    for result in probes:
        assert result.startswith("refused") and "readonly" in result, (
            f"a write through the report's connection must fail as read-only, got {result!r}"
        )
    assert usage_rows(Path(case["db"])) == before, "the usage rows are unchanged"


# --------------------------------------------------------------------------------------------
# Criterion 8: top 10
# --------------------------------------------------------------------------------------------


async def test_c08_top_ten_sessions(tmp_path: Path, workspace: Path) -> None:
    rows = [
        # Tie at 7.00: the later-starting session is inserted first; the earlier must lead.
        row("acc-south", "2027-01-28 06:00:00", 7.00, "s7b", turns=1),
        row("acc-north", "2027-01-27 06:00:00", 7.00, "s7a", turns=1),
        row("acc-north", "2027-01-25 08:00:00", 12.00, "s12", turns=1),
        row("acc-south", "2027-01-25 09:00:00", 11.00, "s11", turns=1),
        row("acc-north", "2027-01-25 10:00:00", 10.00, "s10", turns=1),
        # Cumulative 3 -> 6 -> 9 with 13 / 1 / 2 turns: cost $9.00 and 16 turns.
        row("acc-south", "2027-01-26 04:00:00", 3.00, "s9", turns=13),
        row("acc-south", "2027-01-26 05:00:00", 6.00, "s9", turns=1),
        row("acc-south", "2027-01-26 06:00:00", 9.00, "s9", turns=2),
        row("acc-north", "2027-01-26 11:00:00", 8.00, "s8"),  # no turns recorded
        row("acc-south", "2027-01-29 06:00:00", 6.00, "s6", turns=1),
        row("acc-north", "2027-01-29 07:00:00", 5.00, "s5", turns=1),
        row("acc-south", "2027-01-30 06:00:00", 4.00, "s4", turns=1),
        row("acc-north", "2027-01-30 07:00:00", 3.00, "s3", turns=1),
        row("acc-south", "2027-01-31 06:00:00", 2.00, "s2", turns=1),
        row("acc-west", "2027-01-20 10:00:00", 50.00, "prev", turns=1),  # previous week
    ]
    text = text_of(await execute(spec(tmp_path, workspace, rows)))
    lines = top_lines(text)
    expected = [  # (Nicosia start, cost)
        ("2027-01-25 10:00", "$12.00"),
        ("2027-01-25 11:00", "$11.00"),
        ("2027-01-25 12:00", "$10.00"),
        ("2027-01-26 06:00", "$9.00"),
        ("2027-01-26 13:00", "$8.00"),
        ("2027-01-27 08:00", "$7.00"),
        ("2027-01-28 08:00", "$7.00"),
        ("2027-01-29 08:00", "$6.00"),
        ("2027-01-29 09:00", "$5.00"),
        ("2027-01-30 08:00", "$4.00"),
    ]
    assert len(lines) == 10, f"exactly ten top sessions, got {len(lines)}"
    for line, (start, cost) in zip(lines, expected, strict=True):
        assert start in line and has_money(line, cost), f"{start} {cost} expected in {line!r}"
    assert "acc-north" in lines[0] and "acc-south" in lines[1]
    assert has_number(lines[3], "16"), "turns sum the rows: 13 + 1 + 2"
    assert DASH in lines[4], "turns show a dash when no row has turns"
    assert not any("acc-west" in line for line in lines), "previous-week sessions never appear"
    assert not any(has_money(line, "$3.00") or has_money(line, "$2.00") for line in lines)


# --------------------------------------------------------------------------------------------
# Criteria 9 and 10: deploy annotations from two git checkouts (child process)
# --------------------------------------------------------------------------------------------


def annotation_repos(tmp_path: Path) -> tuple[Path, Path, dict[str, dict[str, str]]]:
    """Sloperator copy and workspace with listed and unlisted commits; returns expectations."""
    sloperator_repo = build_sloperator_checkout(tmp_path / "sloperator")
    ws = tmp_path / "ws"
    init_repo(ws)
    commit(ws, {"README.md": "ws\n"}, "acc ws initial", "2027-01-05T12:00:00+00:00")
    listed: dict[str, dict[str, str]] = {}

    def add(
        repo: Path,
        key: str,
        files: dict[str, str],
        committed: str,
        authored: str | None = None,
        show: bool = True,
        date: str = "",
    ) -> None:
        subject = f"acc subject {key}"
        sha = commit(repo, files, subject, committed, authored)
        if show:
            listed[key] = {
                "repo": str(repo),
                "subject": subject,
                "short": git(repo, "rev-parse", "--short", sha),
                "date": date,
            }
        else:
            listed[key] = {"repo": str(repo), "subject": subject, "hidden": "1"}

    s, w = sloperator_repo, ws
    # Sloperator checkout (oldest first).
    add(s, "s-out-before", {"CLAUDE.md": "a\n"}, "2027-01-24T23:30:00+02:00", show=False)
    add(s, "s-root-claude", {"CLAUDE.md": "b\n"}, "2027-01-25T09:00:00+02:00", date="2027-01-25")
    add(s, "s-agents", {"AGENTS.md": "c\n"}, "2027-01-25T12:00:00+02:00", date="2027-01-25")
    # Committed 23:30 UTC on the 26th = 01:30 Nicosia on the 27th.
    add(
        s,
        "s-prompt-module",
        {"src/sloperator/agents.py": "# acc\n"},
        "2027-01-26T23:30:00+00:00",
        date="2027-01-27",
    )
    add(
        s,
        "s-other-module",
        {"src/sloperator/vpn.py": "# acc\n"},
        "2027-01-27T12:00:00+02:00",
        show=False,
    )
    add(s, "s-readme", {"README.md": "acc\n"}, "2027-01-27T13:00:00+02:00", show=False)
    add(
        s,
        "s-lookalike",
        {"MYCLAUDE.md": "x\n", "CLAUDE.md.bak": "x\n", "docs/.claude/notes.md": "x\n"},
        "2027-01-27T14:00:00+02:00",
        show=False,
    )
    # Authored inside the week but committed outside it, and the reverse.
    add(
        s,
        "s-authored-in",
        {"CLAUDE.md": "d\n"},
        "2027-02-01T00:30:00+02:00",
        authored="2027-01-28T12:00:00+02:00",
        show=False,
    )
    # Workspace checkout.
    add(w, "w-old", {"CLAUDE.md": "a\n"}, "2027-01-20T12:00:00+02:00", show=False)
    add(
        w,
        "w-claude-dir",
        {".claude/profiles/analyst.md": "a\n"},
        "2027-01-26T10:00:00+02:00",
        authored="2027-01-10T10:00:00+02:00",
        date="2027-01-26",
    )
    add(w, "w-nested", {"sub/dir/CLAUDE.md": "a\n"}, "2027-01-27T10:00:00+02:00", date="2027-01-27")
    add(
        w,
        "w-prompt-module",
        {"src/sloperator/agents.py": "a\n"},
        "2027-01-28T10:00:00+02:00",
        show=False,
    )
    add(w, "w-other", {"notes.txt": "a\n"}, "2027-01-29T10:00:00+02:00", show=False)
    add(
        w,
        "w-deep-agents",
        {"deep/x/AGENTS.md": "a\n"},
        "2027-01-30T10:00:00+02:00",
        date="2027-01-30",
    )
    # A commit on another branch is not on HEAD's history.
    git(w, "checkout", "-q", "-b", "side")
    add(w, "w-side-branch", {"CLAUDE.md": "side\n"}, "2027-01-29T12:00:00+02:00", show=False)
    git(w, "checkout", "-q", "main")
    return s, w, listed


def test_c09_deploy_annotations(tmp_path: Path) -> None:
    s, w, commits = annotation_repos(tmp_path)
    before = {repo: repo_state(repo) for repo in (s, w)}
    outcome = run_child(s, [spec(tmp_path, w, [], db=str(tmp_path / "data" / "db.sqlite3"))])[0]
    after = {repo: repo_state(repo) for repo in (s, w)}
    text = text_of(outcome)
    lines = text.splitlines()
    for key, item in commits.items():
        if item.get("hidden"):
            assert item["subject"] not in text, f"{key} must not be listed"
            continue
        matching = [line for line in lines if item["subject"] in line]
        assert len(matching) == 1, f"{key} is listed once"
        assert item["short"] in matching[0], f"{key} shows git's short hash"
        assert item["date"] in matching[0], f"{key} shows its Nicosia committer date"
    s_order = ["s-prompt-module", "s-agents", "s-root-claude"]
    w_order = ["w-deep-agents", "w-nested", "w-claude-dir"]
    for order in (s_order, w_order):
        positions = [
            next(i for i, line in enumerate(lines) if commits[key]["subject"] in line)
            for key in order
        ]
        assert positions == sorted(positions), f"newest first: {order}"
    assert before == after, "neither checkout's HEAD, refs or working tree changes"
    assert not warnings_of(outcome) and not errors(outcome)


def test_c09_e11_at_most_twenty_commits_per_checkout(tmp_path: Path) -> None:
    s = build_sloperator_checkout(tmp_path / "sloperator")
    w = tmp_path / "ws"
    init_repo(w)
    subjects = []
    for index in range(23):
        subject = f"acc many {index:02d}"
        committed = (
            dt.datetime(2027, 1, 25, 8, tzinfo=NIC) + dt.timedelta(hours=6 * index)
        ).isoformat()
        commit(w, {"CLAUDE.md": f"{index}\n"}, subject, committed)
        subjects.append(subject)
    text = text_of(run_child(s, [spec(tmp_path, w, [])])[0])
    shown = sorted((subject for subject in subjects if subject in text), key=text.index)
    assert shown == list(reversed(subjects[3:])), "the 20 newest commits, newest first"
    assert "\u2026 and 3 more" in text


def test_c10_unreadable_workspace_still_sends(tmp_path: Path) -> None:
    s = build_sloperator_checkout(tmp_path / "sloperator")
    commit(s, {"CLAUDE.md": "x\n"}, "acc sloperator listed", "2027-01-26T12:00:00+02:00")
    short = git(s, "rev-parse", "--short", "HEAD")
    plain = tmp_path / "plain-dir"
    plain.mkdir()
    (plain / "CLAUDE.md").write_text("not a repository\n", encoding="utf-8")
    empty = tmp_path / "ws-empty"
    init_repo(empty)
    commit(empty, {"README.md": "x\n"}, "acc empty initial", "2026-01-05T12:00:00+00:00")
    runs = [
        spec(tmp_path, tmp_path / "missing-workspace", [], db=str(tmp_path / "d1" / "db.sqlite3")),
        spec(tmp_path, plain, [], db=str(tmp_path / "d2" / "db.sqlite3")),
        spec(tmp_path, empty, [], db=str(tmp_path / "d3" / "db.sqlite3")),
    ]
    missing, not_git, readable = run_child(s, runs)
    readable_lines = text_of(readable).splitlines()
    for outcome in (missing, not_git):
        lines = text_of(outcome).splitlines()
        listed = [i for i, line in enumerate(lines) if "acc sloperator listed" in line]
        assert len(listed) == 1 and short in lines[listed[0]], "the sloperator commit is listed"
        # Ruling R4: the only difference from a readable workspace without matching commits is
        # the workspace section's one "could not be read" line, in place of its "no commits"
        # line; everything else, the sloperator section included, is identical.
        assert len(lines) == len(readable_lines), "the could-not-be-read note is a single line"
        changed = [i for i, (a, b) in enumerate(zip(lines, readable_lines, strict=True)) if a != b]
        assert len(changed) == 1, f"exactly one line differs from the readable case: {changed}"
        assert changed[0] > listed[0], "the differing line is in the workspace section"
        assert lines[changed[0]].strip(), "the workspace section says its commits could not be read"
        assert warnings_of(outcome), "the unreadable checkout is logged as a warning"
        assert not errors(outcome)


# --------------------------------------------------------------------------------------------
# Criterion 11: delivery and the admin toggle
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("user", [OPERATOR, "UOTHER7"])
async def test_c11_one_dm_to_the_configured_operator(
    tmp_path: Path, workspace: Path, user: str
) -> None:
    rows = [row("acc-deliver", "2027-01-26 10:00:00", 1.00, "d1")]
    outcome = await execute(spec(tmp_path, workspace, rows, user=user, channel="DFROMOPEN9"))
    assert outcome["opens"] == [{"args": [], "kwargs": {"users": user}}]
    assert len(outcome["posts"]) == 1
    assert outcome["posts"][0]["kwargs"]["channel"] == "DFROMOPEN9"
    assert "acc-deliver" in text_of(outcome)


async def test_c11_e12_disabled_in_admin_sends_nothing(tmp_path: Path, workspace: Path) -> None:
    rows = [row("acc-deliver", "2027-01-26 10:00:00", 1.00, "d1")]
    disabled = await execute(spec(tmp_path, workspace, rows, disabled=True))
    assert disabled["task_seen"]
    assert not disabled["opens"] and not disabled["posts"]
    assert disabled["slot_record"] is not None
    assert dt.datetime.fromisoformat(disabled["slot_record"]) == SLOT, "the slot stays recorded"
    again = await execute(
        spec(tmp_path, workspace, [], now=(SLOT + dt.timedelta(hours=1)).isoformat(), record=None)
    )
    assert again["task_seen"] and not again["posts"], "re-enabling does not resend that slot"


# --------------------------------------------------------------------------------------------
# Criterion 12: restart safety, catch-up window, first start, failures
# --------------------------------------------------------------------------------------------


async def test_c12_slot_fires_at_its_time_once_across_a_restart(
    tmp_path: Path, workspace: Path
) -> None:
    rows = [row("acc-restart", "2027-01-26 10:00:00", 1.00, "r1")]
    first = await execute(
        spec(
            tmp_path,
            workspace,
            rows,
            now=(SLOT - dt.timedelta(minutes=1)).isoformat(),
            advance_to=SLOT.isoformat(),
            want_next=2,
        )
    )
    assert week("2027-01-25", "2027-01-31") in text_of(first), "the previous full week"
    second = await execute(
        spec(tmp_path, workspace, [], now=(SLOT + dt.timedelta(hours=1)).isoformat(), record=None)
    )
    assert second["task_seen"] and not second["posts"] and not second["opens"]
    assert next_times(second)[0] == SLOT + dt.timedelta(days=7)


async def test_c12_catch_up_at_13_reports_the_slot_week(tmp_path: Path, workspace: Path) -> None:
    rows = [row("acc-catch", "2027-01-26 10:00:00", 1.00, "c1")]
    outcome = await execute(
        spec(tmp_path, workspace, rows, now=dt.datetime(2027, 2, 1, 13, tzinfo=NIC).isoformat())
    )
    text = text_of(outcome)
    assert week("2027-01-25", "2027-01-31") in text and "acc-catch" in text
    assert dt.datetime.fromisoformat(outcome["slot_record"]) == SLOT


async def test_c12_start_at_17_waits_for_next_monday(tmp_path: Path, workspace: Path) -> None:
    rows = [row("acc-late", "2027-01-26 10:00:00", 1.00, "l1")]
    outcome = await execute(
        spec(tmp_path, workspace, rows, now=dt.datetime(2027, 2, 1, 17, tzinfo=NIC).isoformat())
    )
    assert outcome["task_seen"] and not outcome["posts"] and not outcome["opens"]
    assert next_times(outcome)[0] == SLOT + dt.timedelta(days=7)


async def test_c12_first_start_records_without_sending(tmp_path: Path, workspace: Path) -> None:
    rows = [row("acc-first", "2027-01-26 10:00:00", 1.00, "f1")]
    outcome = await execute(
        spec(
            tmp_path,
            workspace,
            rows,
            now=dt.datetime(2027, 2, 1, 13, tzinfo=NIC).isoformat(),
            record=None,
        )
    )
    assert outcome["task_seen"] and not outcome["posts"]
    assert outcome["slot_record"] is not None
    assert dt.datetime.fromisoformat(outcome["slot_record"]) == SLOT


async def test_c12_e13_database_failure_is_logged_and_not_resent(
    tmp_path: Path, workspace: Path
) -> None:
    rows = [row("acc-db", "2027-01-26 10:00:00", 1.00, "b1")]
    broken = await execute(spec(tmp_path, workspace, rows, drop_usage_table=True))
    assert broken["task_seen"]
    assert not broken["posts"], "no DM when the database cannot be read"
    assert [r for r in errors(broken) if r["exc"]], "the failure and its exception are logged"
    assert len(next_times(broken)) == 1 and broken["task_alive"], "the loop waits for Monday"
    again = await execute(
        spec(tmp_path, workspace, [], now=(SLOT + dt.timedelta(hours=1)).isoformat(), record=None)
    )
    assert again["task_seen"] and not again["posts"], "the failed slot is not resent"


@pytest.mark.parametrize("failing", ["post", "open"])
async def test_c12_e14_slack_failure_is_logged_and_not_resent(
    tmp_path: Path, workspace: Path, failing: str
) -> None:
    rows = [row("acc-slack", "2027-01-26 10:00:00", 1.00, "k1")]
    failed = await execute(spec(tmp_path, workspace, rows, fail=failing))
    assert len(failed["opens"]) == 1, "one attempt to open the DM"
    assert len(failed["posts"]) == (1 if failing == "post" else 0), "no retry"
    assert errors(failed), "the Slack failure is logged"
    assert len(next_times(failed)) == 1 and failed["task_alive"], "the loop keeps running"
    again = await execute(
        spec(tmp_path, workspace, [], now=(SLOT + dt.timedelta(hours=1)).isoformat(), record=None)
    )
    assert again["task_seen"] and not again["opens"] and not again["posts"]


# --------------------------------------------------------------------------------------------
# Child process entry point for the git cases
# --------------------------------------------------------------------------------------------


def _scenario_main(argv: list[str]) -> int:
    runs = json.loads(argv[0])
    outcomes = [asyncio.run(execute(run)) for run in runs]
    print("SCENARIO-RESULT " + json.dumps(outcomes))
    return 0


if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "--scenario":
    raise SystemExit(_scenario_main(sys.argv[2:]))
