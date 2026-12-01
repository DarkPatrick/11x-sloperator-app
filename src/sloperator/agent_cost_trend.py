# ruff: noqa: RUF001
"""Weekly deterministic agent cost trend report, sent to the operator as a Slack DM.

Every Monday 10:00 Asia/Nicosia the report compares the previous full week (Monday 00:00 to
Monday 00:00, Nicosia) with the week before it. It reads ``agent_usage_invocations`` read-only
and counts sessions under the cumulative-cost rule: ``cost_usd`` grows within one
``external_session_id``, so a session costs the maximum of its rows, never their sum. Commits of
the report week that change agent instructions are read from the sloperator checkout and the
agent workspace with read-only git commands.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import sqlite3
import subprocess
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from slack_sdk.web.async_client import AsyncWebClient

from sloperator.config import Settings
from sloperator.scheduler_catchup import SlotRunner

LOGGER = logging.getLogger(__name__)
JOB_NAME = "agent-cost-trend"
TIMEZONE = "Asia/Nicosia"
WEEKDAY = 0  # Monday
HOUR = 10
SCHEDULED_MESSAGE = "Next agent cost trend report scheduled for %s"
STARTED_MESSAGE = "Starting scheduled agent cost trend report"
COMPLETED_MESSAGE = "Agent cost trend report completed"
FAILED_MESSAGE = "Weekly agent cost trend report failed"
DISABLED_MESSAGE = "Scheduled agent cost trend report disabled from admin"
PROMPT_SOURCE = "sloperator.agent_cost_trend (deterministic, no agent prompt)"
CONDITION = (
    "Weekly operator DM: per-agent cost per session vs the previous week (max cost_usd per "
    "session), top 10 sessions and commits that changed agent instructions"
)
PROMPT = """\
No agent is invoked. The job reads agent_usage_invocations read-only, counts a session's cost as
the maximum cost_usd over its rows (cost is cumulative within one external_session_id), compares
the previous full week (Monday-Monday, Asia/Nicosia) with the week before, lists the ten most
expensive sessions and the commits of the week that changed CLAUDE.md, AGENTS.md, .claude/ or the
sloperator prompt modules, and sends the result as one Slack DM to the operator.
"""

HIGHLIGHT_PERCENT = Decimal(20)
HIGHLIGHT_MIN_SESSIONS = 3
HIGHLIGHT_MARKER = "\u25b2"  # black up-pointing triangle
TOP_SESSIONS = 10
MAX_COMMITS = 20
GIT_TIMEOUT_SECONDS = 30
DASH = "\u2014"  # em dash: a missing figure
EN_DASH = "\u2013"  # between the dates of a week
ELLIPSIS = "\u2026"
CENT = Decimal("0.01")
DOLLAR = Decimal(1)
HUNDRED = Decimal(100)

# Modules under src/sloperator/ that define agent prompt or instruction text.
PROMPT_MODULES = (
    "agents.py",
    "automated_session_policy.py",
    "automation_error_audit.py",
    "claude_profiles.py",
    "crm_finalizer.py",
    "daily_activity_digest.py",
    "experiment_analytics_planner.py",
    "experiment_config_check.py",
    "experiment_design_planner.py",
    "experiment_finalizer.py",
    "jira_code_tasks.py",
    "jira_task_automation.py",
    "mysql_docs_sync.py",
    "skill_docs_sync.py",
)
INSTRUCTION_PATHSPECS = (
    ":(top,glob)**/CLAUDE.md",
    ":(top,glob)**/AGENTS.md",
    ":(top,glob).claude/**",
)
PACKAGE_DIR = Path(__file__).resolve().parent

USAGE_QUERY = """
WITH keyed AS (
    SELECT
        CASE
            WHEN external_session_id IS NULL OR external_session_id = ''
            THEN 'invocation:' || invocation_id
            ELSE 'session:' || external_session_id
        END AS session_key,
        agent_name,
        cost_usd,
        provider_turns,
        started_at,
        rowid AS row_order
    FROM agent_usage_invocations
),
wanted AS (
    SELECT DISTINCT session_key FROM keyed WHERE started_at >= ? AND started_at < ?
)
SELECT keyed.session_key, agent_name, cost_usd, provider_turns, started_at
FROM keyed JOIN wanted ON wanted.session_key = keyed.session_key
ORDER BY started_at, row_order
"""


class GitReadError(RuntimeError):
    """A checkout's commits could not be read."""


@dataclass(frozen=True)
class Week:
    start: dt.datetime  # Monday 00:00 Nicosia, inclusive
    end: dt.datetime  # next Monday 00:00 Nicosia, exclusive

    def contains(self, moment: dt.datetime) -> bool:
        return self.start <= moment < self.end

    def label(self) -> str:
        last_day = self.end.date() - dt.timedelta(days=1)
        return f"{self.start.date().isoformat()}{EN_DASH}{last_day.isoformat()}"


@dataclass
class Session:
    agent: str
    start: dt.datetime
    cost: Decimal | None = None
    turns: int | None = None


@dataclass
class AgentWeek:
    sessions: int = 0
    total: Decimal = Decimal(0)

    def per_session(self) -> Decimal | None:
        return self.total / self.sessions if self.sessions else None


@dataclass
class WeekData:
    week: Week
    costed: list[Session] = field(default_factory=list)
    uncosted: int = 0

    def total(self) -> Decimal:
        return sum((session.cost or Decimal(0) for session in self.costed), Decimal(0))

    def by_agent(self) -> dict[str, AgentWeek]:
        agents: dict[str, AgentWeek] = {}
        for session in self.costed:
            figures = agents.setdefault(session.agent, AgentWeek())
            figures.sessions += 1
            figures.total += session.cost or Decimal(0)
        return agents


@dataclass(frozen=True)
class Commit:
    short_hash: str
    committed: dt.datetime
    subject: str


@dataclass(frozen=True)
class Annotations:
    title: str
    commits: tuple[Commit, ...] | None  # None: the commits could not be read


# ----------------------------------------------------------------------------------------------
# Schedule and weeks
# ----------------------------------------------------------------------------------------------


def next_run_at(now: dt.datetime) -> dt.datetime:
    """Return the next Monday 10:00 Cyprus wall-clock time strictly after ``now`` (DST-safe)."""
    zone = ZoneInfo(TIMEZONE)
    local_now = now.astimezone(zone)
    day = local_now.date() + dt.timedelta(days=(WEEKDAY - local_now.weekday()) % 7)
    candidate = dt.datetime.combine(day, dt.time(HOUR), tzinfo=zone)
    if candidate <= local_now:
        candidate = dt.datetime.combine(day + dt.timedelta(days=7), dt.time(HOUR), tzinfo=zone)
    return candidate


def weeks_for_slot(slot: dt.datetime) -> tuple[Week, Week]:
    """The report week (ending at the slot's Monday 00:00 Nicosia) and the week before it."""
    zone = ZoneInfo(TIMEZONE)
    monday = slot.astimezone(zone).date()
    monday -= dt.timedelta(days=monday.weekday())

    def midnight(day: dt.date) -> dt.datetime:
        return dt.datetime.combine(day, dt.time(), tzinfo=zone)

    report = Week(midnight(monday - dt.timedelta(days=7)), midnight(monday))
    previous = Week(midnight(monday - dt.timedelta(days=14)), report.start)
    return report, previous


# ----------------------------------------------------------------------------------------------
# Usage data
# ----------------------------------------------------------------------------------------------


def _utc_text(moment: dt.datetime) -> str:
    return moment.astimezone(dt.UTC).strftime("%Y-%m-%d %H:%M:%S")


def _parse_started_at(value: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed


def _money(value: float) -> Decimal:
    # The stored REAL's shortest representation, so 0.4 + 0.4 + 0.7 is exactly 1.5.
    return Decimal(repr(value))


def read_sessions(database_path: Path, report: Week, previous: Week) -> tuple[WeekData, WeekData]:
    """Read the sessions that start in either week, under the cumulative-cost rule."""
    uri = f"{database_path.resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=10)
    try:
        connection.execute("PRAGMA query_only=ON")
        rows = connection.execute(
            USAGE_QUERY, (_utc_text(previous.start), _utc_text(report.end))
        ).fetchall()
    finally:
        connection.close()
    sessions: dict[str, Session] = {}
    for key, agent, cost, turns, started_at in rows:
        session = sessions.get(key)
        if session is None:
            # Rows come ordered by start: the first row is the session's earliest one.
            session = sessions[key] = Session(agent=agent, start=_parse_started_at(started_at))
        if cost is not None:
            amount = _money(cost)
            session.cost = amount if session.cost is None else max(session.cost, amount)
        if turns is not None:
            session.turns = (session.turns or 0) + int(turns)
    weeks = (WeekData(report), WeekData(previous))
    for session in sessions.values():
        for data in weeks:
            if data.week.contains(session.start):
                if session.cost is None:
                    data.uncosted += 1
                else:
                    data.costed.append(session)
    return weeks


# ----------------------------------------------------------------------------------------------
# Deploy annotations
# ----------------------------------------------------------------------------------------------


def _git(repository: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_PAGER": "cat",
    }
    try:
        completed = subprocess.run(
            ["git", "-C", str(repository), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT_SECONDS,
            env=env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise GitReadError(f"git {args[0]} in {repository} failed: {error}") from error
    if completed.returncode != 0:
        detail = completed.stderr.strip()[-500:] or "no output"
        raise GitReadError(f"git {args[0]} in {repository} exited {completed.returncode}: {detail}")
    return completed.stdout


def _toplevel(path: Path) -> Path:
    if not path.is_dir():
        raise GitReadError(f"{path} does not exist or is not a directory")
    return Path(_git(path, "rev-parse", "--show-toplevel").strip()).resolve()


def instruction_commits(
    repository: Path, pathspecs: Sequence[str], week: Week
) -> tuple[Commit, ...]:
    """Commits on ``HEAD`` whose committer date is in ``week`` and that touch ``pathspecs``.

    Only ``git rev-parse`` and ``git log`` run, so neither ``HEAD``, refs nor the working tree
    change. The committer date is filtered here rather than with ``--since``, which can stop the
    walk early on out-of-order dates.
    """
    output = _git(
        repository,
        "-c",
        "log.showSignature=false",
        "log",
        "HEAD",
        "--no-color",
        "--encoding=UTF-8",
        "--format=%h%x1f%ct%x1f%s",
        "--",
        *pathspecs,
    )
    commits = []
    for line in output.splitlines():
        parts = line.split("\x1f", 2)
        if len(parts) != 3:
            continue
        short_hash, timestamp, subject = parts
        committed = dt.datetime.fromtimestamp(int(timestamp), dt.UTC)
        if week.contains(committed):
            commits.append(Commit(short_hash, committed, subject))
    commits.sort(key=lambda item: item.committed, reverse=True)
    return tuple(commits)


def read_annotations(title: str, checkout: Path, week: Week, *, own_package: bool) -> Annotations:
    """One checkout's annotation section; logs a warning when its commits cannot be read."""
    try:
        if own_package:
            repository = _toplevel(checkout)
            package = checkout.resolve().relative_to(repository).as_posix()
            pathspecs = (
                *INSTRUCTION_PATHSPECS,
                *(f":(top,literal){package}/{module}" for module in PROMPT_MODULES),
            )
        else:
            repository = _toplevel(checkout)
            if repository != checkout.resolve():
                raise GitReadError(f"{checkout} is not the root of a git repository")
            pathspecs = INSTRUCTION_PATHSPECS
        return Annotations(title, instruction_commits(repository, pathspecs, week))
    except (GitReadError, OSError, ValueError) as error:
        LOGGER.warning("Agent cost trend report could not read the %s commits: %s", title, error)
        return Annotations(title, None)


# ----------------------------------------------------------------------------------------------
# Rendering
# ----------------------------------------------------------------------------------------------


def _round(value: Decimal, step: Decimal) -> Decimal:
    return value.quantize(step, rounding=ROUND_HALF_UP)


def format_cents(value: Decimal | None) -> str:
    return DASH if value is None else f"${_round(value, CENT)}"


def format_dollars(value: Decimal | None) -> str:
    return DASH if value is None else f"${_round(value, DOLLAR)}"


def format_percent(value: Decimal | None) -> str:
    if value is None:
        return DASH
    rounded = _round(value, CENT)
    return f"-{abs(rounded)}%" if rounded < 0 else f"+{abs(rounded)}%"


def change_percent(report: AgentWeek | None, previous: AgentWeek | None) -> Decimal | None:
    current = report.per_session() if report else None
    before = previous.per_session() if previous else None
    if current is None or before is None or before == 0:
        return None
    return (current / before - 1) * HUNDRED


def highlighted(report: AgentWeek | None, previous: AgentWeek | None) -> bool:
    change = change_percent(report, previous)
    return (
        change is not None
        and change > HIGHLIGHT_PERCENT
        and report is not None
        and previous is not None
        and report.sessions >= HIGHLIGHT_MIN_SESSIONS
        and previous.sessions >= HIGHLIGHT_MIN_SESSIONS
    )


def _week_cells(figures: AgentWeek | None) -> list[str]:
    if figures is None:
        return [DASH, DASH, DASH]
    return [
        str(figures.sessions),
        format_cents(figures.per_session()),
        format_dollars(figures.total),
    ]


def _agent_table(report: WeekData, previous: WeekData) -> list[str]:
    current, before = report.by_agent(), previous.by_agent()
    names = sorted(
        set(current) | set(before),
        key=lambda name: (-(current[name].total if name in current else Decimal(0)), name),
    )
    lines = [
        "| Агент | Сессии | $ за сессию | Всего | Сессии (пред.) | $ за сессию (пред.) "
        "| Всего (пред.) | Изменение $ за сессию |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for name in names:
        mine, theirs = current.get(name), before.get(name)
        label = f"{HIGHLIGHT_MARKER} {name}" if highlighted(mine, theirs) else name
        cells = [
            label,
            *_week_cells(mine),
            *_week_cells(theirs),
            format_percent(change_percent(mine, theirs)),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    lines.append(
        f"{HIGHLIGHT_MARKER} — стоимость сессии выросла больше чем на 20% "
        f"при {HIGHLIGHT_MIN_SESSIONS}+ сессиях в обеих неделях."
    )
    return lines


def _totals_line(title: str, data: WeekData) -> str:
    return (
        f"- {title} ({data.week.label()}): сессий с известной стоимостью {len(data.costed)}, "
        f"всего {format_dollars(data.total())}; сессий без данных о стоимости {data.uncosted}"
    )


def _top_sessions(report: WeekData) -> list[str]:
    ranked = sorted(
        report.costed,
        key=lambda session: (-(session.cost or Decimal(0)), session.start),
    )[:TOP_SESSIONS]
    if not ranked:
        return ["Сессий с известной стоимостью за отчётную неделю не было."]
    zone = ZoneInfo(TIMEZONE)
    return [
        f"- {session.agent} · {session.start.astimezone(zone):%Y-%m-%d %H:%M} · "
        f"{format_cents(session.cost)} · ходов: "
        f"{DASH if session.turns is None else session.turns}"
        for session in ranked
    ]


def _annotation_lines(annotations: Annotations) -> list[str]:
    lines = [f"*Изменения инструкций агентов: {annotations.title}*"]
    if annotations.commits is None:
        lines.append("Не удалось прочитать коммиты этого репозитория.")
        return lines
    if not annotations.commits:
        lines.append("Коммитов, меняющих инструкции агентов, за отчётную неделю не было.")
        return lines
    zone = ZoneInfo(TIMEZONE)
    for item in annotations.commits[:MAX_COMMITS]:
        lines.append(
            f"- `{item.short_hash}` {item.committed.astimezone(zone):%Y-%m-%d} {item.subject}"
        )
    hidden = len(annotations.commits) - MAX_COMMITS
    if hidden > 0:
        lines.append(f"{ELLIPSIS} and {hidden} more")
    return lines


def render_report(report: WeekData, previous: WeekData, annotations: Sequence[Annotations]) -> str:
    """The report as one Slack markdown message (Russian labels)."""
    lines = [
        f"*Стоимость агентов за неделю {report.week.label()}* "
        f"(сравнение с неделей {previous.week.label()}, время Asia/Nicosia)",
        "Стоимость сессии — максимум cost_usd по её вызовам (cost_usd накопительный).",
        "",
        "*По агентам*",
    ]
    if report.costed or previous.costed:
        lines += _agent_table(report, previous)
    else:
        lines.append("Сессий с известной стоимостью не было ни в одной из двух недель.")
    lines += [
        "",
        "*Итого*",
        _totals_line("Отчётная неделя", report),
        _totals_line("Предыдущая неделя", previous),
        "",
        f"*Топ-{TOP_SESSIONS} самых дорогих сессий отчётной недели*",
        *_top_sessions(report),
    ]
    for section in annotations:
        lines += ["", *_annotation_lines(section)]
    return "\n".join(lines)


# ----------------------------------------------------------------------------------------------
# Job
# ----------------------------------------------------------------------------------------------


def build_report(settings: Settings, slot: dt.datetime) -> str:
    """Build the report for the week that ended at the slot's Monday 00:00 (blocking)."""
    report_week, previous_week = weeks_for_slot(slot)
    report, previous = read_sessions(settings.database_path, report_week, previous_week)
    annotations = (
        read_annotations("sloperator", PACKAGE_DIR, report_week, own_package=True),
        read_annotations(
            "agent workspace", settings.agent_workspace, report_week, own_package=False
        ),
    )
    return render_report(report, previous, annotations)


async def send_report(client: AsyncWebClient, settings: Settings, text: str) -> None:
    """DM the operator, like the other operator DMs; no retry."""
    conversation = await client.conversations_open(users=settings.slack_user_id)
    await client.chat_postMessage(
        channel=conversation["channel"]["id"],
        markdown_text=text,
        unfurl_links=False,
        unfurl_media=False,
    )


async def run_once(client: AsyncWebClient, settings: Settings, slot: dt.datetime) -> str:
    text = await asyncio.to_thread(build_report, settings, slot)
    await send_report(client, settings, text)
    return text


async def run_weekly(
    client: AsyncWebClient,
    settings: Settings,
    enabled: Callable[[], bool] = lambda: True,
    slots: SlotRunner | None = None,
) -> None:
    """Run forever, once a week on Monday 10:00 Cyprus time."""
    slots = slots or SlotRunner(JOB_NAME)
    while True:
        target = await slots.next_slot(lambda now: next_run_at(now), LOGGER, SCHEDULED_MESSAGE)
        if target is None:
            continue
        if not enabled():
            LOGGER.info(DISABLED_MESSAGE)
            continue
        try:
            LOGGER.info(STARTED_MESSAGE)
            await run_once(client, settings, target)
            LOGGER.info(COMPLETED_MESSAGE)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception(FAILED_MESSAGE)


async def cancel_task(task: asyncio.Task[None] | None) -> None:
    if task is not None:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
