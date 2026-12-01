"""Recognise failures only the task's DRI can fix and remember the last one per task.

The agents of the Jira-driven experiment automations tag such a failure reason with ``[DRI]``
(see ``DRI_FAILURE_RULE``). The shared failure path removes the tag before the Slack post and
keeps the last DRI-caused failure of every task in a small JSON file next to the database, so
the second one in a row within ``STREAK_WINDOW`` can block the task instead of releasing it.

State file layout (``dri_failure_streaks.json``)::

    {"UMN-11776": {"failed_at": "2026-12-01T06:00:00+00:00", "reason": "..."}}
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger(__name__)

STATE_FILE_NAME = "dri_failure_streaks.json"
# A recorded failure older than this no longer counts towards a block.
STREAK_WINDOW = dt.timedelta(days=7)
FAILURE_PREFIXES = (
    "Experiment design automation failed:",
    "Experiment analytics automation failed:",
    "Experiment finalisation failed:",
    "Experiment finalization failed:",
)

DRI_FAILURE_RULE = """\
DRI-CAUSED FAILURES (STRICT):
- When the failure can be fixed only by the task's DRI or the epic owner, the reason must start
  with `[DRI]`. Put the tag right after `<failure prefix> <TASK-KEY>: `, or right after the failure
  prefix when the line has no task key, for example
  `<failure prefix> UMN-123: [DRI] hand-written sections occupy the write zone of the page`.
- This covers content or setup they own: hand-written sections occupying the write zone, missing
  or contradictory experiment setup, missing links or pages, and wrong Jira structure.
- Never tag unavailable services, timeouts, tool or permission errors, or your own mistakes.
"""

# The tag counts only on the first line, right after a known prefix and an optional `UMN-n:`.
_PREFIX_PATTERN = "|".join(re.escape(prefix) for prefix in FAILURE_PREFIXES)
DRI_TAG_RE = re.compile(
    rf"^(?P<head>(?:{_PREFIX_PATTERN})[ \t]*(?:UMN-\d+:[ \t]*)?)(?i:\[dri\])[ \t]*"
)


@dataclass(frozen=True, slots=True)
class DriFailure:
    """A failure message with the tag removed and the bare reason."""

    text: str
    reason: str


@dataclass(frozen=True, slots=True)
class RecordedFailure:
    failed_at: dt.datetime
    reason: str


def parse_dri_failure(message: str) -> DriFailure | None:
    """Return the untagged message and bare reason when the message is DRI-caused."""
    match = DRI_TAG_RE.match(message)
    if match is None:
        return None
    rest = message[match.end() :]
    return DriFailure(text=match.group("head") + rest, reason=rest.strip())


def state_path(database_path: Path) -> Path:
    return database_path.parent / STATE_FILE_NAME


def _counts(failure: RecordedFailure, now: dt.datetime) -> bool:
    return now - failure.failed_at < STREAK_WINDOW


def _entry(value: Any) -> RecordedFailure | None:
    if not isinstance(value, dict):
        return None
    failed_at, reason = value.get("failed_at"), value.get("reason")
    if not isinstance(failed_at, str) or not isinstance(reason, str):
        return None
    try:
        moment = dt.datetime.fromisoformat(failed_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return RecordedFailure(moment.astimezone(dt.UTC), reason)


def _load(path: Path) -> dict[str, RecordedFailure]:
    """Read the records; a missing, unreadable or invalid file counts as empty."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as error:
        LOGGER.warning("Could not read %s, treating it as empty: %s", path, error)
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        LOGGER.warning("%s is not valid JSON, treating it as empty", path)
        return {}
    if not isinstance(data, dict):
        LOGGER.warning("%s does not hold an object, treating it as empty", path)
        return {}
    records = {}
    for key, value in data.items():
        entry = _entry(value)
        if isinstance(key, str) and entry is not None:
            records[key] = entry
    return records


def _save(path: Path, records: dict[str, RecordedFailure], now: dt.datetime) -> None:
    """Write atomically and drop expired records; a write failure is logged, never raised."""
    data = {
        key: {"failed_at": record.failed_at.isoformat(), "reason": record.reason}
        for key, record in sorted(records.items())
        if _counts(record, now)
    }
    temporary: str | None = None
    try:
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    except OSError as error:
        LOGGER.warning("Could not write the DRI failure record %s: %s", path, error)
    finally:
        if temporary is not None:
            with suppress(OSError):
                os.unlink(temporary)


def previous_failure(path: Path, task_key: str, now: dt.datetime) -> RecordedFailure | None:
    """The task's last DRI-caused failure, if it still counts (under STREAK_WINDOW old)."""
    record = _load(path).get(task_key)
    return record if record is not None and _counts(record, now) else None


def record_failure(path: Path, task_key: str, reason: str, now: dt.datetime) -> None:
    """Make this failure the task's last DRI-caused failure."""
    records = _load(path)
    records[task_key] = RecordedFailure(now.astimezone(dt.UTC), reason)
    _save(path, records, now)


def forget_failure(path: Path, task_key: str, now: dt.datetime) -> None:
    """Remove the task's record after the task was blocked."""
    records = _load(path)
    records.pop(task_key, None)
    _save(path, records, now)


def block_comment(previous: RecordedFailure, current_reason: str) -> str:
    """English Jira comment that explains the block and how to resume."""
    previous_at = previous.failed_at.strftime("%Y-%m-%d %H:%M UTC")
    return (
        "Blocked: the automation failed twice in a row, and only the DRI can fix the cause.\n\n"
        f"- Previous failure ({previous_at}): {previous.reason}\n"
        f"- Current failure: {current_reason}\n\n"
        "Fix the cause now. Then move the task to Backlog → To Do. "
        'Do not use "Unblocked": the automation never picks up In Progress tasks.\n'
    )
