"""Unit tests of the agent cost trend report helpers (schedule, weeks, number formats)."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from sloperator import agent_cost_trend as report

NIC = ZoneInfo("Asia/Nicosia")


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (dt.datetime(2026, 11, 27, 12, tzinfo=dt.UTC), dt.datetime(2026, 11, 30, 10, tzinfo=NIC)),
        (dt.datetime(2026, 11, 30, 8, tzinfo=dt.UTC), dt.datetime(2026, 12, 7, 10, tzinfo=NIC)),
        (dt.datetime(2026, 11, 30, 9, tzinfo=NIC), dt.datetime(2026, 11, 30, 10, tzinfo=NIC)),
        (dt.datetime(2027, 3, 26, 12, tzinfo=dt.UTC), dt.datetime(2027, 3, 29, 10, tzinfo=NIC)),
    ],
)
def test_next_run_at_is_the_next_monday_ten_nicosia(
    now: dt.datetime, expected: dt.datetime
) -> None:
    assert report.next_run_at(now) == expected


def test_weeks_follow_the_slot_not_the_run_time() -> None:
    slot = dt.datetime(2027, 3, 29, 10, tzinfo=NIC)  # first Monday after the DST start
    current, previous = report.weeks_for_slot(slot)
    assert current.label() == f"2027-03-22{report.EN_DASH}2027-03-28"
    assert previous.label() == f"2027-03-15{report.EN_DASH}2027-03-21"
    assert current.end == dt.datetime(2027, 3, 29, tzinfo=NIC)
    assert current.end.astimezone(dt.UTC) == dt.datetime(2027, 3, 28, 21, tzinfo=dt.UTC)
    assert current.start.astimezone(dt.UTC) == dt.datetime(2027, 3, 21, 22, tzinfo=dt.UTC)


def test_number_formats_round_half_up() -> None:
    assert report.format_cents(Decimal("0.125")) == "$0.13"
    assert report.format_dollars(Decimal("2.5")) == "$3"
    assert report.format_dollars(Decimal("0")) == "$0"
    assert report.format_percent(Decimal("22")) == "+22.00%"
    assert report.format_percent(Decimal("-3.1")) == "-3.10%"
    assert report.format_percent(Decimal("-0.001")) == "+0.00%"
    assert report.format_percent(None) == report.DASH


def test_highlight_needs_more_than_twenty_percent_and_three_sessions() -> None:
    def week(sessions: int, per_session: str) -> report.AgentWeek:
        return report.AgentWeek(sessions, Decimal(per_session) * sessions)

    assert not report.highlighted(week(3, "3.00"), week(3, "2.50"))  # exactly +20%
    assert report.highlighted(week(3, "1.2001"), week(3, "1.00"))
    assert not report.highlighted(week(2, "2.00"), week(3, "1.00"))
    assert not report.highlighted(week(3, "2.00"), None)
    assert report.change_percent(week(1, "1.00"), week(1, "0")) is None
