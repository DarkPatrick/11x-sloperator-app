"""Acceptance tests for the 2026-12-21 finalizer incident fix.

Covers the transient ClickHouse classes (broken HTTP read, distributed DDL timeout), the retry
flow that follows from them, and the empty-segment rule in the selection and forecast prompts.
"""

from __future__ import annotations

import datetime as dt
import importlib
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

_MODULE = "sloperator.experiment_finalizer"

fin = importlib.import_module(_MODULE)
HeadlessAgentRun = importlib.import_module("sloperator.agents").HeadlessAgentRun
Settings = importlib.import_module("sloperator.config").Settings


@pytest.fixture(autouse=True)
def _no_live_confluence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CONFLUENCE_PERSONAL_TOKEN", raising=False)
    monkeypatch.delenv("CONFLUENCE_TOKEN", raising=False)


def _collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


# --- incident texts (spec, acceptance criteria 1 and 2) --------------------------------------

LINE_8195 = (
    "Experiment finalisation failed: calculation for experiment 8195 failed: "
    "clickhouse_connect.driver.exceptions.OperationalError: ('Connection broken: "
    "IncompleteRead(444 bytes read)', IncompleteRead(444 bytes read))"
)
LINE_CH_BROKEN = (
    "Experiment finalisation failed: ClickHouse calculation failed: Connection broken: "
    "IncompleteRead(444 bytes read)"
)
LINE_8303 = (
    "Experiment finalisation failed: experiment 8303 calculation failed: Code: 159. "
    "DB::Exception: Distributed DDL task /service/clickhouse/task_queue/ddl/query-0001 is not "
    "finished on 2 of 2 hosts ... longer than distributed_ddl_task_timeout. (TIMEOUT_EXCEEDED)"
)
LINE_8303_NO_CH = LINE_8303.replace("/service/clickhouse/", "/x/")
PREFIX_UK = "Experiment finalisation failed:"
PREFIX_US = "Experiment finalization failed:"

TRANSIENT_LINES = {
    "8195": LINE_8195,
    "ch_broken_read": LINE_CH_BROKEN,
    "8303": LINE_8303,
    "8303_no_clickhouse_word": LINE_8303_NO_CH,
    "8195_us_prefix": LINE_8195.replace(PREFIX_UK, PREFIX_US),
    "8303_us_prefix": LINE_8303.replace(PREFIX_UK, PREFIX_US),
    "8303_no_ch_us_prefix": LINE_8303_NO_CH.replace(PREFIX_UK, PREFIX_US),
}

NON_TRANSIENT_LINES = {
    "confluence_broken_read": (
        "Experiment finalisation failed: Confluence update failed: Connection broken: "
        "IncompleteRead(12 bytes read)"
    ),
    "jira_incomplete_read": (
        "Experiment finalisation failed: Jira search failed: IncompleteRead(5 bytes read)"
    ),
    "plain_query_timeout": (
        "Experiment finalisation failed: ClickHouse query failed: Code: 159. DB::Exception: "
        "Timeout exceeded (TIMEOUT_EXCEEDED)"
    ),
    "8195_without_prefix": LINE_8195.removeprefix(PREFIX_UK).strip(),
    "8303_without_prefix": LINE_8303.removeprefix(PREFIX_UK).strip(),
    "no_op": "No eligible experiment was found for calculation today.",
}


# --- criterion 1 -----------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(TRANSIENT_LINES))
def test_ac1_incident_lines_are_transient(name: str) -> None:
    assert fin.is_transient_clickhouse_failure(TRANSIENT_LINES[name]) is True, name


# --- criterion 2 -----------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(NON_TRANSIENT_LINES))
def test_ac2_non_clickhouse_or_non_failure_lines_are_not_transient(name: str) -> None:
    assert fin.is_transient_clickhouse_failure(NON_TRANSIENT_LINES[name]) is False, name


# --- edge cases of the classifier (E1-E6) ----------------------------------------------------

EDGE_TRANSIENT = {
    # Lower/upper case of the markers: matching is case-insensitive.
    "lowercase_markers": (
        "Experiment finalization failed: clickhouse read failed: connection broken: "
        "incompleteread(0 bytes read, 512 more expected)"
    ),
    # DB::Exception is ClickHouse evidence on its own.
    "db_exception_evidence": (
        "Experiment finalisation failed: stats read failed: DB::Exception: Connection broken: "
        "IncompleteRead(10 bytes read)"
    ),
    # A multi-line failure (quoted traceback) still carries the markers.
    "multiline_traceback": (
        "Experiment finalisation failed: calculation of experiment 8195 failed\n"
        "Traceback (most recent call last):\n"
        "  urllib3.exceptions.ProtocolError: ('Connection broken: IncompleteRead(444 bytes "
        "read)')\n"
        "clickhouse_connect.driver.exceptions.OperationalError: Error executing HTTP request"
    ),
    # DDL task timeout named only by the setting name.
    "ddl_task_setting_only": (
        "Experiment finalisation failed: Distributed DDL task /x/query-0007 is not finished on "
        "1 of 2 hosts; it ran longer than distributed_ddl_task_timeout"
    ),
    # Newer ClickHouse wording of the DDL timeout, no "Distributed DDL task" phrase (ruling R1).
    "ddl_watching_task_wording": (
        "Experiment finalisation failed: experiment 8303 calculation failed: Code: 159. "
        "DB::Exception: Watching task /x/task_queue/ddl/query-0000001234 is executing longer "
        "than distributed_ddl_task_timeout (=180) seconds. There are 2 unfinished hosts "
        "(0 of them are currently executing the task), they are probably offline. "
        "(TIMEOUT_EXCEEDED)"
    ),
    # DDL task with only the error code.
    "ddl_task_code_only": (
        "Experiment finalisation failed: Code: 159. Distributed DDL task /x/query-0008 is not "
        "finished on 2 of 2 hosts"
    ),
}

EDGE_NON_TRANSIENT = {
    # A plain query timeout that mentions a Distributed *table* is not a DDL task timeout.
    "distributed_table_query_timeout": (
        "Experiment finalisation failed: ClickHouse query failed: Code: 159. DB::Exception: "
        "Timeout exceeded: elapsed 300 seconds, maximum: 300, while reading from Distributed "
        "table ug.events_distributed (TIMEOUT_EXCEEDED)"
    ),
    # Slack upload with a broken read and no ClickHouse evidence.
    "slack_broken_read": (
        "Experiment finalisation failed: Slack file upload failed: ProtocolError('Connection "
        "broken: IncompleteRead(0 bytes read)')"
    ),
    # A distributed DDL timeout text that is not a finalization failure line.
    "ddl_timeout_without_prefix": (
        "Calculation failed: Code: 159. DB::Exception: Distributed DDL task /x/q is not finished "
        "(TIMEOUT_EXCEEDED)"
    ),
    "empty": "",
    "prefix_only": "Experiment finalisation failed:",
}


@pytest.mark.parametrize("name", sorted(EDGE_TRANSIENT))
def test_e1_edge_lines_are_transient(name: str) -> None:
    assert fin.is_transient_clickhouse_failure(EDGE_TRANSIENT[name]) is True, name


@pytest.mark.parametrize("name", sorted(EDGE_NON_TRANSIENT))
def test_e2_edge_lines_are_not_transient(name: str) -> None:
    assert fin.is_transient_clickhouse_failure(EDGE_NON_TRANSIENT[name]) is False, name


# --- criterion 4: retry in the same session ---------------------------------------------------

PAGE_URL = "https://alice.mu.se/pages/viewpage.action?pageId=838613487"
STARTED_8303 = f"FINALIZATION_STARTED: 8303 | {PAGE_URL} | Iteration 2 | UMN-14000"
PREPARED_8303 = f"FINALIZATION_PREPARED: 8303 | {PAGE_URL} | Iteration 2"
NOTIFICATION_8303 = (
    "[Project](https://alice.example/project) \u2014 experiment "
    "[8303](https://www.ultimate-guitar.com/components/ab/experiment/view?id=8303), "
    "Iteration 2. Results calculated and published.\n\n"
    "\u2022 Conclusion\n"
)


@pytest.mark.parametrize("line", [LINE_8195, LINE_8303], ids=["8195", "8303"])
async def test_ac4_turn_retries_incident_failure_in_same_session(
    monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr(f"{_MODULE}.asyncio.sleep", sleep)
    failure = HeadlessAgentRun("claude", "opus", "reviewer-session", line)
    success = HeadlessAgentRun("claude", "opus", "reviewer-session", STARTED_8303)
    agent = SimpleNamespace(execute_once=AsyncMock(side_effect=[failure, success]))

    result = await fin.execute_finalizer_turn(
        agent,
        fin.START_PROMPT,
        7_200,
        job_name="experiment-finalizer-reviewer",
        accept_result=lambda _: True,
    )

    assert result == success
    assert agent.execute_once.await_count == 2
    sleep.assert_awaited_once_with(30)
    retry_call = agent.execute_once.await_args_list[1]
    assert retry_call.kwargs["existing_session_id"] == "reviewer-session"
    assert retry_call.args[0].startswith(fin.TRANSIENT_CLICKHOUSE_RETRY_PROMPT)
    assert line in retry_call.args[0]


async def test_e3_all_retries_fail_returns_last_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr(f"{_MODULE}.asyncio.sleep", sleep)
    runs = [
        HeadlessAgentRun("claude", "opus", "reviewer-session", line)
        for line in (LINE_8195, LINE_8303, LINE_8195, LINE_8303_NO_CH)
    ]
    agent = SimpleNamespace(execute_once=AsyncMock(side_effect=runs))

    result = await fin.execute_finalizer_turn(
        agent,
        fin.START_PROMPT,
        7_200,
        job_name="experiment-finalizer-reviewer",
        accept_result=lambda _: True,
    )

    assert result == runs[-1]
    assert agent.execute_once.await_count == 4
    assert [call.args[0] for call in sleep.await_args_list] == [30, 90, 180]


async def test_e4_non_clickhouse_broken_read_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr(f"{_MODULE}.asyncio.sleep", sleep)
    failure = HeadlessAgentRun(
        "claude", "opus", "reviewer-session", NON_TRANSIENT_LINES["confluence_broken_read"]
    )
    agent = SimpleNamespace(execute_once=AsyncMock(return_value=failure))

    result = await fin.execute_finalizer_turn(
        agent,
        fin.START_PROMPT,
        7_200,
        job_name="experiment-finalizer-reviewer",
        accept_result=lambda _: True,
    )

    assert result == failure
    assert agent.execute_once.await_count == 1
    sleep.assert_not_awaited()


# --- criterion 5: run_once continues with the retried candidate ------------------------------


def _settings() -> Any:
    return Settings(
        slack_user_id="UOWNER",
        bot_token="xoxb-test",
        app_token="xapp-test",
        experiment_finalizer_channel="CFINAL",
    )


def _client() -> SimpleNamespace:
    return SimpleNamespace(
        conversations_history=AsyncMock(
            return_value={"messages": [], "response_metadata": {"next_cursor": ""}}
        ),
        chat_postMessage=AsyncMock(return_value={"channel": "CFINAL", "ts": "100.1"}),
    )


async def test_ac5_run_once_prepares_8303_after_retried_ddl_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr(f"{_MODULE}.asyncio.sleep", sleep)
    monkeypatch.setattr(
        f"{_MODULE}.validate_started_page", AsyncMock(return_value="838613487")
    )
    client = _client()
    agent = SimpleNamespace(
        execute_once=AsyncMock(
            side_effect=[
                HeadlessAgentRun("claude", "opus", "reviewer-session", LINE_8303),
                HeadlessAgentRun("claude", "opus", "reviewer-session", STARTED_8303),
                HeadlessAgentRun("claude", "opus", "worker-session", PREPARED_8303),
                HeadlessAgentRun("claude", "opus", "reviewer-session", NOTIFICATION_8303),
            ]
        ),
        attach_session=AsyncMock(),
    )

    await fin.run_once(client, agent, _settings())

    calls = agent.execute_once.await_args_list
    assert len(calls) >= 3
    # Second call is the in-session retry of the start pass, not a new start pass.
    assert calls[1].args[0].startswith(fin.TRANSIENT_CLICKHOUSE_RETRY_PROMPT)
    assert calls[1].kwargs["existing_session_id"] == "reviewer-session"
    # Third call is the preparation of 8303.
    assert calls[2].args[0].startswith(fin.FINALIZATION_PROMPT)
    assert "8303" in calls[2].args[0]
    for call in calls:
        assert "EXCLUDED IN THIS RUN" not in call.args[0]
    for post in client.chat_postMessage.await_args_list:
        assert "finalisation failed" not in str(post.kwargs).lower()
        assert "TIMEOUT_EXCEEDED" not in str(post.kwargs)


# --- criterion 6: constants -------------------------------------------------------------------


def test_ac6_empty_segment_member_limit_is_int_100() -> None:
    limit = getattr(fin, "EMPTY_SEGMENT_MEMBER_LIMIT", None)
    assert type(limit) is int
    assert limit == 100


def test_ac6_existing_thresholds_and_delays_unchanged() -> None:
    assert fin.PENDING_TRIALS_SMALL_COUNT_LIMIT == 10
    assert tuple(fin.TRANSIENT_CLICKHOUSE_RETRY_DELAYS) == (30, 90, 180)


# --- criteria 7 and 8: the empty-segment rule text --------------------------------------------

RULE_NAME = "empty-segment rule"
THRESHOLD_PHRASE = "fewer than 100 members"
F1_GUARD = "no calculation of that experiment is queued or running"
F4_FORECAST = "latest successful calculation of any date"
_TOP_RULE = re.compile(r"(?m)^\d+\. ")


def _top_rule_spans(text: str) -> list[tuple[int, int]]:
    starts = [match.start() for match in _TOP_RULE.finditer(text)]
    return [(start, end) for start, end in zip(starts, [*starts[1:], len(text)], strict=True)]


def _rule_paragraph() -> str:
    """Collapsed text of the empty-segment rule definition.

    From the last mention of the rule name before the threshold phrase to the end of the
    top-level numbered selection rule that holds it.
    """
    rules = _collapse(fin.SELECTION_RULES)
    raw = fin.SELECTION_RULES
    collapsed_spans = [_collapse(raw[start:end]) for start, end in _top_rule_spans(raw)]
    holder = next((span for span in collapsed_spans if THRESHOLD_PHRASE in span), "")
    assert holder, f"no selection rule contains {THRESHOLD_PHRASE!r}"
    assert holder in rules
    cut = holder.find(THRESHOLD_PHRASE)
    name_at = holder.lower().rfind(RULE_NAME, 0, cut)
    assert name_at >= 0, "the threshold is not inside the named empty-segment rule"
    return holder[name_at:]


def _rule_9() -> str:
    raw = fin.SELECTION_RULES
    for start, end in _top_rule_spans(raw):
        if raw[start:].startswith("9. "):
            return _collapse(raw[start:end])
    raise AssertionError("SELECTION_RULES has no rule 9")


def test_ac7_selection_rules_define_the_empty_segment_rule() -> None:
    rules = _collapse(fin.SELECTION_RULES)
    assert RULE_NAME in rules.lower()
    assert THRESHOLD_PHRASE in rules
    paragraph = _rule_paragraph()
    assert F1_GUARD in paragraph
    lowered = paragraph.lower()
    for anchor in ("successful", "same client", "every segment of a client", "variation"):
        assert anchor in lowered, anchor


def test_ac7_rule_needs_a_fresh_calculation_for_selection() -> None:
    paragraph = _rule_paragraph().lower()
    assert "current calendar date" in paragraph
    assert "successful" in paragraph


def test_ac8_rule_9_and_forecast_policies_name_the_rule() -> None:
    assert RULE_NAME in _rule_9().lower()
    assert RULE_NAME in _collapse(fin.MATURITY_FORECAST_POLICY).lower()
    assert RULE_NAME in _collapse(fin.UPCOMING_QUEUE_FORECAST_POLICY).lower()


def test_ac8_prompts_embed_the_full_rule_text() -> None:
    paragraph = _rule_paragraph()
    sweep = fin.overdue_sweep_prompt(dt.date(2026, 12, 21))
    for name, text in (
        ("START_PROMPT", fin.START_PROMPT),
        ("FINALIZATION_PROMPT", fin.FINALIZATION_PROMPT),
        ("overdue_sweep_prompt", sweep),
    ):
        assert paragraph in _collapse(text), name


def test_ac8_f4_forecasts_may_use_latest_successful_calculation() -> None:
    assert F4_FORECAST in _collapse(fin.UPCOMING_QUEUE_FORECAST_POLICY)
    paragraph = _rule_paragraph()
    assert F4_FORECAST in paragraph
    lowered = paragraph.lower()
    assert "forecast" in lowered
    assert "current calendar date" in lowered
    assert F4_FORECAST in _collapse(fin.overdue_sweep_prompt(dt.date(2026, 12, 21)))


# --- criterion 9: note and failure-reason instruction ----------------------------------------

NOTE_TEMPLATE = (
    'Segment "<segment>" on <client>: no data (<reason>); not used in the maturity check.'
)


def test_ac9_preparation_writes_the_validity_check_note() -> None:
    prompt = _collapse(fin.FINALIZATION_PROMPT)
    assert NOTE_TEMPLATE in prompt
    at = prompt.find(NOTE_TEMPLATE)
    window = prompt[max(0, at - 500) : at + len(NOTE_TEMPLATE) + 500]
    assert "Validity check" in window
    assert "no rows" in prompt
    assert "<N> members" in prompt


def test_ac9_f2_preparation_decides_on_its_own_evidence() -> None:
    prompt = _collapse(fin.FINALIZATION_PROMPT).lower()
    assert RULE_NAME in prompt
    assert re.search(r"own (fresh )?evidence", prompt)


def test_ac9_failure_reason_names_clickhouse() -> None:
    anchor = "name ClickHouse in the failure reason"
    assert anchor in _collapse(fin.START_PROMPT)
    assert anchor in _collapse(fin.FINALIZATION_PROMPT)


# --- regression: CRM keeps its own gate (spec, out of scope) ---------------------------------


def test_e5_crm_selection_rules_do_not_carry_the_empty_segment_rule() -> None:
    crm = importlib.import_module("sloperator.crm_finalizer")
    assert RULE_NAME not in crm.CRM_SELECTION_RULES.lower()
