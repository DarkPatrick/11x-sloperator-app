from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from sloperator.dri_failure_streak import (
    STATE_FILE_NAME,
    RecordedFailure,
    forget_failure,
    parse_dri_failure,
    previous_failure,
    record_failure,
    state_path,
)

NOW = dt.datetime(2026, 12, 1, 6, 0, tzinfo=dt.UTC)


@pytest.mark.parametrize(
    "message",
    [
        "Experiment design automation failed: UMN-1: busy [DRI]",
        "[DRI] Experiment design automation failed: busy",
        "Some other job failed: [DRI] busy",
        "Experiment design automation failed: UMN-1:\n[DRI] busy",
        "Experiment design automation failed: UMN-1 [DRI] busy",
    ],
)
def test_ignores_misplaced_tags(message: str) -> None:
    assert parse_dri_failure(message) is None


def test_record_counts_for_under_seven_days_and_expires_on_write(tmp_path: Path) -> None:
    path = state_path(tmp_path / "db.sqlite3")
    assert path.name == STATE_FILE_NAME
    record_failure(path, "UMN-1", "old", NOW - dt.timedelta(days=7))
    record_failure(path, "UMN-2", "recent", NOW - dt.timedelta(days=6, hours=23))
    assert previous_failure(path, "UMN-1", NOW) is None
    assert previous_failure(path, "UMN-2", NOW) == RecordedFailure(
        NOW - dt.timedelta(days=6, hours=23), "recent"
    )
    record_failure(path, "UMN-3", "new", NOW)
    assert set(json.loads(path.read_text(encoding="utf-8"))) == {"UMN-2", "UMN-3"}
    forget_failure(path, "UMN-2", NOW)
    assert set(json.loads(path.read_text(encoding="utf-8"))) == {"UMN-3"}


@pytest.mark.parametrize("content", ["", "[]", "{not json", '{"UMN-1": "bad"}'])
def test_bad_content_counts_as_empty(tmp_path: Path, content: str) -> None:
    path = tmp_path / STATE_FILE_NAME
    path.write_text(content, encoding="utf-8")
    assert previous_failure(path, "UMN-1", NOW) is None
    record_failure(path, "UMN-1", "reason", NOW)
    assert previous_failure(path, "UMN-1", NOW) == RecordedFailure(NOW, "reason")
