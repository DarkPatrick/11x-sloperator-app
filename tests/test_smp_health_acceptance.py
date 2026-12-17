"""Acceptance tests for the SMP General Dashboard alert trigger (public behaviour only).

Slack, the agent CLI and the clock are stubs; the agent's environment is checked where the child
process is created.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from slack_sdk.errors import SlackApiError

from sloperator.admin import _slack_trigger_definitions
from sloperator.agents import AGENT_METABASE_KEYS, AgentOrchestrator, SubmitResult
from sloperator.automated_session_policy import (
    AUTOMATED_RESPONSE_STYLE,
    AUTOMATED_SESSION_REPOSITORY_POLICY,
)
from sloperator.automation_controls import AutomationControls
from sloperator.bot import create_app
from sloperator.config import ConfigurationError, Settings
from sloperator.daily_activity_digest import _slack_session_item
from sloperator.smp_health import (
    SmpCriticalMetric,
    SmpHealthResponder,
    build_smp_health_agent_prompt,
    is_smp_health_trigger,
    parse_critical_smp_metrics,
)
from sloperator.smp_health_cli import run as run_cli
from sloperator.store import EventStore

CARD = "https://metabase.mu.se/question/"
SMP_CHANNEL = "C08LWJRTW6M"
SMP_BOT = "B0CPCC04CJH"
TEST_CHANNEL = "C0TEST00001"
TS = "1765872540.000100"
NEXT_TS = "1765958940.000100"
PERMALINK = "https://example.slack.com/archives/C08LWJRTW6M/p1765872540000100"
UG_KEY = "ug-metabase-key-value"
SMP_KEY = "smp-metabase-key-value"
NOT_RUN = "AI check did not run"
ANSWER = "Tablet orders are back to the usual level."
CONTEXT = "Last updated: 15 Dec 2026 (Name)\nCard 9326 counts orders by device."

HEADER_15 = (
    ":rotating_light: <https://metabase.mu.se/dashboard/142|SMP General Dashboard>"
    " | data for Mon 14 Dec | run 2026-12-15 09:09\n"
    "Checked 165 series: 10 new alerts, 3 still going (5 critical in total)\n"
    ":red_circle: worse than usual · :large_green_circle: better than usual · "
    '"usually" = the expected value for that weekday from the recent trend\n'
    "────────────────────\n\n"
)
CRITICAL_15 = f"""\
:exclamation: *New, critical*
<{CARD}9326|Orders>
:red_circle: tablet (Orders): 51 — 7-day average -26% vs the previous 7 days
<{CARD}9335|OTP Revenue by User Account Type>
:red_circle: Tax-exempt: 596 — usually about 3,503 (-83%)
<{CARD}9511|SMP Refunds>
:red_circle: dollar_refund: 19,547 — usually about 3,718 (+426%)

"""
REST_15 = f"""\
:warning: *New, worth a look*
<{CARD}9256|OTP ARPU>
:red_circle: OTP_revenue: 55,073 — usually about 65,558 (-16%)

:hourglass_flowing_sand: *Still going* (reported on previous days)
:exclamation: <{CARD}14038|Bot monitoring: marked vs hidden bots>: \
:red_circle: hidden_bot_challenge_only day 4+
"""
REPORT_15 = HEADER_15 + CRITICAL_15 + REST_15
REPORT_16 = f"""\
:rotating_light: <https://metabase.mu.se/dashboard/142|SMP General Dashboard> \
| data for Tue 15 Dec | run 2026-12-16 09:12
Checked 165 series: 5 new alerts, 5 still going (4 critical in total)
:red_circle: worse than usual · :large_green_circle: better than usual · \
"usually" = the expected value for that weekday from the recent trend
:information_source: Missing data: 2 segments across 2 charts
• shipping form errors by type: 9. Request aborted by user (no data for 1 day)
• sign-in / sign-up failures by reason, users: No reason (before 16 Oct) (no data for 2 days)
_A segment with no data may have dropped to zero · repeated for up to 7 days_
────────────────────

:exclamation: *New, critical*
<{CARD}9326|Orders>
:red_circle: tablet (Orders): 55 — 7-day average -26% vs the previous 7 days
<{CARD}9511|SMP Refunds>
:red_circle: orders_refunded: 291 — usually about 120 (+143%)

:warning: *New, worth a look*
<{CARD}9318|Subs New Revenue by Traffic Source>
:red_circle: organic (Revenue): 2,078 — usually about 2,657 (-22%)
<{CARD}12369|Early gross revenue (RT, daily)>
:red_circle: Attributed total, $: 74,945 (as of 2026-12-14) — usually about 88,118 (-15%)

:hourglass_flowing_sand: *Still going* (reported on previous days)
:exclamation: <{CARD}14038|Bot monitoring: marked vs hidden bots>: \
:red_circle: hidden_bot_challenge_only day 4+
:exclamation: <{CARD}9511|SMP Refunds>: :red_circle: dollar_refund day 2
"""
UNICODE_EMOJI = {
    ":rotating_light:": "🚨",
    ":red_circle:": "🔴",
    ":large_green_circle:": "🟢",
    ":information_source:": "\N{INFORMATION SOURCE}️",
    ":exclamation:": "❗",
    ":warning:": "⚠️",
    ":hourglass_flowing_sand:": "⏳",
}
SEVEN_ALERTS = (
    HEADER_15
    + f":exclamation: *New, critical*\n<{CARD}9511|SMP Refunds>\n"
    + "".join(f":red_circle: series_{n}: {n}00 — usually about 9 (-50%)\n" for n in range(1, 8))
)


# --------------------------------------------------------------------------------- stubs


class FakeSlack:
    """Record every Slack call; methods work both as a client and behind the SDK's api_call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.errors: dict[str, Exception] = {}
        self.history: list[dict[str, Any]] = []
        self._clock = 1_765_990_000

    def __getattr__(self, name: str) -> Any:
        families = ("assistant_", "auth_", "chat_", "conversations_", "reactions_", "users_")
        if not name.startswith(families):
            raise AttributeError(name)

        async def method(**payload: Any) -> dict[str, Any]:
            return self.respond(name.replace("_", ".", 1), payload)

        return method

    def respond(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        payload = dict(payload)
        if payload.get("channel") == "UOWNER":
            payload["channel"] = "DOWNER"  # Slack opens the DM for a user id
        if method in self.errors:
            raise self.errors[method]
        self._clock += 1
        ts = f"{self._clock}.000100"
        self.calls.append((method, {**payload, "_ts": ts}))
        match method:
            case "chat.postMessage":
                return {"ok": True, "channel": payload["channel"], "ts": ts}
            case "conversations.open":
                return {"ok": True, "channel": {"id": "DOWNER"}}
            case "conversations.history":
                return {"ok": True, "messages": self.history}
            case "chat.getPermalink":
                return {"ok": True, "permalink": PERMALINK}
            case "auth.test":
                return {"ok": True, "user_id": "UBOT"}
            case _:
                return {"ok": True}

    @property
    def posts(self) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(
                channel=payload["channel"],
                thread_ts=payload.get("thread_ts"),
                ts=payload["_ts"],
                text=str(payload.get("text") or payload.get("markdown_text") or ""),
            )
            for method, payload in self.calls
            if method == "chat.postMessage"
        ]

    @property
    def roots(self) -> list[SimpleNamespace]:
        return [post for post in self.posts if post.thread_ts is None]

    def only_post(self) -> SimpleNamespace:
        assert len(self.posts) == 1, f"expected one Slack message, got {len(self.posts)}"
        return self.posts[0]

    def writes_to(self, channel: str) -> list[str]:
        return [
            method
            for method, payload in self.calls
            if method.startswith(("chat.post", "chat.update", "reactions."))
            and payload.get("channel") == channel
        ]


class AgentProcesses:
    """Stand in for the agent CLI where the child process is created."""

    def __init__(self) -> None:
        self.launches: list[SimpleNamespace] = []
        self.broken_answers = 0

    async def create(self, *command: str, env: dict[str, str] | None = None, **_: Any) -> Any:
        if "docker" in command[0]:
            return self._process("", returncode=1)
        self.launches.append(SimpleNamespace(command=command, env=dict(env or {})))
        if "app-server" in command:
            raise OSError("the Codex stub only records its environment")
        if self.broken_answers:
            self.broken_answers -= 1
            return self._process("overloaded")
        return self._process(json.dumps({"result": ANSWER, "session_id": "session-1"}))

    @staticmethod
    def _process(stdout: str, returncode: int = 0) -> SimpleNamespace:
        return SimpleNamespace(
            pid=None,
            returncode=returncode,
            communicate=AsyncMock(return_value=(stdout.encode(), b"")),
        )


@pytest.fixture
def slack() -> FakeSlack:
    return FakeSlack()


@pytest.fixture(autouse=True)
def processes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AgentProcesses:
    """No test may start a real process, wait for real, or see the developer's keys."""
    monkeypatch.setenv("METABASE_API_KEY", UG_KEY)
    monkeypatch.setenv("METABASE_API_KEY_SMP", SMP_KEY)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    real_sleep = asyncio.sleep

    async def no_wait(_delay: float, *_: object) -> None:
        await real_sleep(0)

    monkeypatch.setattr("sloperator.smp_health.asyncio.sleep", no_wait)
    monkeypatch.setattr("sloperator.agents.wait_for_automated_quota_admission", AsyncMock())
    fake = AgentProcesses()
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake.create)
    return fake


def _settings(tmp_path: Path, **changes: Any) -> Settings:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    context_file = tmp_path / "smp_context.md"
    if not context_file.exists():
        context_file.write_text(CONTEXT, encoding="utf-8")
    values: dict[str, Any] = {
        "slack_user_id": "UOWNER",
        "bot_token": "xoxb-test",
        "app_token": "xapp-test",
        "agent_workspace": workspace,
        "database_path": tmp_path / "events.sqlite3",
        "smp_health_mode": "test",
        "smp_health_test_channel": TEST_CHANNEL,
        "smp_health_timeout_seconds": 1_234,
        "smp_health_context_file": context_file,
    }
    return Settings(**{**values, **changes})


def _store(settings: Settings) -> EventStore:
    store = EventStore(settings.database_path)
    store.initialize()
    return store


def _event(text: str = REPORT_15, ts: str = TS, **changes: Any) -> dict[str, Any]:
    return {
        "type": "message",
        "subtype": "bot_message",
        "channel": SMP_CHANNEL,
        "bot_id": SMP_BOT,
        "ts": ts,
        "text": text,
        **changes,
    }


def _fake_agent() -> SimpleNamespace:
    return SimpleNamespace(submit=AsyncMock(return_value=SubmitResult.QUEUED))


def _slack_error(code: str) -> SlackApiError:
    return SlackApiError(code, {"ok": False, "error": code})


# --------------------------------------------------------------------- reading and prompt


@pytest.mark.parametrize("unicode_emoji", [False, True], ids=["names", "unicode"])
@pytest.mark.parametrize(
    ("report", "expected"),
    [
        (
            REPORT_15,
            [
                ("Orders", "9326", "tablet (Orders): 51 "),
                ("OTP Revenue by User Account Type", "9335", "Tax-exempt: 596 "),
                ("SMP Refunds", "9511", "dollar_refund: 19,547 "),
            ],
        ),
        (
            REPORT_16,
            [
                ("Orders", "9326", "tablet (Orders): 55 "),
                ("SMP Refunds", "9511", "orders_refunded: 291 "),
            ],
        ),
    ],
    ids=["15-dec", "16-dec"],
)
def test_reading_takes_new_critical_alerts_of_real_reports(
    report: str, expected: list[tuple[str, str, str]], unicode_emoji: bool
) -> None:
    if unicode_emoji:
        for name, emoji in UNICODE_EMOJI.items():
            report = report.replace(name, emoji)

    metrics = parse_critical_smp_metrics(report)

    assert [(item.query_title, item.query_url) for item in metrics] == [
        (title, CARD + card) for title, card, _ in expected
    ]
    for item, (_, _, line) in zip(metrics, expected, strict=True):
        assert line in item.metric_line


def test_reading_uses_the_section_and_not_words_inside_names() -> None:
    report = HEADER_15 + (
        ":exclamation: *New, critical*\n"
        ":red_circle: no card above: 1 — usually about 2 (-50%)\n"
        f"<{CARD}1|Still going subscriptions, worth a look>\n"
        ":large_green_circle: green one: 9 — usually about 2 (+350%)\n"
        ":red_circle: first: 3 — usually about 6 (-50%)\n"
        ":red_circle: second: 4 — usually about 8 (-50%)\n"
        "\n"
        ":white_check_mark: *No longer critical*\n"
        f"<{CARD}2|New, critical checkout errors>\n"
        ":red_circle: critical_errors: 5 — usually about 9 (-44%)\n"
    )

    metrics = parse_critical_smp_metrics(report)

    assert [(item.query_title, item.query_url) for item in metrics] == [
        ("Unknown dashboard card", ""),
        ("Still going subscriptions, worth a look", f"{CARD}1"),
        ("Still going subscriptions, worth a look", f"{CARD}1"),
    ]
    for item, name in zip(metrics, ("no card above", "first", "second"), strict=True):
        assert name in item.metric_line


@pytest.mark.parametrize(
    "report",
    [
        HEADER_15 + REST_15,
        HEADER_15
        + f":exclamation: *New, critical*\n<{CARD}1|Orders>\n"
        + ":large_green_circle: tablet: 90 — usually about 51 (+76%)\n\n"
        + REST_15,
    ],
    ids=["no-critical-section", "only-green-critical"],
)
async def test_reading_report_without_red_critical_starts_nothing(
    tmp_path: Path, slack: FakeSlack, report: str
) -> None:
    settings = _settings(tmp_path)
    agent = _fake_agent()

    await SmpHealthResponder(settings, _store(settings), agent).handle(_event(report), slack)

    assert parse_critical_smp_metrics(report) == []
    agent.submit.assert_not_awaited()
    assert slack.posts == []


def test_reading_prompt_has_first_five_alerts_and_counts_the_rest() -> None:
    metrics = parse_critical_smp_metrics(SEVEN_ALERTS)
    today = dt.date(2026, 12, 16)

    assert len(metrics) == 7
    prompt = build_smp_health_agent_prompt(SEVEN_ALERTS, metrics, CONTEXT, today=today)
    five_only = build_smp_health_agent_prompt(SEVEN_ALERTS, metrics[:5], CONTEXT, today=today)

    assert [f"series_{n}:" in prompt for n in range(1, 8)] == [True] * 5 + [False] * 2
    note = set(prompt.splitlines()) - set(five_only.splitlines())
    assert any(re.search(r"\b(2|two)\b", line) for line in note), "says that 2 were left out"


def test_reading_prompt_carries_policies_alerts_summary_and_context() -> None:
    prompt = build_smp_health_agent_prompt(
        REPORT_15, parse_critical_smp_metrics(REPORT_15), CONTEXT, today=dt.date(2026, 12, 16)
    )

    assert AUTOMATED_SESSION_REPOSITORY_POLICY.strip() in prompt
    assert AUTOMATED_RESPONSE_STYLE.strip() in prompt
    assert "data for Mon 14 Dec" in prompt
    assert CONTEXT in prompt
    for expected in ("tablet (Orders): 51", "Tax-exempt: 596", "dollar_refund: 19,547"):
        assert expected in prompt
    for expected in (f"{CARD}9326", "OTP Revenue by User Account Type", f"{CARD}9511"):
        assert expected in prompt
    # F1: the dependency rule is appended after this prompt, so precedence must cover "after".
    precedence = prompt.partition("PRECEDENCE")[2].partition("\n\n")[0]
    for marker in ("after", "ClickHouse", "SLOPERATOR_INFRA_PAUSED", "not checked", "Metabase"):
        assert marker in " ".join(precedence.split())
    # Metabase is the only data source, raw rows included.
    assert "never connect to ClickHouse directly" in " ".join(precedence.split())
    assert "metabase_helper.py sql --db 2" in prompt


def test_reading_prompt_flags_context_older_than_fourteen_days() -> None:
    metrics = [SmpCriticalMetric("Orders", f"{CARD}9326", ":red_circle: tablet: 51")]

    def lines(first_line: str, today: dt.date) -> set[str]:
        context = f"{first_line}\nCard facts."
        prompt = build_smp_health_agent_prompt(REPORT_15, metrics, context, today=today)
        return set(prompt.splitlines()) - {first_line}

    dated = "Last updated: 15 Dec 2026 (Name)"
    fresh = lines(dated, dt.date(2026, 12, 15))

    assert lines(dated, dt.date(2026, 12, 29)) == fresh, "exactly 14 days is not old"
    for stale in (
        lines(dated, dt.date(2026, 12, 30)),
        lines("Last updated: last week", dt.date(2026, 12, 15)),
    ):
        assert "context" in " ".join(stale - fresh).lower(), "asks for the old-context line"


# ------------------------------------------------------------------- trigger and destination


async def _deliver_to_bot(
    settings: Settings, slack: FakeSlack, event: dict[str, Any], *, switched_off: bool = False
) -> SimpleNamespace:
    agent = _fake_agent()
    controls = AutomationControls(settings.database_path.parent / "automation-controls.json")
    controls.set_enabled("triggers", "smp-health", not switched_off)
    app = create_app(settings, _store(settings), agent, MagicMock(), automation_controls=controls)
    await app._async_listeners[0].ack_function(event=event, client=slack)
    background = asyncio.all_tasks() - {asyncio.current_task()}
    await asyncio.wait_for(asyncio.gather(*background), timeout=10)
    return agent


@pytest.mark.parametrize("mode", ["test", "live"])
async def test_routing_bot_hands_a_report_to_one_agent(
    tmp_path: Path, slack: FakeSlack, mode: str
) -> None:
    settings = _settings(tmp_path, smp_health_mode=mode)

    agent = await _deliver_to_bot(settings, slack, _event())

    agent.submit.assert_awaited_once()
    submitted = agent.submit.await_args.kwargs
    assert submitted["agent_name"] == "smp-health/slack"
    assert submitted["timeout_seconds"] == 1_234
    assert submitted["automated"] is True
    assert submitted["wait_for_quota_admission"] is True
    assert submitted["show_status"] is False
    assert submitted["react_to_message"] is False
    assert not submitted.get("require_artifact")
    assert submitted.get("reuse_key") is None
    assert submitted["message_ts"].endswith(":smp-health-analysis")
    assert "tablet (Orders): 51" in submitted["text"]
    assert "Card 9326 counts orders by device." in submitted["text"]


@pytest.mark.parametrize(
    ("event_change", "settings_change", "switched_off"),
    [
        ({"channel": "COTHER"}, {}, False),
        ({"bot_id": "BOTHER"}, {}, False),
        ({"thread_ts": "1765872000.000100"}, {}, False),
        ({"text": REPORT_15.replace("SMP General Dashboard", "SMP Weekly")}, {}, False),
        ({}, {"smp_health_mode": "off"}, False),
        ({}, {}, True),
    ],
    ids=["channel", "bot", "thread", "name", "mode-off", "admin-switch"],
)
async def test_routing_ignores_everything_else(
    tmp_path: Path,
    slack: FakeSlack,
    event_change: dict[str, Any],
    settings_change: dict[str, Any],
    switched_off: bool,
) -> None:
    settings = _settings(tmp_path, **settings_change)
    event = _event(**event_change)

    agent = await _deliver_to_bot(settings, slack, event, switched_off=switched_off)

    agent.submit.assert_not_awaited()
    assert slack.posts == []
    if event_change:
        assert is_smp_health_trigger(_event(), settings)
        assert not is_smp_health_trigger(event, settings)


@pytest.mark.parametrize(("test_channel", "target"), [(TEST_CHANNEL, TEST_CHANNEL), ("", "DOWNER")])
async def test_routing_test_mode_stays_out_of_the_smp_channel(
    tmp_path: Path, slack: FakeSlack, test_channel: str, target: str
) -> None:
    settings = _settings(tmp_path, smp_health_test_channel=test_channel)
    agent = _fake_agent()

    await SmpHealthResponder(settings, _store(settings), agent).handle(_event(), slack)

    assert slack.writes_to(SMP_CHANNEL) == []
    root = slack.only_post()
    assert (root.channel, root.thread_ts) == (target, None)
    assert "test" in root.text.lower()
    assert PERMALINK in root.text
    assert "dollar_refund: 19,547" in root.text
    agent.submit.assert_awaited_once()
    submitted = agent.submit.await_args.kwargs
    assert (submitted["channel_id"], submitted["thread_ts"]) == (target, root.ts)


async def test_routing_live_mode_answers_in_the_report_thread(
    tmp_path: Path, slack: FakeSlack, processes: AgentProcesses
) -> None:
    settings = _settings(tmp_path, smp_health_mode="live")
    store = _store(settings)
    orchestrator = AgentOrchestrator(settings, store)

    await SmpHealthResponder(settings, store, orchestrator).handle(_event(), slack)
    await orchestrator.drain()

    assert len(processes.launches) == 1
    assert [(post.channel, post.thread_ts, post.text) for post in slack.posts] == [
        (SMP_CHANNEL, TS, ANSWER)
    ]
    assert not any(method.startswith("reactions.") for method, _ in slack.calls)


@pytest.mark.parametrize("mode", ["test", "live"])
async def test_routing_mentions_people_only_in_live_mode(
    tmp_path: Path, slack: FakeSlack, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    settings = _settings(
        tmp_path, smp_health_mode=mode, smp_health_mention_users=("U0ANALYST01", "U0ANALYST02")
    )
    agent = _fake_agent()
    responder = SmpHealthResponder(settings, _store(settings), agent)

    await responder.handle(_event(), slack)
    prompt = agent.submit.await_args.kwargs["text"]
    monkeypatch.delenv("METABASE_API_KEY_SMP")
    await responder.handle(_event(ts=NEXT_TS), slack)
    notice = slack.posts[-1].text

    for text in (prompt, notice):
        assert ("<@U0ANALYST01> <@U0ANALYST02>" in text) is (mode == "live")
    assert NOT_RUN in notice


@pytest.mark.parametrize(
    ("status", "body", "updated"),
    [
        (200, "Last updated: 16 Dec 2026 (Analyst)\r\nNew facts.\n", True),
        (200, " \n", False),
        (404, "Not Found", False),
        (500, "Server Error", False),
    ],
)
async def test_routing_context_comes_from_the_github_file(
    tmp_path: Path,
    slack: FakeSlack,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: str,
    updated: bool,
) -> None:
    seen: list[tuple[str, str | None, str | None]] = []

    async def contents(request: web.Request) -> web.Response:
        headers = request.headers
        seen.append((request.path, headers.get("Authorization"), headers.get("Accept")))
        return web.Response(text=body, status=status)

    app = web.Application()
    app.router.add_get("/{path:.*}", contents)
    monkeypatch.setenv("GITHUB_PAT", "github-token-value")
    settings = _settings(tmp_path, smp_health_context_source="owner/repo/context/smp.md")
    agent = _fake_agent()
    async with TestServer(app) as server:
        api = str(server.make_url("")).rstrip("/")
        monkeypatch.setattr("sloperator.smp_health.GITHUB_API", api)
        await SmpHealthResponder(settings, _store(settings), agent).handle(_event(), slack)

    path = "/repos/owner/repo/contents/context/smp.md"
    assert seen == [(path, "Bearer github-token-value", "application/vnd.github.raw+json")]
    prompt = agent.submit.await_args.kwargs["text"]
    expected = "Last updated: 16 Dec 2026 (Analyst)\nNew facts." if updated else CONTEXT.strip()
    assert expected in prompt
    assert settings.smp_health_context_file.read_text(encoding="utf-8").strip() == expected


def test_settings_mention_users(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    loaded = _load_settings(monkeypatch, tmp_path, {"MENTION_USERS": "U0ANALYST01, U0ANALYST02"})
    assert loaded.smp_health_mention_users == ("U0ANALYST01", "U0ANALYST02")
    assert _load_settings(monkeypatch, tmp_path, {}).smp_health_mention_users == ()


@pytest.mark.parametrize("mode", ["test", "live"])
async def test_routing_redelivered_report_runs_once(
    tmp_path: Path, slack: FakeSlack, mode: str
) -> None:
    settings = _settings(tmp_path, smp_health_mode=mode)
    agent = _fake_agent()
    first = SmpHealthResponder(settings, _store(settings), agent)
    parallel = SmpHealthResponder(settings, _store(settings), agent)

    await asyncio.gather(
        first.handle(_event(), slack),
        first.handle(_event(), slack),
        parallel.handle(_event(), slack),
    )
    await SmpHealthResponder(settings, _store(settings), agent).handle(_event(), slack)

    assert agent.submit.await_count == 1
    assert len(slack.posts) == (1 if mode == "test" else 0)


async def test_routing_failed_root_message_starts_nothing_and_is_not_repeated(
    tmp_path: Path, slack: FakeSlack, caplog: pytest.LogCaptureFixture
) -> None:
    settings = _settings(tmp_path)
    agent = _fake_agent()
    responder = SmpHealthResponder(settings, _store(settings), agent)
    slack.errors["chat.postMessage"] = _slack_error("channel_not_found")

    await responder.handle(_event(), slack)

    agent.submit.assert_not_awaited()
    assert any(record.levelno >= logging.WARNING for record in caplog.records)
    slack.errors.clear()
    await responder.handle(_event(), slack)
    agent.submit.assert_not_awaited()
    assert slack.posts == []


async def test_routing_root_message_without_permalink_names_the_report(
    tmp_path: Path, slack: FakeSlack
) -> None:
    settings = _settings(tmp_path)
    agent = _fake_agent()
    slack.errors["chat.getPermalink"] = _slack_error("message_not_found")

    await SmpHealthResponder(settings, _store(settings), agent).handle(_event(), slack)

    root = slack.only_post()
    assert "data for Mon 14 Dec" in root.text
    agent.submit.assert_awaited_once()


async def test_routing_long_report_keeps_every_alert_for_the_agent(
    tmp_path: Path, slack: FakeSlack
) -> None:
    settings = _settings(tmp_path)
    agent = _fake_agent()
    filler = "".join(f"• chart {n}: segment with no data for 1 day\n" for n in range(1_200))
    report = HEADER_15.replace("────────────────────\n\n", filler + "─" * 20 + "\n\n")

    def added_lines(source: str) -> list[str]:
        root_lines = slack.only_post().text.splitlines()
        known = source.splitlines()
        return [line for line in root_lines if not any(old.startswith(line) for old in known)]

    responder = SmpHealthResponder(settings, _store(settings), agent)
    await responder.handle(_event(REPORT_15, ts=NEXT_TS), slack)
    usual_lines = added_lines(REPORT_15)
    slack.calls.clear()
    agent.submit.reset_mock()

    await responder.handle(_event(report + CRITICAL_15), slack)

    root = slack.only_post()
    assert set(added_lines(report + CRITICAL_15)) - set(usual_lines), "says that it was cut"
    assert len(root.text) <= 40_000, "Slack cuts longer messages itself, without a note"
    assert "test" in root.text.lower()
    agent.submit.assert_awaited_once()
    prompt = agent.submit.await_args.kwargs["text"]
    for expected in ("tablet (Orders): 51", "Tax-exempt: 596", "dollar_refund: 19,547"):
        assert expected in prompt


async def test_routing_joins_continuation_but_not_another_report(
    tmp_path: Path, slack: FakeSlack
) -> None:
    settings = _settings(tmp_path)
    agent = _fake_agent()
    started = float(TS)
    slack.history = [
        _event(REPORT_16, ts=f"{started + 6:.6f}"),
        _event("someone else: tablet", ts=f"{started + 4:.6f}", bot_id="BOTHER"),
        _event(CRITICAL_15 + REST_15, ts=f"{started + 2:.6f}"),
        _event(HEADER_15),
    ]

    await SmpHealthResponder(settings, _store(settings), agent).handle(_event(HEADER_15), slack)

    agent.submit.assert_awaited_once()
    prompt = agent.submit.await_args.kwargs["text"]
    assert "dollar_refund: 19,547" in prompt
    assert "orders_refunded: 291" not in prompt


@pytest.mark.parametrize(
    "failure", [_slack_error("ratelimited"), aiohttp.ClientConnectionError("dropped")]
)
async def test_routing_f2_history_failure_uses_the_first_message(
    tmp_path: Path, slack: FakeSlack, failure: Exception
) -> None:
    settings = _settings(tmp_path)
    agent = _fake_agent()
    slack.errors["conversations.history"] = failure

    await SmpHealthResponder(settings, _store(settings), agent).handle(_event(), slack)

    agent.submit.assert_awaited_once()
    assert "dollar_refund: 19,547" in agent.submit.await_args.kwargs["text"]


@pytest.mark.parametrize(
    ("cause", "mode"),
    [
        ("key", "test"),
        ("key", "live"),
        ("missing context", "test"),
        ("empty context", "test"),
        ("unreadable context", "live"),
    ],
)
async def test_routing_reports_once_when_the_check_cannot_start(
    tmp_path: Path,
    slack: FakeSlack,
    processes: AgentProcesses,
    monkeypatch: pytest.MonkeyPatch,
    cause: str,
    mode: str,
) -> None:
    settings = _settings(tmp_path, smp_health_mode=mode)
    context_file = settings.smp_health_context_file
    match cause:
        case "key":
            monkeypatch.delenv("METABASE_API_KEY_SMP")
        case "missing context":
            context_file.unlink()
        case "empty context":
            context_file.write_text(" \n", encoding="utf-8")
        case "unreadable context":
            context_file.unlink()
            context_file.mkdir()
    store = _store(settings)
    orchestrator = AgentOrchestrator(settings, store)
    responder = SmpHealthResponder(settings, store, orchestrator)

    await responder.handle(_event(), slack)
    await responder.handle(_event(), slack)
    await orchestrator.drain()

    assert processes.launches == []
    expected_posts = 1 if mode == "live" else 2
    assert len(slack.posts) == expected_posts, "the notice, after the root message in test mode"
    notice = slack.posts[-1]
    expected_thread = (SMP_CHANNEL, TS) if mode == "live" else (TEST_CHANNEL, slack.posts[0].ts)
    assert (notice.channel, notice.thread_ts) == expected_thread
    assert NOT_RUN in notice.text
    assert "check the alerts manually" in notice.text
    assert ("key" if cause == "key" else "context") in notice.text.lower()

    if cause == "key":  # a corrected key needs a restart, a corrected file does not
        monkeypatch.setenv("METABASE_API_KEY_SMP", SMP_KEY)
        orchestrator = AgentOrchestrator(settings, store)
        responder = SmpHealthResponder(settings, store, orchestrator)
    else:
        if context_file.is_dir():
            context_file.rmdir()
        context_file.write_text(CONTEXT, encoding="utf-8")
    await responder.handle(_event(ts=NEXT_TS), slack)
    await orchestrator.drain()
    assert len(processes.launches) == 1


async def test_routing_reaction_on_the_live_notice_starts_no_agent(
    tmp_path: Path,
    slack: FakeSlack,
    processes: AgentProcesses,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("METABASE_API_KEY_SMP")
    settings = _settings(tmp_path, smp_health_mode="live")
    store = _store(settings)
    orchestrator = AgentOrchestrator(settings, store)
    await SmpHealthResponder(settings, store, orchestrator).handle(_event(), slack)
    notice = slack.only_post()
    assert (notice.channel, notice.thread_ts) == (SMP_CHANNEL, TS)
    assert NOT_RUN in notice.text
    store.upsert_history_messages(
        SMP_CHANNEL,
        [{"ts": notice.ts, "thread_ts": TS, "text": notice.text, "bot_id": "sloperator"}],
    )

    app = create_app(settings, store, orchestrator, MagicMock())
    await app._async_listeners[3].ack_function(
        event={
            "type": "reaction_added",
            "user": "UOWNER",
            "reaction": "thinking_face",
            "item_user": "UBOT",
            "event_ts": NEXT_TS,
            "item": {"type": "message", "channel": SMP_CHANNEL, "ts": notice.ts},
        },
        client=slack,
    )
    await orchestrator.drain()

    launched_keys = [launch.env.get("METABASE_API_KEY") for launch in processes.launches]
    assert launched_keys == [], "a re-check of the notice must not start an agent"
    assert len(slack.posts) == 1
    assert not store.has_agent_thread(SMP_CHANNEL, TS)


# --------------------------------------------------------------------------- Metabase key

THREAD = (TEST_CHANNEL, "1765990000.000100")
OPTIONS = {"show_status": False, "automated": True, "react_to_message": False}


def _files_with(secret: str, folder: Path) -> list[Path]:
    """Files, the database included, that contain the secret."""
    files = [path for path in folder.rglob("*") if path.is_file()]
    return [path for path in files if secret.encode() in path.read_bytes()]


async def _run_turn(turn: str, settings: Settings, slack: FakeSlack) -> None:
    """Start one agent turn of an SMP thread the way the running service does."""
    channel, thread_ts = THREAD
    store = _store(settings)
    orchestrator = AgentOrchestrator(settings, store)
    if turn in {"follow-up", "re-check", "restarted follow-up"}:
        store.create_agent_session(
            channel, thread_ts, "claude", "opus", "session-1", "smp-health/slack"
        )
        store.finish_agent_turn(channel, thread_ts, "session-1")
    if turn in {"first turn", "retry", "codex"}:
        await orchestrator.submit(
            slack,
            channel_id=channel,
            message_ts=f"{thread_ts}:smp-health-analysis",
            thread_ts=thread_ts,
            text="Investigate",
            agent_name="smp-health/slack",
            **OPTIONS,
        )
    elif turn == "follow-up":
        await orchestrator.submit(
            slack,
            channel_id=channel,
            message_ts="1765990009.000100",
            thread_ts=thread_ts,
            text="Which country?",
        )
    elif turn == "re-check":
        answer_ts = "1765990005.000100"
        store.upsert_history_messages(
            channel,
            [{"ts": answer_ts, "thread_ts": thread_ts, "text": ANSWER, "bot_id": "sloperator"}],
        )
        app = create_app(settings, store, orchestrator, MagicMock())
        await app._async_listeners[3].ack_function(
            event={
                "type": "reaction_added",
                "user": "UOWNER",
                "reaction": "thinking_face",
                "item_user": "UBOT",
                "event_ts": "1765990009.000100",
                "item": {"type": "message", "channel": channel, "ts": answer_ts},
            },
            client=slack,
        )
    else:
        message_ts = f"{thread_ts}:smp-health-analysis"
        options = {**OPTIONS, "agent_name": "smp-health/slack"}
        if turn == "restarted follow-up":
            message_ts, options = "1765990009.000100", {**OPTIONS, "agent_name": None}
        store.prepare_agent_request(channel, message_ts, thread_ts)
        store.save_durable_agent_run(channel, message_ts, thread_ts, "Investigate", options)
        store.set_durable_agent_run_status(channel, message_ts, "interrupted")
        assert await orchestrator.resume_interrupted(slack) == 1
    await orchestrator.drain()


@pytest.mark.parametrize(
    ("turn", "launches"),
    [
        ("first turn", 1),
        ("retry", 2),
        ("codex", 1),
        ("follow-up", 1),
        ("re-check", 1),
        ("restarted first turn", 1),
        ("restarted follow-up", 1),
    ],
)
async def test_key_reaches_every_agent_process_and_nothing_else(
    tmp_path: Path,
    slack: FakeSlack,
    processes: AgentProcesses,
    caplog: pytest.LogCaptureFixture,
    turn: str,
    launches: int,
) -> None:
    caplog.set_level(logging.DEBUG)
    processes.broken_answers = 1 if turn == "retry" else 0
    settings = _settings(tmp_path, default_agent="codex" if turn == "codex" else "claude")

    await _run_turn(turn, settings, slack)

    assert [launch.env.get("METABASE_API_KEY") for launch in processes.launches] == (
        [SMP_KEY] * launches
    )
    assert SMP_KEY not in caplog.text
    assert SMP_KEY not in repr(slack.calls)
    assert all(SMP_KEY not in " ".join(launch.command) for launch in processes.launches)
    assert _files_with(SMP_KEY, tmp_path) == []


@pytest.mark.parametrize("value", [None, "  "], ids=["missing", "blank"])
@pytest.mark.parametrize(
    "turn",
    ["first turn", "follow-up", "re-check", "restarted first turn", "restarted follow-up"],
)
async def test_key_absence_stops_every_agent_process(
    tmp_path: Path,
    slack: FakeSlack,
    processes: AgentProcesses,
    monkeypatch: pytest.MonkeyPatch,
    turn: str,
    value: str | None,
) -> None:
    if value is None:
        monkeypatch.delenv("METABASE_API_KEY_SMP")
    else:
        monkeypatch.setenv("METABASE_API_KEY_SMP", value)

    await _run_turn(turn, _settings(tmp_path), slack)

    assert processes.launches == []
    if turn != "first turn":  # the responder's own first-turn notice is covered above
        notices = [post for post in slack.posts if NOT_RUN in post.text]
        assert [(post.channel, post.thread_ts) for post in notices] == [THREAD]


@pytest.mark.parametrize("smp_key", [SMP_KEY, ""], ids=["smp-key-set", "smp-key-missing"])
async def test_other_agents_keep_their_key_unless_listed(
    tmp_path: Path,
    slack: FakeSlack,
    processes: AgentProcesses,
    monkeypatch: pytest.MonkeyPatch,
    smp_key: str,
) -> None:
    monkeypatch.setenv("METABASE_API_KEY_SMP", smp_key)
    monkeypatch.setenv("METABASE_API_KEY_LATER", "later-key")
    monkeypatch.setitem(AGENT_METABASE_KEYS, "later-agent/slack", "METABASE_API_KEY_LATER")
    settings = _settings(tmp_path)
    orchestrator = AgentOrchestrator(settings, _store(settings))

    for number, name in enumerate(("web-health/slack", None, "later-agent/slack")):
        await orchestrator.submit(
            slack,
            channel_id="C123",
            message_ts=f"100.{number}",
            thread_ts=f"100.{number}",
            text="Investigate",
            agent_name=name,
            **OPTIONS,
        )
        await orchestrator.drain()

    assert [launch.env.get("METABASE_API_KEY") for launch in processes.launches] == [
        UG_KEY,
        UG_KEY,
        "later-key",
    ]


# -------------------------------------------------------------------------------- command


@pytest.fixture
def command(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, slack: FakeSlack) -> Any:
    """Run ``sloperator-smp-health`` with live settings and return its exit code."""
    settings = _settings(tmp_path)
    (settings.agent_workspace / "AGENTS.md").write_text("rules", encoding="utf-8")
    cli = tmp_path / "agent-cli"
    cli.write_text("#!/bin/sh\n", encoding="utf-8")
    cli.chmod(0o755)
    for name, value in {
        "SLACK_USER_ID": "UOWNER",
        "SLACK_ALLOWED_CONVERSATION_USERS": "",
        "SLOPERATOR_SLACK_BOT_TOKEN": "xoxb-test",
        "SLOPERATOR_SLACK_BOT_SOCKET_TOKEN_ID": "xapp-test",
        "SLOPERATOR_DEFAULT_AGENT": "claude",
        "SLOPERATOR_AGENT_WORKSPACE": str(settings.agent_workspace),
        "SLOPERATOR_DATABASE_PATH": str(settings.database_path),
        "SLOPERATOR_CLAUDE_CLI": str(cli),
        "SLOPERATOR_CODEX_CLI": str(cli),
        "SMP_HEALTH_MODE": "live",
        "SMP_HEALTH_ALERT_CHANNEL": SMP_CHANNEL,
        "SMP_HEALTH_BOT_ID": SMP_BOT,
        "SMP_HEALTH_TIMEOUT_SECONDS": "1234",
        "SMP_HEALTH_TEST_CHANNEL": TEST_CHANNEL,
        "SMP_HEALTH_CONTEXT_FILE": str(settings.smp_health_context_file),
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("sloperator.operations_store._runtime_database", None)

    async def api_call(_client: object, api_method: str, **request: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for part in ("params", "data", "json"):
            payload.update(request.get(part) or {})
        return slack.respond(api_method, payload)

    monkeypatch.setattr("slack_sdk.web.async_client.AsyncWebClient.api_call", api_call)

    def invoke(*arguments: str) -> int:
        monkeypatch.setattr(sys, "argv", ["sloperator-smp-health", *arguments])
        try:
            run_cli()
        except SystemExit as stop:
            if isinstance(stop.code, str):
                print(stop.code, file=sys.stderr)
                return 1
            return stop.code or 0
        return 0

    return invoke


def _report_file(tmp_path: Path, text: str = REPORT_15) -> str:
    path = tmp_path / "report.txt"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_routing_command_repeats_one_report_in_the_test_destination_only(
    tmp_path: Path, slack: FakeSlack, processes: AgentProcesses, command: Any
) -> None:
    report = _report_file(tmp_path)
    AutomationControls(tmp_path / "automation-controls.json").set_enabled(
        "triggers", "smp-health", False
    )

    assert [command("--report", report), command("--report", report)] == [0, 0]

    assert {post.channel for post in slack.posts} == {TEST_CHANNEL}
    assert slack.writes_to(SMP_CHANNEL) == []
    assert len(slack.roots) == 2
    answers = [post.thread_ts for post in slack.posts if post.text == ANSWER]
    assert answers == [root.ts for root in slack.roots], "each run waits for its own answer"
    assert [launch.env["METABASE_API_KEY"] for launch in processes.launches] == [SMP_KEY] * 2
    runs = EventStore(tmp_path / "events.sqlite3").list_slack_trigger_runs(days=36_500)
    assert [run["trigger"] for run in runs] == ["smp-health"] * 2


def test_reading_command_shows_the_prompt_without_key_slack_or_agent(
    tmp_path: Path,
    slack: FakeSlack,
    processes: AgentProcesses,
    command: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("METABASE_API_KEY_SMP")

    assert command("--report", _report_file(tmp_path), "--show-prompt") == 0

    printed = capsys.readouterr().out
    assert "dollar_refund: 19,547" in printed
    assert CONTEXT in printed
    assert slack.calls == []
    assert processes.launches == []


def test_reading_command_without_critical_alerts_posts_nothing(
    tmp_path: Path,
    slack: FakeSlack,
    processes: AgentProcesses,
    command: Any,
    capfd: pytest.CaptureFixture[str],
) -> None:
    assert command("--report", _report_file(tmp_path, HEADER_15 + REST_15)) == 0

    assert "critical" in "".join(capfd.readouterr()).lower()
    assert slack.posts == []
    assert processes.launches == []


@pytest.mark.parametrize(
    "problem", ["no report", "no file", "no key", "no context", "no context for prompt"]
)
def test_routing_command_fails_clearly(
    tmp_path: Path,
    processes: AgentProcesses,
    command: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    problem: str,
) -> None:
    arguments = ["--report", _report_file(tmp_path)]
    if problem == "no report":
        arguments = []
    elif problem == "no file":
        arguments[1] += ".missing"
    elif problem == "no key":
        monkeypatch.delenv("METABASE_API_KEY_SMP")
    else:
        (tmp_path / "smp_context.md").unlink()
    if problem == "no context for prompt":
        arguments.append("--show-prompt")

    assert command(*arguments) != 0

    message = "".join(capsys.readouterr())
    assert message.strip()
    assert "Traceback" not in message
    assert processes.launches == []


# --------------------------------------------------------------- settings and registration

SMP_SETTINGS = ("MODE", "ALERT_CHANNEL", "BOT_ID", "TIMEOUT_SECONDS", "TEST_CHANNEL")


def _load_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, values: dict[str, str]
) -> Settings:
    for name in (*SMP_SETTINGS, "CONTEXT_FILE", "MENTION_USERS", "CONTEXT_SOURCE"):
        monkeypatch.delenv(f"SMP_HEALTH_{name}", raising=False)
    for name, value in {
        "SLACK_USER_ID": "UOWNER",
        "SLOPERATOR_SLACK_BOT_TOKEN": "xoxb-test",
        "SLOPERATOR_SLACK_BOT_SOCKET_TOKEN_ID": "xapp-test",
        "SLOPERATOR_AGENT_WORKSPACE": str(tmp_path),
        **{f"SMP_HEALTH_{name}": value for name, value in values.items()},
    }.items():
        monkeypatch.setenv(name, value)
    return Settings.from_environment()


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({}, ["off", SMP_CHANNEL, SMP_BOT, 3_600, ""]),
        (
            dict(
                zip(
                    SMP_SETTINGS,
                    ("test", "C0OTHER0001", "B0OTHER0001", "300", TEST_CHANNEL),
                    strict=True,
                )
            ),
            ["test", "C0OTHER0001", "B0OTHER0001", 300, TEST_CHANNEL],
        ),
        ({"MODE": "live", "TIMEOUT_SECONDS": "86400"}, ["live", SMP_CHANNEL, SMP_BOT, 86_400, ""]),
    ],
    ids=["defaults", "shortest", "longest"],
)
def test_settings_load(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, values: dict[str, str], expected: list[Any]
) -> None:
    monkeypatch.delenv("METABASE_API_KEY_SMP")

    settings = _load_settings(monkeypatch, tmp_path, values)

    loaded = [getattr(settings, f"smp_health_{name.lower()}", None) for name in SMP_SETTINGS]
    assert loaded == expected
    assert getattr(settings, "smp_health_context_file", None) == (
        tmp_path / "local_data" / "smp_health" / "smp_context.md"
    )


@pytest.mark.parametrize(
    "values",
    [
        {"MODE": "on"},
        {"ALERT_CHANNEL": "#smp-analytics-monitoring"},
        {"BOT_ID": "U0CPCC04CJH"},
        {"TIMEOUT_SECONDS": "299"},
        {"TIMEOUT_SECONDS": "86401"},
        {"TIMEOUT_SECONDS": "1h"},
        {"TEST_CHANNEL": SMP_CHANNEL},
        {"TEST_CHANNEL": "#smp-analytics-monitoring"},
        {"MENTION_USERS": "U0ANALYST01,@analyst"},
        {"CONTEXT_SOURCE": "context/smp.md"},
        {"TEST_CHANNEL": "C0OTHER0001", "ALERT_CHANNEL": "C0OTHER0001"},
    ],
    ids=lambda values: "-".join(values),
)
def test_settings_reject_invalid_values(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, values: dict[str, str]
) -> None:
    with pytest.raises(ConfigurationError):
        _load_settings(monkeypatch, tmp_path, values)


def test_surface_admin_lists_the_trigger_last_with_mode_and_prompt(tmp_path: Path) -> None:
    missing = tmp_path / "absent.md"
    entries = {
        mode: _slack_trigger_definitions(
            _settings(tmp_path, smp_health_mode=mode, smp_health_context_file=missing)
        )[-1]
        for mode in ("test", "live")
    }

    entry = entries["live"]
    assert entry["key"] == "smp-health"
    assert entry["channel_id"] == SMP_CHANNEL
    assert AUTOMATED_RESPONSE_STYLE.strip() in entry["prompt"]
    assert SMP_KEY not in repr(entry)
    shown = {mode: repr({**item, "prompt": ""}) for mode, item in entries.items()}
    assert shown["live"] != shown["test"]
    assert "live" in shown["live"]


def test_surface_calendar_and_digest_recognise_smp_runs(tmp_path: Path) -> None:
    store = _store(_settings(tmp_path))
    store.prepare_agent_request(TEST_CHANNEL, f"{TS}:smp-health-analysis", NEXT_TS)
    assert [run["trigger"] for run in store.list_slack_trigger_runs()] == ["smp-health"]

    shaped = _slack_session_item(
        {
            "channel_id": TEST_CHANNEL,
            "channel_name": "bot-tests",
            "thread_ts": NEXT_TS,
            "status": "idle",
            "turn_count": 1,
            "agent_name": "smp-health/slack",
        }
    )
    assert shaped is not None
    assert "SMP" in shaped[1].title
