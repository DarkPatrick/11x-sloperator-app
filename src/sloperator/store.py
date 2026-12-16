"""Private, local-only SQLite event store."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from urllib.parse import unquote_plus
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sloperator.operations_store import install_schema as install_operations_schema

_CONFLUENCE_URL_RE = re.compile(r"https?://alice\.mu\.se/[^\s<>\]\)\"\\]+", re.I)
_CONFLUENCE_PAGE_ID_RE = re.compile(r"(?:/pages/|pageId=)(\d+)")
_CONFLUENCE_PARENT_PAGE_IDS = frozenset({
    "103614364", "768842224", "103614361", "103614359", "206146291",
})


def _project_pages(text: str) -> dict[str, tuple[str, str]]:
    """Find actual project pages, excluding generic destination pages in prompts."""
    pages: dict[str, tuple[str, str]] = {}
    for url_match in _CONFLUENCE_URL_RE.finditer(text):
        url = url_match.group().rstrip(".,;")
        id_match = _CONFLUENCE_PAGE_ID_RE.search(url)
        if id_match is None or id_match.group(1) in _CONFLUENCE_PARENT_PAGE_IDS:
            continue
        page_id = id_match.group(1)
        slug = re.search(rf"/pages/{page_id}/([^/?#]+)", url)
        title = unquote_plus(slug.group(1)) if slug else f"Страница {page_id}"
        previous = pages.get(page_id)
        if previous is None or (previous[1].startswith("Страница ") and slug):
            pages[page_id] = (f"https://alice.mu.se/pages/viewpage.action?pageId={page_id}", title)
    return pages

SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS workspaces (
    team_id TEXT PRIMARY KEY,
    name TEXT,
    bot_user_id TEXT,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;

CREATE TABLE IF NOT EXISTS channels (
    channel_id TEXT PRIMARY KEY,
    name TEXT,
    kind TEXT NOT NULL,
    is_private INTEGER NOT NULL DEFAULT 0,
    is_member INTEGER NOT NULL DEFAULT 0,
    is_archived INTEGER NOT NULL DEFAULT 0,
    raw_json TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;

CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    event_ts TEXT,
    channel_id TEXT,
    user_id TEXT,
    payload_json TEXT NOT NULL,
    received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;

CREATE TABLE IF NOT EXISTS messages (
    channel_id TEXT NOT NULL,
    message_ts TEXT NOT NULL,
    thread_ts TEXT,
    user_id TEXT,
    bot_id TEXT,
    subtype TEXT,
    text TEXT NOT NULL DEFAULT '',
    deleted INTEGER NOT NULL DEFAULT 0,
    raw_json TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (channel_id, message_ts)
) STRICT;

CREATE INDEX IF NOT EXISTS messages_thread_idx
ON messages(channel_id, thread_ts, message_ts);

CREATE INDEX IF NOT EXISTS events_channel_idx
ON events(channel_id, event_ts);

CREATE TABLE IF NOT EXISTS trigger_rules (
    rule_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 0,
    condition_json TEXT NOT NULL,
    action_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;

CREATE TABLE IF NOT EXISTS action_runs (
    run_id INTEGER PRIMARY KEY,
    rule_id INTEGER NOT NULL REFERENCES trigger_rules(rule_id),
    source_event_id TEXT REFERENCES events(event_id),
    status TEXT NOT NULL,
    result_json TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;

CREATE TABLE IF NOT EXISTS agent_sessions (
    channel_id TEXT NOT NULL,
    thread_ts TEXT NOT NULL,
    provider TEXT NOT NULL CHECK(provider IN ('claude', 'codex')),
    model TEXT NOT NULL,
    external_session_id TEXT,
    status TEXT NOT NULL DEFAULT 'idle',
    turn_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_activity_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    agent_name TEXT,
    PRIMARY KEY (channel_id, thread_ts)
) STRICT;

CREATE TABLE IF NOT EXISTS agent_requests (
    channel_id TEXT NOT NULL,
    message_ts TEXT NOT NULL,
    thread_ts TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (channel_id, message_ts)
) STRICT;

CREATE TABLE IF NOT EXISTS durable_agent_runs (
    channel_id TEXT NOT NULL,
    message_ts TEXT NOT NULL,
    thread_ts TEXT NOT NULL,
    prompt TEXT NOT NULL,
    options_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (channel_id, message_ts)
) STRICT;

CREATE TABLE IF NOT EXISTS admin_agent_messages (
    message_id INTEGER PRIMARY KEY,
    channel_id TEXT NOT NULL,
    thread_ts TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;

CREATE TABLE IF NOT EXISTS scheduled_agent_runs (
    run_id TEXT PRIMARY KEY,
    job_name TEXT NOT NULL DEFAULT 'scheduled-agent',
    provider TEXT NOT NULL CHECK(provider IN ('claude', 'codex')),
    model TEXT NOT NULL,
    external_session_id TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    turn_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    prompt TEXT NOT NULL,
    result_text TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;

CREATE TABLE IF NOT EXISTS jira_task_agent_links (
    task_key TEXT PRIMARY KEY,
    worker_session_id TEXT,
    reviewer_session_id TEXT,
    phase TEXT NOT NULL DEFAULT 'worker',
    last_jira_updated_at TEXT,
    last_confluence_activity_at TEXT,
    last_activity_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    terminal_at TEXT,
    confluence_page_url TEXT,
    confluence_page_version INTEGER,
    worker_handoff TEXT,
    rework_notes TEXT,
    rework_count INTEGER NOT NULL DEFAULT 0,
    review_attempts INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;

-- Jira code tasks (label claude-pr). Kept apart from jira_task_agent_links: every row there is
-- processed by the analytics Jira automation.
CREATE TABLE IF NOT EXISTS jira_code_task_links (
    task_key TEXT PRIMARY KEY,
    orchestrator_session_id TEXT,
    phase TEXT NOT NULL DEFAULT 'working'
        CHECK(phase IN ('working', 'waiting', 'review', 'done', 'reassigned', 'unlabelled')),
    jira_cursor TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    pr_urls TEXT NOT NULL DEFAULT '',
    terminal_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;

CREATE TABLE IF NOT EXISTS admin_codex_sessions (
    session_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    external_thread_id TEXT,
    status TEXT NOT NULL DEFAULT 'idle',
    last_error TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;

CREATE TABLE IF NOT EXISTS admin_codex_messages (
    message_id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES admin_codex_sessions(session_id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
    text TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;

CREATE TABLE IF NOT EXISTS subscription_flow_incidents (
    nature_key TEXT PRIMARY KEY,
    active INTEGER NOT NULL CHECK(active IN (0, 1)),
    components_json TEXT NOT NULL,
    first_alert_ts TEXT NOT NULL,
    last_alert_ts TEXT NOT NULL,
    resolved_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;

CREATE TABLE IF NOT EXISTS anomaly_analysis_cooldowns (
    metric TEXT NOT NULL,
    platform TEXT NOT NULL,
    metric_type TEXT NOT NULL,
    last_launched_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (metric, platform, metric_type)
) STRICT;

CREATE TABLE IF NOT EXISTS pipeline_trigger_runs (
    trigger_key TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    message_ts TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    detail TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (trigger_key, channel_id, message_ts)
) STRICT;

CREATE TABLE IF NOT EXISTS delivered_agent_artifacts (
    channel_id TEXT NOT NULL,
    thread_ts TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    delivered_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (channel_id, thread_ts, fingerprint)
) STRICT;

CREATE TABLE IF NOT EXISTS agent_usage_invocations (
    invocation_id TEXT PRIMARY KEY,
    source_run_id TEXT,
    agent_name TEXT NOT NULL,
    workflow TEXT NOT NULL,
    role TEXT NOT NULL,
    source TEXT NOT NULL,
    provider TEXT NOT NULL CHECK(provider IN ('claude', 'codex')),
    model TEXT NOT NULL,
    external_session_id TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    usage_source TEXT,
    input_tokens INTEGER,
    cache_creation_input_tokens INTEGER,
    cache_read_input_tokens INTEGER,
    output_tokens INTEGER,
    total_tokens INTEGER,
    cost_usd REAL,
    provider_turns INTEGER,
    duration_ms INTEGER,
    error TEXT,
    tool_calls INTEGER,
    tool_counts TEXT,
    skills TEXT,
    subagent_calls INTEGER,
    subagent_tokens INTEGER,
    outcome TEXT,
    workspace_commit TEXT,
    sloperator_commit TEXT,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT
) STRICT;

CREATE INDEX IF NOT EXISTS agent_usage_agent_started_idx
ON agent_usage_invocations(agent_name, started_at);

CREATE INDEX IF NOT EXISTS agent_usage_workflow_started_idx
ON agent_usage_invocations(workflow, role, started_at);
"""
# Resume bookkeeping of a Jira task: what the reviewer still has to judge, and how often the
# worker was sent back, so an interrupted or rejected pass is picked up again by the poll.
JIRA_TASK_PROGRESS_COLUMN_TYPES = (
    ("worker_handoff", "TEXT"),
    ("rework_notes", "TEXT"),
    ("rework_count", "INTEGER NOT NULL DEFAULT 0"),
    ("review_attempts", "INTEGER NOT NULL DEFAULT 0"),
)
JIRA_TASK_PROGRESS_COLUMNS = frozenset(column for column, _ in JIRA_TASK_PROGRESS_COLUMN_TYPES)
JIRA_CODE_TASK_COLUMNS = frozenset({
    "orchestrator_session_id", "phase", "jira_cursor", "attempts", "pr_urls", "terminal_at",
})

AGENT_USAGE_ACTIVITY_COLUMNS = (
    ("tool_calls", "INTEGER"),
    ("tool_counts", "TEXT"),
    ("skills", "TEXT"),
    ("subagent_calls", "INTEGER"),
    ("subagent_tokens", "INTEGER"),
    ("outcome", "TEXT"),
    ("workspace_commit", "TEXT"),
    ("sloperator_commit", "TEXT"),
)
OTP_MESSAGE_RE = re.compile(r"^\s*(?:vpn\s+otp\s+)?\d{6,8}\s*$", re.IGNORECASE)
REDACTED_OTP = "[redacted one-time code]"


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _redact_otp_message(event: Mapping[str, Any]) -> Mapping[str, Any]:
    """Remove ephemeral VPN codes before any local persistence."""
    channel = event.get("channel")
    text = event.get("text")
    if (
        isinstance(channel, str)
        and channel.startswith("D")
        and isinstance(text, str)
        and OTP_MESSAGE_RE.fullmatch(text)
    ):
        redacted = dict(event)
        redacted["text"] = REDACTED_OTP
        return redacted
    return event


@dataclass(frozen=True, slots=True)
class AgentSession:
    """Durable mapping between one Slack thread and one CLI conversation."""

    channel_id: str
    thread_ts: str
    provider: str
    model: str
    external_session_id: str | None
    status: str
    turn_count: int
    last_error: str | None
    agent_name: str | None = None


class EventStore:
    """SQLite repository with one short-lived connection per operation."""

    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        # Set once by the service at startup (`begin_recovery_epoch`). Unset, interrupted-run
        # listings are unfiltered (one-shot CLIs, tests).
        self._recovery_epoch: str | None = None

    def begin_recovery_epoch(self) -> None:
        """Mark the start of this process: runs created later are live, not interrupted.

        Startup recovery can take tens of minutes while the schedulers already run. Without this
        boundary a run a scheduler started meanwhile still has status `running` and would be
        "recovered" a second time (2026-11-16: one design review posted twice). The timestamp is
        read from SQLite so it has the same clock and format as `created_at`.
        """
        with self._connect() as connection:
            self._recovery_epoch = str(connection.execute("SELECT CURRENT_TIMESTAMP").fetchone()[0])

    def artifact_was_delivered(self, channel_id: str, thread_ts: str, fingerprint: str) -> bool:
        with self._connect() as connection:
            return connection.execute(
                "SELECT 1 FROM delivered_agent_artifacts "
                "WHERE channel_id = ? AND thread_ts = ? AND fingerprint = ?",
                (channel_id, thread_ts, fingerprint),
            ).fetchone() is not None

    def record_delivered_artifact(self, channel_id: str, thread_ts: str, fingerprint: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO delivered_agent_artifacts "
                "(channel_id, thread_ts, fingerprint) VALUES (?, ?, ?)",
                (channel_id, thread_ts, fingerprint),
            )

    def initialize(self) -> None:
        """Create a private database and apply idempotent schema migrations."""
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.path.parent, 0o700)
        with self._connect() as connection:
            connection.executescript(SCHEMA)
            agent_session_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(agent_sessions)")
            }
            if "last_activity_at" not in agent_session_columns:
                connection.execute(
                    "ALTER TABLE agent_sessions ADD COLUMN last_activity_at TEXT"
                )
                connection.execute(
                    """
                    UPDATE agent_sessions
                    SET last_activity_at = updated_at
                    WHERE last_activity_at IS NULL
                    """
                )
            if "agent_name" not in agent_session_columns:
                connection.execute("ALTER TABLE agent_sessions ADD COLUMN agent_name TEXT")
            scheduled_columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(scheduled_agent_runs)")
            }
            task_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(jira_task_agent_links)")
            }
            if "confluence_page_url" not in task_columns:
                connection.execute("ALTER TABLE jira_task_agent_links ADD COLUMN confluence_page_url TEXT")
            if "confluence_page_version" not in task_columns:
                connection.execute("ALTER TABLE jira_task_agent_links ADD COLUMN confluence_page_version INTEGER")
            for column, kind in JIRA_TASK_PROGRESS_COLUMN_TYPES:
                if column not in task_columns:
                    connection.execute(
                        f"ALTER TABLE jira_task_agent_links ADD COLUMN {column} {kind}"
                    )
            usage_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(agent_usage_invocations)")
            }
            for column, kind in AGENT_USAGE_ACTIVITY_COLUMNS:
                if column not in usage_columns:
                    connection.execute(
                        f"ALTER TABLE agent_usage_invocations ADD COLUMN {column} {kind}"
                    )
            if "job_name" not in scheduled_columns:
                connection.execute(
                    "ALTER TABLE scheduled_agent_runs ADD COLUMN job_name TEXT "
                    "NOT NULL DEFAULT 'experiment-finalizer'"
                )
                connection.execute(
                    """
                    UPDATE scheduled_agent_runs
                    SET job_name = 'experiment-config-check'
                    WHERE prompt LIKE '%automated review of newly started%'
                       OR prompt LIKE '%configuration audit%'
                       OR prompt LIKE '%configuration with the project%'
                    """
                )
            connection.execute(
                """
                UPDATE agent_sessions
                SET agent_name = COALESCE(
                    (
                        SELECT CASE
                            WHEN r.job_name LIKE '%-reviewer'
                                THEN substr(r.job_name, 1, length(r.job_name) - 9) || '/slack'
                            WHEN r.job_name LIKE '%-preparer'
                                THEN substr(r.job_name, 1, length(r.job_name) - 9) || '/slack'
                            ELSE r.job_name || '/slack'
                        END
                        FROM scheduled_agent_runs AS r
                        WHERE r.external_session_id = agent_sessions.external_session_id
                        ORDER BY datetime(r.updated_at) DESC
                        LIMIT 1
                    ),
                    'slack/general'
                )
                WHERE agent_name IS NULL
                """
            )
            connection.execute(
                """
                UPDATE admin_codex_sessions
                SET status = 'failed',
                    last_error = 'Service restarted during an active turn',
                    updated_at = CURRENT_TIMESTAMP
                WHERE status = 'running'
                """
            )
            connection.execute(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES ('schema_version', '6')"
            )
            install_operations_schema(connection)
        os.chmod(self.path, 0o600)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=10000")
        return connection

    def start_agent_usage_invocation(
        self,
        invocation_id: str,
        *,
        source_run_id: str | None,
        agent_name: str,
        workflow: str,
        role: str,
        source: str,
        provider: str,
        model: str,
        external_session_id: str | None,
        workspace_commit: str | None = None,
        sloperator_commit: str | None = None,
    ) -> None:
        """Persist an invocation before the provider process starts."""
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO agent_usage_invocations(
                    invocation_id, source_run_id, agent_name, workflow, role, source,
                    provider, model, external_session_id, workspace_commit, sloperator_commit
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    invocation_id, source_run_id, agent_name, workflow, role, source,
                    provider, model, external_session_id, workspace_commit, sloperator_commit,
                ),
            )

    def finish_agent_usage_invocation(
        self,
        invocation_id: str,
        *,
        status: str,
        usage_source: str | None = None,
        input_tokens: int | None = None,
        cache_creation_input_tokens: int | None = None,
        cache_read_input_tokens: int | None = None,
        output_tokens: int | None = None,
        total_tokens: int | None = None,
        cost_usd: float | None = None,
        provider_turns: int | None = None,
        duration_ms: int | None = None,
        external_session_id: str | None = None,
        error: str | None = None,
        outcome: str | None = None,
        tool_calls: int | None = None,
        tool_counts: Mapping[str, int] | None = None,
        skills: Sequence[str] | None = None,
        subagent_calls: int | None = None,
        subagent_tokens: int | None = None,
    ) -> None:
        """Complete one invocation, retaining rows even for failures and timeouts."""
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE agent_usage_invocations
                SET status = ?, usage_source = ?, input_tokens = ?,
                    cache_creation_input_tokens = ?, cache_read_input_tokens = ?,
                    output_tokens = ?, total_tokens = ?, cost_usd = ?, provider_turns = ?,
                    duration_ms = ?, external_session_id = COALESCE(?, external_session_id),
                    error = ?, outcome = ?, tool_calls = ?, tool_counts = ?, skills = ?,
                    subagent_calls = ?, subagent_tokens = ?, finished_at = CURRENT_TIMESTAMP
                WHERE invocation_id = ?
                """,
                (
                    status, usage_source, input_tokens, cache_creation_input_tokens,
                    cache_read_input_tokens, output_tokens, total_tokens, cost_usd,
                    provider_turns, duration_ms, external_session_id, error, outcome or status,
                    tool_calls, _json(dict(tool_counts)) if tool_counts is not None else None,
                    _json(list(skills)) if skills is not None else None,
                    subagent_calls, subagent_tokens, invocation_id,
                ),
            )

    def agent_usage_report(self, days: int = 30) -> dict[str, Any]:
        """Return compact per-agent aggregates, daily dynamics and recent invocations."""
        days = min(max(int(days), 1), 365)
        window = f"-{days - 1} days"
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            agents = connection.execute(
                """
                SELECT agent_name, workflow, role, provider, model,
                       COUNT(*) AS invocations,
                       SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed,
                       SUM(CASE WHEN status = 'running' THEN 1 ELSE 0 END) AS running,
                       SUM(CASE WHEN status NOT IN ('completed', 'running') THEN 1 ELSE 0 END)
                           AS failed,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(cache_creation_input_tokens), 0) AS cache_creation_input_tokens,
                       COALESCE(SUM(cache_read_input_tokens), 0) AS cache_read_input_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(total_tokens), 0) AS total_tokens,
                       ROUND(AVG(total_tokens), 1) AS avg_tokens,
                       MAX(total_tokens) AS max_tokens,
                       ROUND(AVG(duration_ms), 0) AS avg_duration_ms,
                       ROUND(AVG(tool_calls), 1) AS avg_tool_calls,
                       ROUND(COALESCE(SUM(cost_usd), 0), 4) AS cost_usd
                FROM agent_usage_invocations
                WHERE date(started_at) >= date('now', ?)
                GROUP BY agent_name, workflow, role, provider, model
                ORDER BY total_tokens DESC, invocations DESC
                """,
                (window,),
            ).fetchall()
            daily = connection.execute(
                """
                SELECT date(started_at) AS day, agent_name,
                       COUNT(*) AS invocations,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(cache_creation_input_tokens), 0) AS cache_creation_input_tokens,
                       COALESCE(SUM(cache_read_input_tokens), 0) AS cache_read_input_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(total_tokens), 0) AS total_tokens
                FROM agent_usage_invocations
                WHERE date(started_at) >= date('now', ?)
                GROUP BY date(started_at), agent_name
                ORDER BY day, agent_name
                """,
                (window,),
            ).fetchall()
            recent = connection.execute(
                """
                SELECT i.invocation_id, i.source_run_id, i.agent_name, i.workflow,
                       i.role, i.source, i.provider, i.model, i.external_session_id,
                       i.status, i.usage_source, i.input_tokens,
                       i.cache_creation_input_tokens, i.cache_read_input_tokens,
                       i.output_tokens, i.total_tokens, i.cost_usd, i.provider_turns,
                       i.duration_ms, i.error, i.started_at, i.finished_at,
                       i.outcome, i.tool_calls, i.tool_counts, i.skills, i.subagent_calls,
                       i.subagent_tokens, i.workspace_commit, i.sloperator_commit,
                       substr(s.prompt, 1, 2048) AS source_prompt
                FROM agent_usage_invocations AS i
                LEFT JOIN scheduled_agent_runs AS s ON s.run_id = i.source_run_id
                ORDER BY datetime(i.started_at) DESC
                LIMIT 200
                """
            ).fetchall()
            jira_rows = connection.execute(
                """
                SELECT i.agent_name, i.total_tokens, i.started_at,
                       substr(s.prompt, 1, 2048) AS prompt
                FROM agent_usage_invocations AS i
                JOIN scheduled_agent_runs AS s ON s.run_id = i.source_run_id
                WHERE i.agent_name LIKE 'jira-task/%'
                  AND date(i.started_at) >= date('now', ?)
                """,
                (window,),
            ).fetchall()
            project_rows = connection.execute(
                """
                SELECT i.agent_name, i.total_tokens, i.started_at,
                       s.prompt, s.result_text
                FROM agent_usage_invocations AS i
                JOIN scheduled_agent_runs AS s ON s.run_id = i.source_run_id
                WHERE date(i.started_at) >= date('now', ?)
                """,
                (window,),
            ).fetchall()
            linked_pages = {
                row["task_key"]: row["confluence_page_url"]
                for row in connection.execute(
                    "SELECT task_key, confluence_page_url FROM jira_task_agent_links "
                    "WHERE confluence_page_url IS NOT NULL"
                )
            }
        recent_items = []
        for row in recent:
            item = dict(row)
            prompt = item.pop("source_prompt") or ""
            match = re.search(r"\bJira task ([A-Z][A-Z0-9]+-\d+)\b", prompt)
            item["task_key"] = match.group(1) if match else None
            recent_items.append(item)
        jira_tasks: dict[tuple[str, str], dict[str, Any]] = {}
        for row in jira_rows:
            match = re.search(r"\bJira task ([A-Z][A-Z0-9]+-\d+)\b", row["prompt"])
            if match is None:
                continue
            key = (match.group(1), row["agent_name"])
            item = jira_tasks.setdefault(key, {
                "task_key": key[0], "agent_name": key[1],
                "invocations": 0, "total_tokens": 0, "last_started_at": "",
            })
            item["invocations"] += 1
            item["total_tokens"] += row["total_tokens"] or 0
            item["last_started_at"] = max(item["last_started_at"], row["started_at"])
        project_candidates = []
        task_page_ids: dict[str, set[str]] = {}
        page_details: dict[str, tuple[str, str]] = {}
        for row in project_rows:
            prompt, result = row["prompt"] or "", row["result_text"] or ""
            task_match = re.search(r"\bJira task ([A-Z][A-Z0-9]+-\d+)\b", prompt)
            task_key = task_match.group(1) if task_match else None
            pages = _project_pages(result + "\n" + prompt)
            if not pages and task_key in linked_pages:
                pages = _project_pages(linked_pages[task_key])
            for page_id, details in pages.items():
                previous = page_details.get(page_id)
                if previous is None or previous[1].startswith("Страница "):
                    page_details[page_id] = details
            if task_key and len(pages) == 1:
                task_page_ids.setdefault(task_key, set()).update(pages)
            project_candidates.append((row, task_key, set(pages)))
        confluence_projects: dict[tuple[str, str], dict[str, Any]] = {}
        for row, task_key, page_ids in project_candidates:
            if not page_ids and task_key:
                page_ids = task_page_ids.get(task_key, set())
            if len(page_ids) != 1:
                continue
            page_id = next(iter(page_ids))
            key = (page_id, row["agent_name"])
            page_url, title = page_details[page_id]
            item = confluence_projects.setdefault(key, {
                "page_id": page_id, "page_url": page_url, "title": title,
                "agent_name": row["agent_name"], "invocations": 0,
                "total_tokens": 0, "last_started_at": "",
            })
            item["title"] = title
            item["invocations"] += 1
            item["total_tokens"] += row["total_tokens"] or 0
            item["last_started_at"] = max(item["last_started_at"], row["started_at"])
        return {
            "days": days,
            "agents": [dict(row) for row in agents],
            "daily": [dict(row) for row in daily],
            "recent": recent_items,
            "jira_tasks": sorted(
                jira_tasks.values(), key=lambda item: item["last_started_at"], reverse=True
            ),
            "confluence_projects": sorted(
                confluence_projects.values(),
                key=lambda item: item["last_started_at"], reverse=True,
            ),
        }

    def upsert_workspace(self, team_id: str, name: str, bot_user_id: str) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO workspaces(team_id, name, bot_user_id)
                VALUES (?, ?, ?)
                ON CONFLICT(team_id) DO UPDATE SET
                    name=excluded.name,
                    bot_user_id=excluded.bot_user_id,
                    updated_at=CURRENT_TIMESTAMP
                """,
                (team_id, name, bot_user_id),
            )

    def upsert_channels(self, channels: Sequence[Mapping[str, Any]], kind: str) -> None:
        rows = [
            (
                channel["id"],
                channel.get("name") or channel.get("user"),
                kind,
                int(bool(channel.get("is_private"))),
                int(bool(channel.get("is_member"))),
                int(bool(channel.get("is_archived"))),
                _json(channel),
            )
            for channel in channels
            if isinstance(channel.get("id"), str)
        ]
        with self._connect() as connection:
            connection.executemany(
                """
                INSERT INTO channels(
                    channel_id, name, kind, is_private, is_member, is_archived, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel_id) DO UPDATE SET
                    name=excluded.name,
                    kind=excluded.kind,
                    is_private=excluded.is_private,
                    is_member=excluded.is_member,
                    is_archived=excluded.is_archived,
                    raw_json=excluded.raw_json,
                    updated_at=CURRENT_TIMESTAMP
                """,
                rows,
            )

    def record_event(self, body: Mapping[str, Any], event: Mapping[str, Any]) -> None:
        """Persist an Events API envelope and its normalized message."""
        event = _redact_otp_message(event)
        if body.get("event") is not event:
            body = {**body, "event": event}
        event_id = body.get("event_id")
        if not isinstance(event_id, str):
            event_id = (
                f"{event.get('type', 'unknown')}:{event.get('event_ts', event.get('ts', ''))}"
            )
        channel_id = event.get("channel")
        user_id = event.get("user")
        with self._connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO events(
                    event_id, event_type, event_ts, channel_id, user_id, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    str(event.get("type", "unknown")),
                    event.get("event_ts") or event.get("ts"),
                    channel_id if isinstance(channel_id, str) else None,
                    user_id if isinstance(user_id, str) else None,
                    _json(body),
                ),
            )
            if event.get("type") == "message":
                self._upsert_message(connection, event)

    def upsert_history_messages(
        self, channel_id: str, messages: Sequence[Mapping[str, Any]]
    ) -> None:
        with self._connect() as connection:
            for message in messages:
                self._upsert_message(
                    connection,
                    _redact_otp_message({**message, "channel": channel_id}),
                    channel_id,
                )

    def _upsert_message(
        self,
        connection: sqlite3.Connection,
        event: Mapping[str, Any],
        fallback_channel_id: str | None = None,
    ) -> None:
        channel_id = event.get("channel") or fallback_channel_id
        message: Mapping[str, Any] = event
        deleted = False

        if event.get("subtype") == "message_changed" and isinstance(event.get("message"), Mapping):
            message = event["message"]
        elif event.get("subtype") == "message_deleted":
            previous = event.get("previous_message")
            message = previous if isinstance(previous, Mapping) else event
            deleted = True

        message_ts = message.get("ts") or event.get("deleted_ts")
        if not isinstance(channel_id, str) or not isinstance(message_ts, str):
            return

        connection.execute(
            """
            INSERT INTO messages(
                channel_id, message_ts, thread_ts, user_id, bot_id, subtype,
                text, deleted, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(channel_id, message_ts) DO UPDATE SET
                thread_ts=excluded.thread_ts,
                user_id=excluded.user_id,
                bot_id=excluded.bot_id,
                subtype=excluded.subtype,
                text=excluded.text,
                deleted=excluded.deleted,
                raw_json=excluded.raw_json,
                updated_at=CURRENT_TIMESTAMP
            """,
            (
                channel_id,
                message_ts,
                message.get("thread_ts"),
                message.get("user"),
                message.get("bot_id"),
                message.get("subtype"),
                str(message.get("text", "")),
                int(deleted),
                _json(message),
            ),
        )

    def summary(self) -> dict[str, int]:
        """Return non-sensitive archive counts."""
        with self._connect() as connection:
            keys = {
                "channels": "SELECT count(*) FROM channels",
                "member_channels": "SELECT count(*) FROM channels WHERE is_member = 1",
                "events": "SELECT count(*) FROM events",
                "messages": "SELECT count(*) FROM messages",
                "threads": (
                    "SELECT count(DISTINCT channel_id || ':' || thread_ts) "
                    "FROM messages WHERE thread_ts IS NOT NULL"
                ),
                "enabled_rules": "SELECT count(*) FROM trigger_rules WHERE enabled = 1",
                "agent_sessions": "SELECT count(*) FROM agent_sessions",
                "agent_requests": "SELECT count(*) FROM agent_requests",
            }
            return {
                key: int(connection.execute(query).fetchone()[0]) for key, query in keys.items()
            }

    def contains_message(self, channel_id: str, message_ts: str) -> bool:
        """Return whether a message is already present in the archive."""
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM messages
                WHERE channel_id = ? AND message_ts = ?
                """,
                (channel_id, message_ts),
            ).fetchone()
        return row is not None

    def message_context(self, channel_id: str, message_ts: str) -> dict[str, Any] | None:
        """Return routing metadata for one archived Slack message."""
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                """
                SELECT message_ts, thread_ts, user_id, bot_id
                FROM messages
                WHERE channel_id = ? AND message_ts = ? AND deleted = 0
                """,
                (channel_id, message_ts),
            ).fetchone()
        return dict(row) if row is not None else None

    def contains_channel(self, channel_id: str) -> bool:
        """Return whether a conversation is already present in the map."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM channels WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
        return row is not None

    def get_agent_session(self, channel_id: str, thread_ts: str) -> AgentSession | None:
        """Load the agent session associated with a Slack thread."""
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT channel_id, thread_ts, provider, model, external_session_id,
                       status, turn_count, last_error, agent_name
                FROM agent_sessions
                WHERE channel_id = ? AND thread_ts = ?
                """,
                (channel_id, thread_ts),
            ).fetchone()
        return AgentSession(*row) if row is not None else None

    def list_agent_sessions(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return recent agent sessions with channel names for the admin UI."""
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                """
                SELECT s.channel_id, COALESCE(c.name, s.channel_id) AS channel_name,
                       s.thread_ts, s.provider, s.model, s.external_session_id,
                       s.status, s.turn_count, s.last_error, s.created_at,
                       s.updated_at, s.last_activity_at, s.agent_name
                FROM agent_sessions AS s
                LEFT JOIN channels AS c ON c.channel_id = s.channel_id
                ORDER BY datetime(s.updated_at) DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def record_pipeline_trigger_run(
        self,
        trigger_key: str,
        channel_id: str,
        message_ts: str,
        status: str,
        detail: str | None = None,
    ) -> None:
        """Record a run of a trigger that launches no agent.

        The admin trigger calendar is otherwise built from `agent_requests`, so a trigger that
        does its work itself — the alert-dashboard rebuild runs four deterministic scripts —
        would never appear there, however many times it fired. It reports here instead, keyed by
        the Slack message that started the run so a redelivery updates the row rather than
        adding one.
        """
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO pipeline_trigger_runs
                    (trigger_key, channel_id, message_ts, status, detail)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(trigger_key, channel_id, message_ts) DO UPDATE SET
                    status = excluded.status,
                    detail = excluded.detail,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (trigger_key, channel_id, message_ts, status, detail),
            )
            connection.commit()

    def _pipeline_trigger_runs(self, days: int) -> list[dict[str, Any]]:
        """The agentless half of the trigger calendar, shaped like the agent-backed half."""
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                """
                SELECT p.trigger_key, p.channel_id,
                       COALESCE(c.name, p.channel_id) AS channel_name,
                       p.message_ts, p.status, p.detail, p.created_at, p.updated_at
                FROM pipeline_trigger_runs AS p
                LEFT JOIN channels AS c ON c.channel_id = p.channel_id
                WHERE datetime(p.created_at) >= datetime('now', ?)
                ORDER BY datetime(p.created_at) DESC
                """,
                (f"-{days} days",),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            # The run is its own thread anchor: there is no agent thread to point at.
            thread_ts = item["message_ts"]
            result.append({
                "channel_id": item["channel_id"],
                "channel_name": item["channel_name"],
                "message_ts": item["message_ts"],
                "thread_ts": thread_ts,
                "status": item["status"],
                "detail": item["detail"],
                "created_at": item["created_at"],
                "updated_at": item["updated_at"],
                # No agent ran, so the calendar must not offer a session link for this row.
                "session_status": None,
                "provider": None,
                "model": None,
                "external_session_id": None,
                "trigger": item["trigger_key"],
                "session_exists": False,
                "slack_url": (
                    f"https://slack.com/archives/{item['channel_id']}/"
                    f"p{thread_ts.replace('.', '')}"
                ),
            })
        return result

    def list_slack_trigger_runs(self, days: int = 28) -> list[dict[str, Any]]:
        """Return recent event-driven trigger launches for the admin trigger calendar.

        Two sources: triggers that hand the work to an agent leave a row in `agent_requests`,
        and triggers that run a pipeline themselves report into `pipeline_trigger_runs`. Both
        are returned in one list, newest first, in the same shape.
        """
        suffixes = {
            ":monetisation-analysis": "analytics-anomaly",
            ":subscription-flow-analysis": "subscription-flow",
            ":mobile-health-analysis": "mobile-health",
            ":web-health-analysis": "web-health",
            ":smp-health-analysis": "smp-health",
        }
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                """
                SELECT r.channel_id, COALESCE(c.name, r.channel_id) AS channel_name,
                       r.message_ts, r.thread_ts, r.status, r.created_at, r.updated_at,
                       s.status AS session_status, s.provider, s.model,
                       s.external_session_id
                FROM agent_requests AS r
                LEFT JOIN agent_sessions AS s
                  ON s.channel_id = r.channel_id AND s.thread_ts = r.thread_ts
                LEFT JOIN channels AS c ON c.channel_id = r.channel_id
                WHERE datetime(r.created_at) >= datetime('now', ?)
                  AND (
                    r.message_ts LIKE '%:monetisation-analysis'
                    OR r.message_ts LIKE '%:subscription-flow-analysis'
                    OR r.message_ts LIKE '%:mobile-health-analysis'
                    OR r.message_ts LIKE '%:web-health-analysis'
                    OR r.message_ts LIKE '%:smp-health-analysis'
                  )
                ORDER BY datetime(r.created_at) DESC
                """,
                (f"-{days} days",),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            message_ts = item["message_ts"]
            trigger = next(
                key for suffix, key in suffixes.items() if message_ts.endswith(suffix)
            )
            item["trigger"] = trigger
            item["session_exists"] = item["session_status"] is not None
            item["slack_url"] = (
                f"https://slack.com/archives/{item['channel_id']}/"
                f"p{item['thread_ts'].replace('.', '')}"
            )
            result.append(item)
        result.extend(self._pipeline_trigger_runs(days))
        result.sort(key=lambda row: str(row["created_at"]), reverse=True)
        return result

    def bot_channel_messages(
        self, channel_ids: list[str], since_ts: float, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Return top-level bot-posted messages from channels since a Slack timestamp."""
        if not channel_ids:
            return []
        placeholders = ", ".join("?" for _ in channel_ids)
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                f"""
                SELECT channel_id, message_ts, text
                FROM messages
                WHERE channel_id IN ({placeholders})
                  AND CAST(message_ts AS REAL) >= ?
                  AND (thread_ts IS NULL OR thread_ts = message_ts)
                  AND bot_id IS NOT NULL
                  AND deleted = 0
                ORDER BY CAST(message_ts AS REAL)
                LIMIT ?
                """,
                (*channel_ids, since_ts, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def thread_messages(
        self, channel_id: str, thread_ts: str, limit: int = 30
    ) -> list[dict[str, Any]]:
        """Return recent persisted messages from one Slack thread."""
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                """
                SELECT message_ts, user_id, bot_id, text, updated_at
                FROM (
                    SELECT message_ts, user_id, bot_id, text, updated_at,
                           CAST(message_ts AS REAL) AS sort_key
                    FROM messages
                    WHERE channel_id = ?
                      AND (message_ts = ? OR thread_ts = ?)
                      AND deleted = 0
                    UNION ALL
                    SELECT 'admin:' || message_id, 'admin', NULL, text, created_at,
                           CAST(strftime('%s', created_at) AS REAL)
                    FROM admin_agent_messages
                    WHERE channel_id = ? AND thread_ts = ?
                )
                ORDER BY sort_key DESC
                LIMIT ?
                """,
                (channel_id, thread_ts, thread_ts, channel_id, thread_ts, limit),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def record_admin_agent_message(
        self, channel_id: str, thread_ts: str, text: str
    ) -> None:
        """Persist a message submitted through the local admin UI."""
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO admin_agent_messages(channel_id, thread_ts, text)
                VALUES (?, ?, ?)
                """,
                (channel_id, thread_ts, text),
            )

    def create_scheduled_agent_run(
        self,
        run_id: str,
        job_name: str,
        provider: str,
        model: str,
        external_session_id: str | None,
        prompt: str,
    ) -> None:
        """Persist a headless cron run before the provider starts."""
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO scheduled_agent_runs(
                    run_id, job_name, provider, model, external_session_id, prompt
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (run_id, job_name, provider, model, external_session_id, prompt),
            )

    def set_scheduled_agent_external_session_id(
        self,
        run_id: str,
        external_session_id: str,
    ) -> None:
        """Persist a replacement provider session before resuming scheduled work."""
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE scheduled_agent_runs
                SET external_session_id = ?, updated_at = CURRENT_TIMESTAMP
                WHERE run_id = ?
                """,
                (external_session_id, run_id),
            )

    def upsert_jira_task_agent_link(
        self,
        task_key: str,
        *,
        worker_session_id: str | None = None,
        reviewer_session_id: str | None = None,
        phase: str = "worker",
        last_jira_updated_at: str | None = None,
        last_confluence_activity_at: str | None = None,
        terminal_at: str | None = None,
        confluence_page_url: str | None = None,
        confluence_page_version: int | None = None,
    ) -> None:
        """Persist the durable worker/reviewer ownership for a Jira task."""
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO jira_task_agent_links(
                    task_key, worker_session_id, reviewer_session_id, phase,
                    last_jira_updated_at, last_confluence_activity_at, terminal_at, confluence_page_url, confluence_page_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_key) DO UPDATE SET
                    worker_session_id = COALESCE(excluded.worker_session_id, worker_session_id),
                    reviewer_session_id = COALESCE(excluded.reviewer_session_id, reviewer_session_id),
                    phase = excluded.phase,
                    last_jira_updated_at = COALESCE(excluded.last_jira_updated_at, last_jira_updated_at),
                    last_confluence_activity_at = COALESCE(excluded.last_confluence_activity_at, last_confluence_activity_at),
                    terminal_at = excluded.terminal_at,
                    confluence_page_url = COALESCE(excluded.confluence_page_url, confluence_page_url),
                    confluence_page_version = COALESCE(excluded.confluence_page_version, confluence_page_version),
                    last_activity_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (task_key, worker_session_id, reviewer_session_id, phase,
                 last_jira_updated_at, last_confluence_activity_at, terminal_at, confluence_page_url, confluence_page_version),
            )

    def set_jira_task_progress(self, task_key: str, **values: Any) -> None:
        """Overwrite resume bookkeeping of a Jira task link, NULLs included.

        `upsert_jira_task_agent_link` keeps old values on NULL, which cannot clear a consumed
        worker handoff or rework note; this setter writes exactly what it is given.
        """
        unknown = set(values) - JIRA_TASK_PROGRESS_COLUMNS
        if unknown:
            raise ValueError(f"Unknown Jira task progress columns: {sorted(unknown)}")
        if not values:
            return
        assignments = ", ".join(f"{column} = ?" for column in values)
        with self._connect() as connection:
            connection.execute(
                f"UPDATE jira_task_agent_links SET {assignments}, "  # columns are allow-listed above
                "updated_at = CURRENT_TIMESTAMP WHERE task_key = ?",
                (*values.values(), task_key),
            )

    def jira_task_agent_link(self, task_key: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                "SELECT * FROM jira_task_agent_links WHERE task_key = ?", (task_key,)
            ).fetchone()
        return dict(row) if row else None

    def scheduler_slot(self, job_name: str) -> str | None:
        """Return the last slot a scheduler loop handled for ``job_name`` (ISO time)."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT value FROM metadata WHERE key = ?",
                (f"scheduler-slot:{job_name}",),
            ).fetchone()
        return None if row is None else str(row[0])

    def record_scheduler_slot(self, job_name: str, slot: str) -> None:
        """Durably record ``slot`` (ISO time) as handled for ``job_name``."""
        with self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
                (f"scheduler-slot:{job_name}", slot),
            )

    def sync_completed_planner_tasks(self) -> int:
        """Enroll past and future successful planner tasks once, without resetting ownership."""
        from sloperator.planner_task_tracking import completed_task

        enrolled = 0
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            runs = connection.execute(
                """
                SELECT * FROM scheduled_agent_runs
                WHERE status = 'completed' AND external_session_id IS NOT NULL
                  AND job_name IN ('experiment-design-reviewer',
                                   'experiment-analytics-reviewer',
                                   'experiment-finalizer-reviewer',
                                   'crm-finalizer-reviewer',
                                   'crm-post-analysis-reviewer')
                  AND NOT EXISTS (
                    SELECT 1 FROM metadata
                    WHERE key = 'planner-task-tracked:' || scheduled_agent_runs.run_id
                  )
                ORDER BY datetime(updated_at) DESC
                """
            ).fetchall()
            for run in runs:
                task_key = completed_task(
                    run['job_name'], run['result_text'] or '', run['prompt']
                )
                if task_key:
                    cursor = connection.execute(
                        """
                        INSERT OR IGNORE INTO jira_task_agent_links(
                            task_key, reviewer_session_id, phase, last_jira_updated_at
                        ) VALUES (?, ?, 'reviewer', ?)
                        """,
                        (task_key, run['external_session_id'],
                         run['updated_at'].replace(' ', 'T') + '+00:00'),
                    )
                    enrolled += cursor.rowcount
                connection.execute(
                    "INSERT OR IGNORE INTO metadata(key, value) VALUES (?, '1')",
                    ('planner-task-tracked:' + run['run_id'],),
                )
        return enrolled

    def active_jira_task_agent_links(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT * FROM jira_task_agent_links WHERE terminal_at IS NULL"
            ).fetchall()
        return [dict(row) for row in rows]

    def cleanup_jira_task_agent_links(self) -> int:
        """Drop terminal Jira task links after one quiet day."""
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM jira_task_agent_links WHERE terminal_at IS NOT NULL "
                "AND datetime(terminal_at) <= datetime('now', '-1 day')"
            )
            return cursor.rowcount

    def start_jira_code_task_link(self, task_key: str, *, jira_cursor: str | None) -> None:
        """Create (or restart after a terminal end) the code-task link of a Jira issue."""
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO jira_code_task_links(task_key, phase, jira_cursor)
                VALUES (?, 'working', ?)
                ON CONFLICT(task_key) DO UPDATE SET
                    orchestrator_session_id = NULL,
                    phase = 'working',
                    jira_cursor = excluded.jira_cursor,
                    attempts = 0,
                    pr_urls = '',
                    terminal_at = NULL,
                    created_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (task_key, jira_cursor),
            )

    def update_jira_code_task_link(self, task_key: str, **values: Any) -> None:
        """Overwrite the given columns of an existing code-task link, NULLs included."""
        unknown = set(values) - JIRA_CODE_TASK_COLUMNS
        if unknown:
            raise ValueError(f"Unknown Jira code task columns: {sorted(unknown)}")
        if not values:
            return
        assignments = ", ".join(f"{column} = ?" for column in values)
        with self._connect() as connection:
            connection.execute(
                f"UPDATE jira_code_task_links SET {assignments}, "  # columns are allow-listed
                "updated_at = CURRENT_TIMESTAMP WHERE task_key = ?",
                (*values.values(), task_key),
            )

    def jira_code_task_link(self, task_key: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                "SELECT * FROM jira_code_task_links WHERE task_key = ?", (task_key,)
            ).fetchone()
        return dict(row) if row else None

    def active_jira_code_task_links(self) -> list[dict[str, Any]]:
        """Code-task links that are not terminal, oldest first."""
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT * FROM jira_code_task_links WHERE terminal_at IS NULL "
                "ORDER BY datetime(created_at), task_key"
            ).fetchall()
        return [dict(row) for row in rows]

    def cleanup_jira_code_task_links(self) -> int:
        """Drop terminal code-task links one day after they became terminal."""
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM jira_code_task_links WHERE terminal_at IS NOT NULL "
                "AND datetime(terminal_at) <= datetime('now', '-1 day')"
            )
            return cursor.rowcount

    def finish_scheduled_agent_run(
        self,
        run_id: str,
        *,
        status: str,
        external_session_id: str | None = None,
        result_text: str | None = None,
        last_error: str | None = None,
    ) -> None:
        """Record the terminal state and final provider response of a cron run."""
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE scheduled_agent_runs
                SET status = ?,
                    external_session_id = COALESCE(?, external_session_id),
                    turn_count = CASE WHEN ? = 'completed' THEN 1 ELSE turn_count END,
                    result_text = COALESCE(?, result_text),
                    last_error = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE run_id = ?
                """,
                (status, external_session_id, status, result_text, last_error, run_id),
            )

    def abandon_stale_scheduled_agent_runs(self, max_age_hours: int = 24) -> list[str]:
        """Stop resuming unfinished cron turns that their next scheduled run has superseded.

        Every recurring job runs at least daily and times out within hours, so an unfinished
        turn older than a day is no longer worth resuming on each service restart.
        """
        with self._connect() as connection:
            rows = connection.execute(
                """
                UPDATE scheduled_agent_runs
                SET status = 'abandoned',
                    last_error = COALESCE(last_error, 'stale unfinished run; not resumed'),
                    updated_at = CURRENT_TIMESTAMP
                WHERE status IN ('running', 'interrupted', 'recovered')
                  AND datetime(created_at) <= datetime('now', ?)
                RETURNING job_name || ' ' || run_id
                """,
                (f"-{int(max_age_hours)} hours",),
            ).fetchall()
        return [str(row[0]) for row in rows]

    def scheduled_run_history(self) -> list[dict[str, Any]]:
        """Read 28 days of scheduler outcomes without the agent UI's session limit."""
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                """
                SELECT job_name AS channel_name, status, created_at, updated_at
                FROM scheduled_agent_runs
                WHERE datetime(created_at) >= datetime('now', '-28 days')
                ORDER BY datetime(created_at) DESC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def list_scheduled_agent_runs(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return durable cron/headless runs in the agent-session UI shape."""
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                """
                SELECT run_id, job_name, provider, model, external_session_id, status,
                       turn_count, last_error, prompt, result_text,
                       created_at, updated_at
                FROM scheduled_agent_runs
                ORDER BY datetime(updated_at) DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            run_id = item.pop("run_id")
            job_name = item.pop("job_name")
            messages = [
                {
                    "message_ts": "prompt",
                    "user_id": "scheduler",
                    "bot_id": None,
                    "text": item.pop("prompt"),
                    "updated_at": item["created_at"],
                }
            ]
            result_text = item.pop("result_text")
            if result_text:
                messages.append(
                    {
                        "message_ts": "result",
                        "user_id": "agent",
                        "bot_id": None,
                        "text": result_text,
                        "updated_at": item["updated_at"],
                    }
                )
            result.append(
                {
                    **item,
                    "channel_id": "scheduled",
                    "channel_name": job_name,
                    "thread_ts": run_id,
                    "last_activity_at": item["updated_at"],
                    "headless": True,
                    "messages": messages,
                }
            )
        return result

    def delete_scheduled_agent_run(self, run_id: str) -> bool:
        """Permanently remove one completed scheduled run from admin history."""
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM scheduled_agent_runs WHERE run_id = ?",
                (run_id,),
            )
        return cursor.rowcount == 1

    def create_admin_codex_session(self, session_id: str, title: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO admin_codex_sessions(session_id, title) VALUES (?, ?)",
                (session_id, title),
            )

    def list_admin_codex_sessions(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            connection.row_factory = sqlite3.Row
            sessions = connection.execute(
                """
                SELECT session_id, title, external_thread_id, status, last_error,
                       created_at, updated_at
                FROM admin_codex_sessions
                ORDER BY datetime(updated_at) DESC
                """
            ).fetchall()
            result: list[dict[str, Any]] = []
            for session in sessions:
                item = dict(session)
                messages = connection.execute(
                    """
                    SELECT message_id, role, text, created_at
                    FROM admin_codex_messages
                    WHERE session_id = ?
                    ORDER BY message_id
                    """,
                    (item["session_id"],),
                ).fetchall()
                item["messages"] = [dict(message) for message in messages]
                result.append(item)
        return result

    def get_admin_codex_session(self, session_id: str) -> dict[str, Any] | None:
        return next(
            (
                session
                for session in self.list_admin_codex_sessions()
                if session["session_id"] == session_id
            ),
            None,
        )

    def add_admin_codex_message(self, session_id: str, role: str, text: str) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO admin_codex_messages(session_id, role, text)
                VALUES (?, ?, ?)
                """,
                (session_id, role, text),
            )
            connection.execute(
                """
                UPDATE admin_codex_sessions
                SET updated_at = CURRENT_TIMESTAMP
                WHERE session_id = ?
                """,
                (session_id,),
            )

    def update_admin_codex_session(
        self,
        session_id: str,
        *,
        status: str,
        external_thread_id: str | None = None,
        last_error: str | None = None,
        title: str | None = None,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE admin_codex_sessions
                SET status = ?,
                    external_thread_id = COALESCE(?, external_thread_id),
                    last_error = ?,
                    title = COALESCE(?, title),
                    updated_at = CURRENT_TIMESTAMP
                WHERE session_id = ?
                """,
                (status, external_thread_id, last_error, title, session_id),
            )

    def delete_admin_codex_session(self, session_id: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM admin_codex_sessions WHERE session_id = ?",
                (session_id,),
            )
        return cursor.rowcount == 1

    def close_agent_sessions_by_external_ids(self, external_ids: Iterable[str | None]) -> int:
        """Close every open session whose provider session id is in ``external_ids``."""
        ids = [value for value in dict.fromkeys(external_ids) if value]
        if not ids:
            return 0
        closed = 0
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT channel_id, thread_ts FROM agent_sessions "
                f"WHERE status != 'closed' AND external_session_id IN ({','.join('?' * len(ids))})",
                ids,
            ).fetchall()
        for channel_id, thread_ts in rows:
            closed += self.close_agent_session(channel_id, thread_ts)
        return closed

    def close_agent_session(self, channel_id: str, thread_ts: str) -> bool:
        """Permanently close a session while retaining its audit history."""
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE agent_sessions
                SET status = 'closed', last_error = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE channel_id = ? AND thread_ts = ?
                  AND status != 'closed'
                """,
                (channel_id, thread_ts),
            )
            connection.execute(
                """
                UPDATE agent_requests
                SET status = 'cancelled', updated_at = CURRENT_TIMESTAMP
                WHERE channel_id = ? AND thread_ts = ? AND status = 'queued'
                """,
                (channel_id, thread_ts),
            )
        return cursor.rowcount == 1

    def has_agent_thread(self, channel_id: str, thread_ts: str) -> bool:
        """Return whether a thread has a session or a queued/running agent request."""
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT 1
                FROM agent_sessions
                WHERE channel_id = ? AND thread_ts = ?
                UNION ALL
                SELECT 1
                FROM agent_requests
                WHERE channel_id = ? AND thread_ts = ?
                LIMIT 1
                """,
                (channel_id, thread_ts, channel_id, thread_ts),
            ).fetchone()
        return row is not None

    def claim_subscription_flow_incident(
        self,
        nature_key: str,
        components: set[str],
        alert_ts: str,
    ) -> bool:
        """Open or extend an incident; return true only when Claude should be launched."""
        return nature_key in self.claim_subscription_flow_incidents(
            [(nature_key, components)], alert_ts
        )

    def claim_subscription_flow_incidents(
        self,
        incidents: Sequence[tuple[str, set[str]]],
        alert_ts: str,
    ) -> set[str]:
        """Claim all new platform natures atomically for one combined investigation."""
        if any(not key or not components for key, components in incidents):
            raise ValueError("Subscription-flow incidents need a nature and components")
        claimed: set[str] = set()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for nature_key, components in incidents:
                row = connection.execute(
                    """
                    SELECT active, components_json
                    FROM subscription_flow_incidents
                    WHERE nature_key = ?
                    """,
                    (nature_key,),
                ).fetchone()
                if row is None:
                    component_alerts = {component: alert_ts for component in sorted(components)}
                    connection.execute(
                        """
                        INSERT INTO subscription_flow_incidents(
                            nature_key, active, components_json, first_alert_ts, last_alert_ts
                        ) VALUES (?, 1, ?, ?, ?)
                        """,
                        (nature_key, _json(component_alerts), alert_ts, alert_ts),
                    )
                    claimed.add(nature_key)
                    continue
                active, raw_components = bool(row[0]), row[1]
                decoded = json.loads(raw_components)
                existing = (
                    decoded
                    if isinstance(decoded, dict)
                    else {component: alert_ts for component in decoded}
                )
                merged = {**existing, **dict.fromkeys(sorted(components), alert_ts)}
                if active:
                    connection.execute(
                        """
                        UPDATE subscription_flow_incidents
                        SET components_json = ?, last_alert_ts = ?,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE nature_key = ?
                        """,
                        (_json(merged), alert_ts, nature_key),
                    )
                    continue
                connection.execute(
                    """
                    UPDATE subscription_flow_incidents
                    SET active = 1, components_json = ?, first_alert_ts = ?,
                        last_alert_ts = ?, resolved_at = NULL,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE nature_key = ?
                    """,
                    (
                        _json({component: alert_ts for component in sorted(components)}),
                        alert_ts,
                        alert_ts,
                        nature_key,
                    ),
                )
                claimed.add(nature_key)
        return claimed

    def claim_anomaly_analyses(
        self,
        keys: Sequence[tuple[str, str, str]],
        cooldown_hours: int = 24,
    ) -> set[tuple[str, str, str]]:
        """Reserve only anomaly dimensions not analysed within the cooldown."""
        claimed: set[tuple[str, str, str]] = set()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for key in dict.fromkeys(keys):
                row = connection.execute(
                    """
                    SELECT datetime(last_launched_at) > datetime('now', ?)
                    FROM anomaly_analysis_cooldowns
                    WHERE metric = ? AND platform = ? AND metric_type = ?
                    """,
                    (f"-{cooldown_hours} hours", *key),
                ).fetchone()
                if row is not None and bool(row[0]):
                    continue
                connection.execute(
                    """
                    INSERT INTO anomaly_analysis_cooldowns(
                        metric, platform, metric_type, last_launched_at
                    ) VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(metric, platform, metric_type) DO UPDATE SET
                        last_launched_at = CURRENT_TIMESTAMP
                    """,
                    key,
                )
                claimed.add(key)
        return claimed

    def close_subscription_flow_component(
        self,
        component: str,
        closure_alert_ts: str,
    ) -> int:
        """Apply a terminal component reply and resolve incidents with no affected flows left."""
        resolved = 0
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT nature_key, components_json
                FROM subscription_flow_incidents
                WHERE active = 1
                """
            ).fetchall()
            for nature_key, raw_components in rows:
                decoded = json.loads(raw_components)
                components = (
                    decoded
                    if isinstance(decoded, dict)
                    else {item: closure_alert_ts for item in decoded}
                )
                if component not in components:
                    continue
                if float(closure_alert_ts) < float(components[component]):
                    continue
                components.pop(component)
                if components:
                    connection.execute(
                        """
                        UPDATE subscription_flow_incidents
                        SET components_json = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE nature_key = ?
                        """,
                        (_json(components), nature_key),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE subscription_flow_incidents
                        SET active = 0, components_json = '{}',
                            resolved_at = CURRENT_TIMESTAMP,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE nature_key = ?
                        """,
                        (nature_key,),
                    )
                    resolved += 1
        return resolved

    def create_agent_session(
        self,
        channel_id: str,
        thread_ts: str,
        provider: str,
        model: str,
        external_session_id: str | None = None,
        agent_name: str | None = None,
    ) -> AgentSession:
        """Create a durable agent session before its first CLI turn."""
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO agent_sessions(
                    channel_id, thread_ts, provider, model, external_session_id,
                    last_activity_at, agent_name
                ) VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?)
                """,
                (channel_id, thread_ts, provider, model, external_session_id, agent_name),
            )
        session = self.get_agent_session(channel_id, thread_ts)
        if session is None:
            raise RuntimeError("Agent session was not persisted")
        return session

    def start_agent_turn(self, channel_id: str, thread_ts: str) -> None:
        """Mark a session busy before starting a CLI process."""
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE agent_sessions
                SET status = 'running', last_error = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE channel_id = ? AND thread_ts = ?
                """,
                (channel_id, thread_ts),
            )

    def set_agent_external_session_id(
        self,
        channel_id: str,
        thread_ts: str,
        external_session_id: str,
    ) -> None:
        """Persist a provider session ID as soon as the provider allocates it."""
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE agent_sessions
                SET external_session_id = ?, updated_at = CURRENT_TIMESTAMP
                WHERE channel_id = ? AND thread_ts = ?
                """,
                (external_session_id, channel_id, thread_ts),
            )

    def finish_agent_turn(
        self,
        channel_id: str,
        thread_ts: str,
        external_session_id: str,
    ) -> None:
        """Persist a successful CLI turn and its resumable session ID."""
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE agent_sessions
                SET external_session_id = ?, status = 'idle',
                    turn_count = turn_count + 1,
                    last_activity_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE channel_id = ? AND thread_ts = ?
                """,
                (external_session_id, channel_id, thread_ts),
            )

    def fail_agent_turn(
        self,
        channel_id: str,
        thread_ts: str,
        error: str,
    ) -> None:
        """Persist a failed turn without discarding resumable session state."""
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE agent_sessions
                SET status = 'failed', last_error = ?, updated_at = CURRENT_TIMESTAMP
                WHERE channel_id = ? AND thread_ts = ?
                """,
                (error[:4_000], channel_id, thread_ts),
            )

    def cancel_agent_turn(self, channel_id: str, thread_ts: str) -> None:
        """Record a user-requested cancellation without losing session identity."""
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE agent_sessions
                SET status = 'cancelled', last_error = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE channel_id = ? AND thread_ts = ?
                """,
                (channel_id, thread_ts),
            )

    def recover_interrupted_agent_work(self) -> int:
        """Mark nonterminal work left by a previous process as cancelled."""
        with self._connect() as connection:
            sessions = connection.execute(
                """
                UPDATE agent_sessions
                SET status = 'cancelled', last_error = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE status = 'running'
                """
            ).rowcount
            connection.execute(
                """
                UPDATE agent_requests
                SET status = 'cancelled', updated_at = CURRENT_TIMESTAMP
                WHERE status = 'queued'
                """
            )
        return sessions

    def claim_agent_request(self, channel_id: str, message_ts: str, thread_ts: str) -> bool:
        """Deduplicate Slack retries before they can launch a paid agent turn."""
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO agent_requests(channel_id, message_ts, thread_ts)
                VALUES (?, ?, ?)
                """,
                (channel_id, message_ts, thread_ts),
            )
        return cursor.rowcount == 1

    def prepare_agent_request(
        self,
        channel_id: str,
        message_ts: str,
        thread_ts: str,
        inactivity_hours: int = 24,
    ) -> str:
        """Claim a request and permanently expire an inactive thread session."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                """
                SELECT 1 FROM agent_requests
                WHERE channel_id = ? AND message_ts = ?
                """,
                (channel_id, message_ts),
            ).fetchone():
                return "duplicate"
            session = connection.execute(
                """
                SELECT status,
                       COALESCE(last_activity_at, updated_at)
                FROM agent_sessions
                WHERE channel_id = ? AND thread_ts = ?
                """,
                (channel_id, thread_ts),
            ).fetchone()
            if session is not None:
                status, last_activity_at = session
                terminal = status in {"expired", "closed"}
                expired = (
                    terminal
                    or connection.execute(
                        """
                    SELECT datetime(?) <= datetime('now', ?)
                    """,
                        (last_activity_at, f"-{inactivity_hours} hours"),
                    ).fetchone()[0]
                )
                if expired:
                    if not terminal:
                        connection.execute(
                            """
                            UPDATE agent_sessions
                            SET status = 'expired', updated_at = CURRENT_TIMESTAMP
                            WHERE channel_id = ? AND thread_ts = ?
                            """,
                            (channel_id, thread_ts),
                        )
                    connection.execute(
                        """
                        INSERT INTO agent_requests(
                            channel_id, message_ts, thread_ts, status
                        ) VALUES (?, ?, ?, 'expired')
                        """,
                        (channel_id, message_ts, thread_ts),
                    )
                    return "expired"
                connection.execute(
                    """
                    UPDATE agent_sessions
                    SET last_activity_at = CURRENT_TIMESTAMP
                    WHERE channel_id = ? AND thread_ts = ?
                    """,
                    (channel_id, thread_ts),
                )
            connection.execute(
                """
                INSERT INTO agent_requests(channel_id, message_ts, thread_ts)
                VALUES (?, ?, ?)
                """,
                (channel_id, message_ts, thread_ts),
            )
        return "claimed"

    def finish_agent_request(self, channel_id: str, message_ts: str, status: str) -> None:
        """Record the terminal state of a Slack agent request."""
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE agent_requests
                SET status = ?, updated_at = CURRENT_TIMESTAMP
                WHERE channel_id = ? AND message_ts = ?
                """,
                (status, channel_id, message_ts),
            )

    def save_durable_agent_run(
        self,
        channel_id: str,
        message_ts: str,
        thread_ts: str,
        prompt: str,
        options: Mapping[str, object],
    ) -> None:
        """Persist an automated turn so a service restart can resume it."""
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO durable_agent_runs(
                    channel_id, message_ts, thread_ts, prompt, options_json
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(channel_id, message_ts) DO UPDATE SET
                    thread_ts = excluded.thread_ts,
                    prompt = excluded.prompt,
                    options_json = excluded.options_json,
                    status = 'queued',
                    updated_at = CURRENT_TIMESTAMP
                """,
                (channel_id, message_ts, thread_ts, prompt, json.dumps(options)),
            )

    def set_durable_agent_run_status(
        self, channel_id: str, message_ts: str, status: str
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE durable_agent_runs
                SET status = ?, updated_at = CURRENT_TIMESTAMP
                WHERE channel_id = ? AND message_ts = ?
                """,
                (status, channel_id, message_ts),
            )

    def find_recent_completed_analysis(
        self,
        channel_id: str,
        reuse_key: str,
        days: int = 5,
        *,
        identities: Iterable[str] | None = None,
        exclude_thread_ts: str | None = None,
    ) -> str | None:
        """Return the newest recent completed automated thread that covers this alert.

        A completed run in the same channel within ``days`` days (and outside
        ``exclude_thread_ts``) matches when its stored ``reuse_identities`` contain every
        current identity, or when its stored ``reuse_key`` equals ``reuse_key`` exactly (runs
        stored before identities were persisted). An empty ``identities`` means not given.
        """
        current = frozenset(identities) if identities is not None else frozenset()
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT thread_ts, options_json
                FROM durable_agent_runs
                WHERE channel_id = ?
                  AND status = 'completed'
                  AND datetime(updated_at) >= datetime('now', ?)
                ORDER BY datetime(updated_at) DESC
                """,
                (channel_id, f"-{days} days"),
            ).fetchall()
        for thread_ts, options_json in rows:
            if exclude_thread_ts is not None and str(thread_ts) == exclude_thread_ts:
                continue
            options = _load_reuse_options(options_json)
            if options.get("reuse_key") == reuse_key:
                return str(thread_ts)
            if current:
                stored = _stored_reuse_identities(options)
                if stored and current <= stored:
                    return str(thread_ts)
        return None

    def thread_has_reused_analysis(self, channel_id: str, thread_ts: str) -> bool:
        """Whether Sloperator answered this thread with an automatic reuse-link reply."""
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT 1
                FROM agent_requests
                WHERE channel_id = ? AND thread_ts = ? AND status = 'reused'
                LIMIT 1
                """,
                (channel_id, thread_ts),
            ).fetchone()
        return row is not None

    def list_interrupted_durable_agent_runs(self) -> list[dict[str, object]]:
        """Return durable turns that did not reach a terminal result."""
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT channel_id, message_ts, thread_ts, prompt, options_json
                FROM durable_agent_runs
                WHERE status IN ('queued', 'running', 'interrupted')
                ORDER BY created_at
                """
            ).fetchall()
        return [
            {
                "channel_id": row[0],
                "message_ts": row[1],
                "thread_ts": row[2],
                "prompt": row[3],
                "options": json.loads(row[4]),
            }
            for row in rows
        ]

    def list_interrupted_scheduled_agent_runs(
        self, job_name: str | None = None
    ) -> list[dict[str, object]]:
        """Return headless cron turns interrupted before producing a result.

        After `begin_recovery_epoch`, only runs created by an earlier process count: a run this
        process started is live, whatever its status.
        """
        epoch = self._recovery_epoch
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT run_id, job_name, provider, model, external_session_id, prompt,
                       status, result_text, created_at
                FROM scheduled_agent_runs
                WHERE status IN ('running', 'interrupted', 'recovered')
                  AND (? IS NULL OR job_name = ?)
                  AND (? IS NULL OR datetime(created_at) <= datetime(?))
                ORDER BY created_at
                """,
                (job_name, job_name, epoch, epoch),
            ).fetchall()
        return [
            {
                "run_id": row[0],
                "job_name": row[1],
                "provider": row[2],
                "model": row[3],
                "external_session_id": row[4],
                "prompt": row[5],
                "status": row[6],
                "result_text": row[7],
                "created_at": row[8],
            }
            for row in rows
        ]

    def has_scheduled_agent_run_with_prompt_marker(
        self,
        job_name: str,
        marker: str,
    ) -> bool:
        """Return whether a workflow handoff already created its downstream run."""
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT 1
                FROM scheduled_agent_runs
                WHERE job_name = ? AND instr(prompt, ?) > 0
                LIMIT 1
                """,
                (job_name, marker),
            ).fetchone()
        return row is not None

    def channel_map(self) -> list[tuple[str, str | None, str, bool]]:
        """Return channel identifiers and membership without message content."""
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT channel_id, name, kind, is_member
                FROM channels
                ORDER BY is_member DESC, kind, name
                """
            ).fetchall()
        return [(row[0], row[1], row[2], bool(row[3])) for row in rows]


def _load_reuse_options(options_json: object) -> dict[str, object]:
    """Parse a stored run's options; malformed data counts as no options."""
    if not isinstance(options_json, str):
        return {}
    try:
        options = json.loads(options_json)
    except ValueError:
        return {}
    return options if isinstance(options, dict) else {}


def _stored_reuse_identities(options: Mapping[str, object]) -> frozenset[str]:
    """Return the stored identity set, or an empty set when missing or malformed."""
    value = options.get("reuse_identities")
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return frozenset()
    return frozenset(value)
