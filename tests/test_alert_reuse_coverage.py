"""Acceptance tests: Sloperator decides five-day repeated-alert reuse from its own run history.

Written by the independent test author from the approved spec, before the implementation.
Case ids (C*/E*) match ``cases.md`` of the pipeline run.
"""

from __future__ import annotations

import ast
import inspect
import json
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

CHANNEL = "CALERTS"
MENTION_LINE = "<@U0149RHN7D3> <@U09CYCGN6H4> <@U0525MDT0MN>"
REUSE_TEXT = "Повтор того же набора метрик — "
LINK_LABEL = "открыть недавний разбор"
PERMALINK = "https://mu--se.slack.com/archives/CALERTS/p500100"

W_A = "web:('Card A', 'metric one')"
W_B = "web:('Card A', 'metric two')"
W_C = "web:('Card B', 'metric three')"
# The same tuple as W_A under the mobile prefix: web and mobile share one channel.
M_SAME_TUPLE_AS_W_A = "mobile:('Card A', 'metric one')"

CURRENT_THREAD = "100.1"
CURRENT_MESSAGE = "100.1:web-health-analysis"

# Built from parts so this file does not itself reference the removed module (criterion 10).
REMOVED_MODULE = "analysis" + "_reuse"


# --------------------------------------------------------------------------- store fixtures


class StoreHarness:
    def __init__(self, tmp_path: Path) -> None:
        from sloperator.store import EventStore

        self.path = tmp_path / "events.sqlite3"
        self.store = EventStore(self.path)
        self.store.initialize()

    def add_run(
        self,
        message_ts: str,
        thread_ts: str,
        *,
        options: dict[str, Any],
        channel: str = CHANNEL,
        status: str = "completed",
        age_hours: float = 1.0,
    ) -> None:
        self.store.save_durable_agent_run(channel, message_ts, thread_ts, "prompt", options)
        if status != "queued":
            self.store.set_durable_agent_run_status(channel, message_ts, status)
        with sqlite3.connect(self.path) as connection:
            connection.execute(
                "UPDATE durable_agent_runs SET updated_at = datetime('now', ?) "
                "WHERE channel_id = ? AND message_ts = ?",
                (f"-{age_hours * 3600:.0f} seconds", channel, message_ts),
            )

    def add_identity_run(
        self,
        thread_ts: str,
        identities: Any,
        *,
        reuse_key: str = "web:OLD-KEY",
        **kwargs: Any,
    ) -> None:
        self.add_run(
            f"{thread_ts}:web-health-analysis",
            thread_ts,
            options={"automated": True, "reuse_key": reuse_key, "reuse_identities": identities},
            **kwargs,
        )

    def find(self, reuse_key: str, *args: Any, **kwargs: Any) -> Any:
        return self.store.find_recent_completed_analysis(CHANNEL, reuse_key, *args, **kwargs)

    def options(self, message_ts: str, channel: str = CHANNEL) -> dict[str, Any] | None:
        with sqlite3.connect(self.path) as connection:
            row = connection.execute(
                "SELECT options_json FROM durable_agent_runs "
                "WHERE channel_id = ? AND message_ts = ?",
                (channel, message_ts),
            ).fetchone()
        if row is None:
            return None
        loaded = json.loads(row[0])
        assert isinstance(loaded, dict)
        return loaded


@pytest.fixture
def harness(tmp_path: Path) -> StoreHarness:
    return StoreHarness(tmp_path)


# --------------------------------------------------------------------------- criterion 1


def test_c1_equal_identity_set_is_found_despite_different_key(harness: StoreHarness) -> None:
    harness.add_identity_run("200.1", [W_B, W_A], reuse_key="web:OLD-KEY")

    found = harness.find("web:NEW-KEY", identities=[W_A, W_B])

    assert found == "200.1"
    # Repeated call: a lookup has no side effect on later lookups.
    assert harness.find("web:NEW-KEY", identities=[W_A, W_B]) == "200.1"


def test_c1_strict_superset_is_found_despite_different_key(harness: StoreHarness) -> None:
    harness.add_identity_run("200.1", [W_A, W_B, W_C], reuse_key="web:OLD-KEY")

    assert harness.find("web:NEW-KEY", identities=[W_C, W_A]) == "200.1"


def test_c1_duplicate_current_identities_are_a_set(harness: StoreHarness) -> None:
    harness.add_identity_run("200.1", [W_A, W_B], reuse_key="web:OLD-KEY")

    assert harness.find("web:NEW-KEY", identities=[W_A, W_A]) == "200.1"


# --------------------------------------------------------------------------- criterion 2


@pytest.mark.parametrize(
    ("stored", "current"),
    [
        pytest.param([W_A, W_C], [W_A, W_B], id="partial-overlap"),
        pytest.param([W_A], [W_A, W_B], id="stored-subset-of-current"),
        pytest.param([W_C], [W_A, W_B], id="disjoint"),
        pytest.param([M_SAME_TUPLE_AS_W_A], [W_A], id="mobile-run-for-web-lookup"),
        # Adversarial: whole-element membership, not substring / LIKE matching.
        pytest.param(["web:ab", "xweb:a", "web:a "], ["web:a"], id="superstrings-only"),
    ],
)
def test_c2_non_covering_identity_sets_are_not_returned(
    harness: StoreHarness, stored: list[str], current: list[str]
) -> None:
    harness.add_identity_run("200.1", stored, reuse_key="web:OLD-KEY")

    assert harness.find("web:NEW-KEY", identities=current) is None


# --------------------------------------------------------------------------- criterion 3


def test_c3_other_channel_is_not_returned(harness: StoreHarness) -> None:
    harness.add_identity_run("200.1", [W_A, W_B], channel="COTHER", reuse_key="web:K")

    assert harness.find("web:K", identities=[W_A]) is None


@pytest.mark.parametrize("status", ["queued", "running", "failed", "interrupted", "steered"])
def test_c3_non_completed_status_is_not_returned(harness: StoreHarness, status: str) -> None:
    harness.add_identity_run("200.1", [W_A, W_B], status=status, reuse_key="web:K")

    assert harness.find("web:K", identities=[W_A]) is None


def test_c3_run_older_than_five_days_is_not_returned(harness: StoreHarness) -> None:
    harness.add_identity_run("200.1", [W_A, W_B], age_hours=6 * 24, reuse_key="web:K")

    assert harness.find("web:K", identities=[W_A]) is None


def test_c3_run_within_five_days_is_returned(harness: StoreHarness) -> None:
    harness.add_identity_run("200.1", [W_A, W_B], age_hours=4 * 24 + 20)

    assert harness.find("web:NEW-KEY", identities=[W_A]) == "200.1"


def test_c3_excluded_current_thread_is_not_returned(harness: StoreHarness) -> None:
    harness.add_identity_run(CURRENT_THREAD, [W_A, W_B], reuse_key="web:K")

    assert (
        harness.find("web:K", identities=[W_A, W_B], exclude_thread_ts=CURRENT_THREAD) is None
    )


def test_c3_older_match_in_other_thread_behind_current_thread(harness: StoreHarness) -> None:
    harness.add_identity_run("50.1", [W_A, W_B], age_hours=30, reuse_key="web:K")
    harness.add_identity_run(CURRENT_THREAD, [W_A, W_B], age_hours=1, reuse_key="web:K")

    found = harness.find("web:K", identities=[W_A, W_B], exclude_thread_ts=CURRENT_THREAD)

    assert found == "50.1"


# --------------------------------------------------------------------------- criterion 4


def test_c4_newest_of_several_matches_wins(harness: StoreHarness) -> None:
    harness.add_identity_run("301.1", [W_A, W_B], age_hours=72)
    harness.add_identity_run("303.1", [W_A, W_B, W_C], age_hours=24)
    harness.add_identity_run("302.1", [W_A, W_B], age_hours=48)

    assert harness.find("web:NEW-KEY", identities=[W_A, W_B]) == "303.1"


def test_c4_newer_non_matching_run_does_not_hide_older_match(harness: StoreHarness) -> None:
    harness.add_identity_run("301.1", [W_A, W_B], age_hours=48, reuse_key="web:OLD-KEY")
    harness.add_identity_run("302.1", [W_C], age_hours=1, reuse_key="web:THIRD-KEY")

    assert harness.find("web:NEW-KEY", identities=[W_A, W_B]) == "301.1"


def test_c4_newest_across_identity_and_exact_key_rules(harness: StoreHarness) -> None:
    harness.add_identity_run("301.1", [W_A, W_B, W_C], age_hours=48, reuse_key="web:OLD-KEY")
    harness.add_run(
        "302.1:web-health-analysis",
        "302.1",
        options={"automated": True, "reuse_key": "web:CURRENT-KEY"},
        age_hours=24,
    )

    assert harness.find("web:CURRENT-KEY", identities=[W_A, W_B]) == "302.1"


# --------------------------------------------------------------------------- criterion 5

_MISSING = object()


@pytest.mark.parametrize(
    "stored",
    [
        pytest.param(_MISSING, id="missing"),
        pytest.param(None, id="null"),
        pytest.param([], id="empty-list"),
        pytest.param(W_A, id="plain-string"),
        pytest.param(f"[{W_A!r}, {W_B!r}]", id="string-that-looks-like-a-list"),
        pytest.param({"0": W_A}, id="object"),
        pytest.param(7, id="number"),
        pytest.param([W_A, W_B, 5], id="list-with-non-string"),
        pytest.param([W_A, None], id="list-with-null"),
    ],
)
def test_c5_legacy_or_malformed_identities_use_exact_key_only(
    harness: StoreHarness, stored: object
) -> None:
    options: dict[str, Any] = {"automated": True, "reuse_key": "web:LEGACY-KEY"}
    if stored is not _MISSING:
        options["reuse_identities"] = stored
    harness.add_run("200.1:web-health-analysis", "200.1", options=options)

    assert harness.find("web:OTHER-KEY", identities=[W_A]) is None
    assert harness.find("web:OTHER-KEY") is None
    assert harness.find("web:LEGACY-KEY", identities=[W_A]) == "200.1"
    assert harness.find("web:LEGACY-KEY", identities=[W_C]) == "200.1"
    assert harness.find("web:LEGACY-KEY") == "200.1"


def test_c5_empty_identities_argument_is_treated_as_not_given(harness: StoreHarness) -> None:
    harness.add_identity_run("200.1", [W_A, W_B], reuse_key="web:OLD-KEY")

    assert harness.find("web:NEW-KEY", identities=[]) is None
    assert harness.find("web:OLD-KEY", identities=[]) == "200.1"


def test_c5_positional_days_argument_still_works(harness: StoreHarness) -> None:
    harness.add_run(
        "200.1:web-health-analysis",
        "200.1",
        options={"automated": True, "reuse_key": "web:K"},
        age_hours=72,
    )

    assert harness.find("web:K", 2) is None
    assert harness.find("web:K", 4) == "200.1"
    assert harness.find("web:K") == "200.1"


# --------------------------------------------------------------------------- submit (6, 7)


class SubmitHarness(StoreHarness):
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(tmp_path)
        from sloperator.agents import AgentOrchestrator, AgentRunResult
        from sloperator.config import Settings

        self.worker = AsyncMock(
            return_value=AgentRunResult(session_id="session-1", text="Разбор готов.")
        )
        monkeypatch.setattr("sloperator.agents.run_claude", self.worker)
        settings = Settings(
            slack_user_id="U1234567890",
            bot_token="test",
            app_token="test",
            agent_workspace=tmp_path,
            database_path=self.path,
        )
        gate = SimpleNamespace(render=AsyncMock(return_value="Разбор готов."))
        self.agent = AgentOrchestrator(settings, self.store, communication=gate)
        self.client = AsyncMock()
        self.client.chat_getPermalink.return_value = {"ok": True, "permalink": PERMALINK}
        self.client.chat_postMessage.return_value = {"ok": True, "ts": "999.1"}

    async def submit(self, message_ts: str = CURRENT_MESSAGE, **kwargs: Any) -> Any:
        return await self.agent.submit(
            self.client,
            channel_id=CHANNEL,
            message_ts=message_ts,
            thread_ts=CURRENT_THREAD,
            text="Разбери алерт",
            show_status=False,
            automated=True,
            **kwargs,
        )

    def posted_texts(self) -> list[str]:
        texts = []
        for call in self.client.chat_postMessage.await_args_list:
            texts.append(
                "\n".join(str(value) for value in call.kwargs.values() if isinstance(value, str))
            )
        return texts

    def reuse_replies(self) -> list[str]:
        return [text for text in self.posted_texts() if REUSE_TEXT in text]


def _assert_reuse_reply(text: str, *, mention: bool) -> None:
    link_forms = (
        f"{REUSE_TEXT}[{LINK_LABEL}]({PERMALINK}).",
        f"{REUSE_TEXT}<{PERMALINK}|{LINK_LABEL}>.",
    )
    assert any(form in text for form in link_forms), text
    if mention:
        assert MENTION_LINE in text
        assert text.index(MENTION_LINE) < text.index(REUSE_TEXT)
    else:
        assert "<@" not in text


@pytest.fixture
def submit_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SubmitHarness:
    return SubmitHarness(tmp_path, monkeypatch)


async def test_c6_launch_persists_reuse_key_and_identities(submit_harness: SubmitHarness) -> None:
    from sloperator.agents import SubmitResult

    h = submit_harness
    result = await h.submit(reuse_key="web:K", reuse_identities=[W_A, W_B])
    options = h.options(CURRENT_MESSAGE)
    await h.agent.drain()

    assert result == SubmitResult.QUEUED
    assert options is not None
    assert options.get("reuse_key") == "web:K"
    assert options.get("reuse_identities", "<missing>") == [W_A, W_B]
    assert h.worker.await_count >= 1
    assert h.reuse_replies() == []
    h.client.chat_getPermalink.assert_not_awaited()


async def test_c6_identity_tuple_is_stored_as_json_list(submit_harness: SubmitHarness) -> None:
    h = submit_harness
    await h.submit(reuse_key="web:K", reuse_identities=(W_A, W_C))
    options = h.options(CURRENT_MESSAGE)
    await h.agent.drain()

    assert options is not None
    assert options.get("reuse_identities", "<missing>") == [W_A, W_C]


async def test_c6_without_identities_stores_null(submit_harness: SubmitHarness) -> None:
    h = submit_harness
    await h.submit(reuse_key="web:K")
    options = h.options(CURRENT_MESSAGE)
    await h.agent.drain()

    assert options is not None
    assert options.get("reuse_key") == "web:K"
    assert "reuse_identities" in options
    assert options["reuse_identities"] is None


async def test_c6_without_identities_exact_key_still_reuses(submit_harness: SubmitHarness) -> None:
    h = submit_harness
    h.add_identity_run("50.1", [W_A, W_B, W_C], reuse_key="web:K")

    await h.submit(reuse_key="web:K")
    await h.agent.drain()

    h.client.chat_getPermalink.assert_awaited_once_with(channel=CHANNEL, message_ts="50.1")
    assert len(h.reuse_replies()) == 1
    h.worker.assert_not_awaited()


async def test_c6_without_identities_superset_with_other_key_launches(
    submit_harness: SubmitHarness,
) -> None:
    h = submit_harness
    h.add_identity_run("50.1", [W_A, W_B, W_C], reuse_key="web:OLD-KEY")

    await h.submit(reuse_key="web:NEW-KEY")
    await h.agent.drain()

    assert h.reuse_replies() == []
    assert h.options(CURRENT_MESSAGE) is not None
    assert h.worker.await_count >= 1


@pytest.mark.parametrize("mention", [True, False], ids=["with-mention", "without-mention"])
async def test_c7_covering_prior_run_is_reused_instead_of_launch(
    submit_harness: SubmitHarness, mention: bool
) -> None:
    from sloperator.agents import SubmitResult

    h = submit_harness
    h.add_identity_run("50.1", [W_A, W_B, W_C], reuse_key="web:OLD-KEY", age_hours=20)
    extra = {"reuse_mention_line": MENTION_LINE} if mention else {}

    result = await h.submit(reuse_key="web:NEW-KEY", reuse_identities=[W_A, W_C], **extra)
    await h.agent.drain()

    assert result == SubmitResult.QUEUED
    h.client.chat_getPermalink.assert_awaited_once_with(channel=CHANNEL, message_ts="50.1")
    assert h.client.chat_postMessage.await_count == 1
    call = h.client.chat_postMessage.await_args
    assert call.kwargs["channel"] == CHANNEL
    assert call.kwargs["thread_ts"] == CURRENT_THREAD
    _assert_reuse_reply(h.posted_texts()[0], mention=mention)
    assert h.store.thread_has_reused_analysis(CHANNEL, CURRENT_THREAD)
    assert h.options(CURRENT_MESSAGE) is None
    h.worker.assert_not_awaited()


async def test_c7_newest_match_in_current_thread_links_older_thread(
    submit_harness: SubmitHarness,
) -> None:
    h = submit_harness
    h.add_identity_run("50.1", [W_A, W_B], reuse_key="web:K", age_hours=30)
    h.add_run(
        "100.0:web-health-analysis",
        CURRENT_THREAD,
        options={"automated": True, "reuse_key": "web:K", "reuse_identities": [W_A, W_B]},
        age_hours=1,
    )

    await h.submit(reuse_key="web:K", reuse_identities=[W_A, W_B])
    await h.agent.drain()

    h.client.chat_getPermalink.assert_awaited_once_with(channel=CHANNEL, message_ts="50.1")
    assert len(h.reuse_replies()) == 1
    assert h.store.thread_has_reused_analysis(CHANNEL, CURRENT_THREAD)
    h.worker.assert_not_awaited()


@pytest.mark.parametrize(
    "response",
    [{"ok": True, "permalink": ""}, {"ok": True}, {"ok": True, "permalink": None}],
    ids=["empty", "missing", "null"],
)
async def test_e7_no_permalink_falls_through_to_launch(
    submit_harness: SubmitHarness, response: dict[str, Any]
) -> None:
    h = submit_harness
    h.client.chat_getPermalink.return_value = response
    h.add_identity_run("50.1", [W_A, W_B, W_C], reuse_key="web:K")

    await h.submit(
        reuse_key="web:K", reuse_identities=[W_A], reuse_mention_line=MENTION_LINE
    )
    stored = h.options(CURRENT_MESSAGE)
    await h.agent.drain()

    assert h.reuse_replies() == []
    assert not h.store.thread_has_reused_analysis(CHANNEL, CURRENT_THREAD)
    assert stored is not None
    assert h.worker.await_count >= 1


async def test_e7_permalink_failure_propagates(submit_harness: SubmitHarness) -> None:
    from slack_sdk.errors import SlackApiError

    h = submit_harness
    h.client.chat_getPermalink.side_effect = SlackApiError(
        "message_not_found", {"ok": False, "error": "message_not_found"}
    )
    h.add_identity_run("50.1", [W_A, W_B], reuse_key="web:K")

    with pytest.raises(SlackApiError):
        await h.submit(reuse_key="web:K", reuse_identities=[W_A, W_B])
    await h.agent.drain()

    assert h.reuse_replies() == []
    h.worker.assert_not_awaited()


async def test_e7_repeated_submit_of_same_message_is_duplicate(
    submit_harness: SubmitHarness,
) -> None:
    from sloperator.agents import SubmitResult

    h = submit_harness
    h.add_identity_run("50.1", [W_A, W_B], reuse_key="web:K")

    first = await h.submit(reuse_key="web:K", reuse_identities=[W_A, W_B])
    second = await h.submit(reuse_key="web:K", reuse_identities=[W_A, W_B])
    await h.agent.drain()

    assert first == SubmitResult.QUEUED
    assert second == SubmitResult.DUPLICATE
    assert len(h.reuse_replies()) == 1


async def test_e7_no_reuse_key_means_no_lookup(submit_harness: SubmitHarness) -> None:
    h = submit_harness
    h.add_identity_run("50.1", [W_A, W_B], reuse_key="web:K")

    await h.submit(reuse_identities=[W_A, W_B])
    await h.agent.drain()

    h.client.chat_getPermalink.assert_not_awaited()
    assert h.reuse_replies() == []
    assert h.worker.await_count >= 1


# --------------------------------------------------------------------------- criterion 8

WEB_REPORT = """:rotating_light: <https://metabase.mu.se/dashboard/104|\
UG Monetisation: WEB health monitoring> | Run: 2026-08-25 07:30
Other: 80 series | :red_circle: 7 drops, :large_green_circle: 1 growth
Total: 80 series | 8 anomalies (6 critical)

──────────────────────────────
Other

:rotating_light: <https://metabase.mu.se/question/5342|[UGM] WEB: accesses by source - rt>
:red_circle: warning drop: 10 (Δexp -10% · sudden · warning)
:red_circle: critical one: 20 (Δexp -40% · Z -5.0 · sudden · critical)
    :mag: funnel_source=paid (share 0.77)
:large_green_circle: critical growth: 30 (Δexp +50% · critical)

<https://metabase.mu.se/question/6909|[UGM WEB]: Trial -> charge conversion, rt>
:red_circle: critical two: 40 (Δexp -30% · sustained · critical)
    :bar_chart: driven by denominator
:red_circle: critical three: 50 (Δexp -31% · sustained · critical)
:red_circle: critical four: 60 (Δexp -32% · sustained · critical)
:red_circle: critical five: 70 (Δexp -33% · sustained · critical)
:red_circle: critical six: 80 (Δexp -34% · sustained · critical)
"""

MOBILE_REPORT = """:rotating_light: <https://metabase.mu.se/dashboard/390|\
UG Monetisation Health Monitoring Dashboard> | Run: 2026-07-31 07:30
Total: 186 series | 8 anomalies (6 critical)

──────────────────────────────
:robot_face: Android

<https://metabase.mu.se/question/9114|[UG ANDROID]: Client First Day Accesses>
:red_circle: warning drop: 10 (Δexp -10% · sudden · warning)
:red_circle: critical one: 20 (Δexp -40% · Z -5.0 · sudden · critical)
    :mag: country_group=US (share 0.77)
:large_green_circle: critical growth: 30 (Δexp +50% · critical)

──────────────────────────────
:green_apple: iOS

<https://metabase.mu.se/question/9965|[UG IOS]: Client NOT First Day Accesses>
:red_circle: critical two: 40 (Δexp -30% · sustained · critical)
    :bar_chart: driven by denominator
:red_circle: critical three: 50 (Δexp -31% · sustained · critical)
:red_circle: critical four: 60 (Δexp -32% · sustained · critical)
:red_circle: critical five: 70 (Δexp -33% · sustained · critical)
:red_circle: critical six: 80 (Δexp -34% · sustained · critical)
"""


def _settings() -> Any:
    from sloperator.config import Settings

    return Settings(slack_user_id="UOPERATOR", bot_token="xoxb-test", app_token="xapp-test")


def _history_client(settings: Any, report: str) -> SimpleNamespace:
    return SimpleNamespace(
        conversations_history=AsyncMock(
            return_value={
                "messages": [
                    {"ts": "100.1", "bot_id": settings.mobile_health_bot_id, "text": report}
                ]
            }
        )
    )


def _assert_identity_format(identities: Sequence[str], prefix: str, arity: int) -> None:
    for identity in identities:
        assert isinstance(identity, str)
        assert identity.startswith(prefix)
        parsed = ast.literal_eval(identity[len(prefix) :])
        assert isinstance(parsed, tuple)
        assert len(parsed) == arity
        assert all(isinstance(part, str) for part in parsed)


async def test_c8_web_health_passes_sorted_identities(monkeypatch: pytest.MonkeyPatch) -> None:
    from sloperator.web_health import WebHealthResponder, parse_critical_web_metrics

    settings = _settings()
    agent = SimpleNamespace(submit=AsyncMock())
    monkeypatch.setattr("sloperator.web_health.asyncio.sleep", AsyncMock())
    event = {
        "channel": settings.mobile_health_alert_channel,
        "bot_id": settings.mobile_health_bot_id,
        "ts": "100.1",
        "text": WEB_REPORT,
    }

    await WebHealthResponder(settings, agent).handle(event, _history_client(settings, WEB_REPORT))

    metrics = parse_critical_web_metrics(WEB_REPORT)
    tuples = [(m.query_title, m.metric_line.split(" | ", 1)[0]) for m in metrics]
    expected_identities = sorted("web:" + repr(item) for item in tuples)
    expected_key = "web:" + repr(sorted(tuples))
    agent.submit.assert_awaited_once()
    kwargs = agent.submit.await_args.kwargs
    assert len(expected_identities) == 5
    assert kwargs.get("reuse_identities") is not None
    assert list(kwargs["reuse_identities"]) == expected_identities
    _assert_identity_format(kwargs["reuse_identities"], "web:", 2)
    assert kwargs["reuse_key"] == expected_key
    assert kwargs["reuse_mention_line"] == MENTION_LINE


async def test_c8_mobile_health_passes_sorted_identities(monkeypatch: pytest.MonkeyPatch) -> None:
    from sloperator.mobile_health import MobileHealthResponder, parse_critical_mobile_metrics

    settings = _settings()
    agent = SimpleNamespace(submit=AsyncMock())
    monkeypatch.setattr("sloperator.mobile_health.asyncio.sleep", AsyncMock())
    event = {
        "channel": settings.mobile_health_alert_channel,
        "bot_id": settings.mobile_health_bot_id,
        "ts": "100.1",
        "text": MOBILE_REPORT,
    }

    await MobileHealthResponder(settings, agent).handle(
        event, _history_client(settings, MOBILE_REPORT)
    )

    metrics = parse_critical_mobile_metrics(MOBILE_REPORT)
    tuples = [
        (m.platform, m.query_title, m.metric_line.split(" | ", 1)[0]) for m in metrics
    ]
    expected_identities = sorted("mobile:" + repr(item) for item in tuples)
    expected_key = "mobile:" + repr(sorted(tuples))
    agent.submit.assert_awaited_once()
    kwargs = agent.submit.await_args.kwargs
    assert len(expected_identities) == 5
    assert kwargs.get("reuse_identities") is not None
    assert list(kwargs["reuse_identities"]) == expected_identities
    _assert_identity_format(kwargs["reuse_identities"], "mobile:", 3)
    assert kwargs["reuse_key"] == expected_key
    assert kwargs["reuse_mention_line"] == MENTION_LINE


async def test_c8_anomaly_alerts_pass_sorted_identities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sloperator.anomaly_alerts import Alert, AlertBatch, AnomalyAlertResponder
    from sloperator.store import EventStore

    settings = _settings()
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    agent = SimpleNamespace(submit=AsyncMock())
    alerts = [
        Alert("Tour Start", "ios", "events", "-20", 80, 100, "0.001"),
        Alert("Landing Purchase", "web", "events", "-25", 75, 100, "0.001"),
        Alert("Tab View 60s", "ios", "events", "-30", 70, 100, "0.001"),
        Alert("Banner View:from App", "android", "events", "-22", 78, 100, "0.001"),
    ]
    batch = AlertBatch("2026-07-25 10:00:00", "300.1", alerts=alerts)
    result = {
        "status": "ok",
        "verdict": "ANOMALY",
        "value": 80,
        "last_week": 100,
        "wow": -0.2,
        "peak_wow": -0.25,
    }
    monkeypatch.setattr(
        "sloperator.anomaly_alerts.verdict_for_metric", lambda *args, **kwargs: dict(result)
    )
    responder = AnomalyAlertResponder(settings, store, agent)
    monkeypatch.setattr(responder, "_find_batch", AsyncMock(return_value=batch))
    monkeypatch.setattr(responder, "_already_replied", AsyncMock(return_value=False))
    monkeypatch.setattr(responder, "_query_clickhouse", AsyncMock(return_value=[]))
    monkeypatch.setattr(responder, "_post_reply", AsyncMock())

    await responder.handle(
        {"channel": settings.anomaly_alert_channel, "ts": "300.1", "text": "<@UOPERATOR>"},
        SimpleNamespace(),
    )

    monetisation_keys = [
        ("Banner View:from App", "android", "events"),
        ("Landing Purchase", "web", "events"),
        ("Tour Start", "ios", "events"),
    ]
    expected_identities = sorted("analytics:" + repr(key) for key in monetisation_keys)
    agent.submit.assert_awaited_once()
    kwargs = agent.submit.await_args.kwargs
    assert kwargs.get("reuse_identities") is not None
    assert list(kwargs["reuse_identities"]) == expected_identities
    _assert_identity_format(kwargs["reuse_identities"], "analytics:", 3)
    assert kwargs["reuse_key"] == "analytics:" + repr(sorted(monetisation_keys))
    assert kwargs.get("reuse_mention_line") is None


def test_c8_submit_interfaces_accept_reuse_identities() -> None:
    from sloperator.agents import AgentOrchestrator
    from sloperator.anomaly_alerts import AgentSubmitter

    for submit in (AgentOrchestrator.submit, AgentSubmitter.submit):
        parameters = inspect.signature(submit).parameters
        assert "reuse_identities" in parameters, submit
        parameter = parameters["reuse_identities"]
        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
        assert parameter.default is None


# --------------------------------------------------------------------------- criterion 9

FORBIDDEN_PROMPT_TEXT = (
    "SLOPERATOR_REUSE_ANALYSIS",
    "previous five days",
    "Slack read",
    "reusable analysis",
    "reusable Slack analysis",
    "reuse line",
    "fresh investigation",
)
COMMON_PROMPT_TEXT = (
    "AUTOMATED RESPONSE STYLE",
    "AUTOMATED SESSION REPOSITORY BOUNDARY",
    "SLOPERATOR_ARTIFACT",
)


def _web_prompt(channel: str | None) -> str:
    from sloperator.web_health import build_web_health_agent_prompt, parse_critical_web_metrics

    metrics = parse_critical_web_metrics(WEB_REPORT)
    if channel is None:
        return build_web_health_agent_prompt(WEB_REPORT, metrics)
    return build_web_health_agent_prompt(WEB_REPORT, metrics, channel)


def _mobile_prompt(channel: str | None) -> str:
    from sloperator.mobile_health import (
        build_mobile_health_agent_prompt,
        parse_critical_mobile_metrics,
    )

    metrics = parse_critical_mobile_metrics(MOBILE_REPORT)
    if channel is None:
        return build_mobile_health_agent_prompt(MOBILE_REPORT, metrics)
    return build_mobile_health_agent_prompt(MOBILE_REPORT, metrics, channel_id=channel)


def _anomaly_prompt(channel: str | None) -> str:
    from sloperator.anomaly_alerts import Alert, AlertBatch, build_monetisation_agent_prompt

    batch = AlertBatch("2026-07-25 10:00:00", "100.1")
    anomaly = Alert("Landing Purchase", "web", "events", "-20", 80, 100, "0.001")
    anomalies = [
        (
            anomaly,
            {
                "status": "ok",
                "verdict": "ANOMALY",
                "value": 80,
                "last_week": 100,
                "wow": -0.2,
                "peak_wow": -0.25,
            },
        )
    ]
    if channel is None:
        return build_monetisation_agent_prompt(batch, anomalies)
    return build_monetisation_agent_prompt(batch, anomalies, channel_id=channel)


@pytest.mark.parametrize("channel", [None, "C06FADPMGKT"], ids=["default-channel", "channel"])
@pytest.mark.parametrize(
    ("builder", "required"),
    [
        pytest.param(_web_prompt, (MENTION_LINE,), id="web"),
        pytest.param(_mobile_prompt, (MENTION_LINE,), id="mobile"),
        pytest.param(_anomaly_prompt, ("`.claude/reusable_analyses/README.md`",), id="anomaly"),
    ],
)
def test_c9_prompts_have_no_reuse_preflight(
    builder: Callable[[str | None], str], required: tuple[str, ...], channel: str | None
) -> None:
    prompt = builder(channel)

    present = [text for text in FORBIDDEN_PROMPT_TEXT if text in prompt]
    assert present == []
    for text in (*COMMON_PROMPT_TEXT, *required):
        assert text in prompt, text


@pytest.mark.parametrize("builder", [_web_prompt, _mobile_prompt, _anomaly_prompt])
def test_c9_channel_id_does_not_change_prompt(builder: Callable[[str | None], str]) -> None:
    assert builder(None) == builder("COTHERCHANNEL")


# --------------------------------------------------------------------------- criterion 10


def test_c10_removed_module_is_gone() -> None:
    assert not (REPO_ROOT / "src" / "sloperator" / f"{REMOVED_MODULE}.py").exists()


# --------------------------------------------------------------------------- criterion 12 (L3)

BASELINE_RUFF_VIOLATIONS = {
    "src/sloperator/store.py": 11,
    "src/sloperator/agents.py": 12,
    "src/sloperator/web_health.py": 0,
    "src/sloperator/mobile_health.py": 0,
    "src/sloperator/anomaly_alerts.py": 0,
    "tests/test_web_health.py": 0,
    "tests/test_mobile_health.py": 0,
    "tests/test_anomaly_alerts.py": 2,
    "tests/test_alert_reuse_coverage.py": 0,
}


def test_l3_ruff_violations_do_not_exceed_baseline() -> None:
    exceeded = {}
    for relative, allowed in BASELINE_RUFF_VIOLATIONS.items():
        path = REPO_ROOT / relative
        assert path.exists(), relative
        completed = subprocess.run(
            [sys.executable, "-m", "ruff", "check", "--output-format", "json", "--exit-zero",
             relative],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        count = len(json.loads(completed.stdout or "[]"))
        if count > allowed:
            exceeded[relative] = (count, allowed)
    assert exceeded == {}
