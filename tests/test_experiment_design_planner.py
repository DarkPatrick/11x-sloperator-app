from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from sloperator.agents import HeadlessAgentRun
from sloperator.automated_session_policy import LOCAL_CONFLUENCE_USER_DIRECTORY
from sloperator.config import Settings
from sloperator.experiment_design_planner import (
    NO_OP_RESULT,
    PREPARATION_PROMPT,
    InvalidDesignResult,
    is_preparation_result,
    next_run_at,
    normalize_review_notification,
    parse_preparation_result,
    review_prompt,
    run_once,
    task_key_from_review_result,
)
from sloperator.experiment_design_selector import DesignCandidate

SELECTED = DesignCandidate(
    task_key="UMN-12312",
    epic_key="UMN-12310",
    pitch_key="UMN-12311",
    task_created_at="2026-08-01T10:00:30+00:00",
    pitch_reviewed_at="2026-08-31T10:00:00+00:00",
    project_page_id="838613487",
)


def test_next_run_is_weekdays_at_cyprus_wall_clock_and_preserves_dst() -> None:
    friday_after_run = dt.datetime(2026, 7, 31, 13, 0, tzinfo=dt.UTC)
    saturday_before_run = dt.datetime(2026, 8, 1, 10, 0, tzinfo=dt.UTC)

    assert next_run_at(friday_after_run) == dt.datetime(
        2026, 8, 3, 15, 0, tzinfo=ZoneInfo("Asia/Nicosia")
    )
    assert next_run_at(saturday_before_run) == dt.datetime(
        2026, 8, 3, 15, 0, tzinfo=ZoneInfo("Asia/Nicosia")
    )


def test_preparation_prompt_captures_selection_pairing_and_autonomy() -> None:
    assert "[claude]" in PREPARATION_PROMPT
    assert "AUTOMATED RESPONSE STYLE" in PREPARATION_PROMPT
    assert "AUTOMATED ATLASSIAN IDENTITY" in PREPARATION_PROMPT
    assert LOCAL_CONFLUENCE_USER_DIRECTORY in PREPARATION_PROMPT
    assert "pass `--as-bot` on every command" in PREPARATION_PROMPT
    assert "ug-experiment-design-power" in PREPARATION_PROMPT
    assert "cannot\ncommunicate with a human" in PREPARATION_PROMPT
    assert "Project - Hypothesis" in PREPARATION_PROMPT
    assert "paired task named" in PREPARATION_PROMPT
    assert "Визуализация и копирайты" in PREPARATION_PROMPT
    assert "within one hour before or after" in PREPARATION_PROMPT
    assert "one-to-one pairing" in PREPARATION_PROMPT
    assert "Do not call Jira board" in PREPARATION_PROMPT
    assert "No need" in PREPARATION_PROMPT
    assert "now minus one calendar month" in PREPARATION_PROMPT
    assert "Do not use issue `updated`" in PREPARATION_PROMPT
    assert "exactly one modelled scenario" in PREPARATION_PROMPT
    assert "Realistic and Pessimistic" not in PREPARATION_PROMPT
    assert "Reach & Impact" in PREPARATION_PROMPT
    assert "Experiment design" in PREPARATION_PROMPT
    assert "Jira is read-only for you" in PREPARATION_PROMPT
    assert "stops before launching an agent" in PREPARATION_PROMPT
    assert NO_OP_RESULT not in PREPARATION_PROMPT


def test_review_prompt_requires_independent_correction_and_final_actions() -> None:
    prompt = review_prompt("UMN-12312", "UMN-12310", "838613487")
    assert LOCAL_CONFLUENCE_USER_DIRECTORY in prompt
    assert "AUTOMATED ATLASSIAN IDENTITY" in prompt
    assert "pass `--as-bot` on every command" in prompt
    assert "Never fall back to personal" in prompt
    assert "Session ownership after publication" in prompt
    assert "own the final corrected solution" in prompt
    assert "responsible\n  author" in prompt
    assert "Never describe yourself as merely a reviewer" in prompt
    assert "no-human constraint above ends" in prompt

    assert "[claude]" in prompt
    assert "ug-experiment-design-power" in prompt
    assert "review/validation mode" in prompt
    assert "open and run the linked sources" in prompt
    assert "reselected from the remaining queue" in prompt
    assert "UMN-12312" in prompt
    assert "838613487" in prompt
    assert "do not search, enumerate, or fetch other Confluence pages" in prompt
    assert "add one short English comment" in prompt
    assert "transition ID `181`" in prompt
    assert "`duedate`" in prompt
    assert "epic assignee" in prompt
    assert "calculation-task assignee" in prompt
    assert "Do not send Slack messages yourself" in prompt


def test_preparation_result_parser_extracts_unambiguous_marker_from_agent_prose() -> None:
    assert parse_preparation_result(NO_OP_RESULT) is None
    assert parse_preparation_result("DESIGN_PREPARED: UMN-12312 | UMN-12310") == (
        "UMN-12312",
        "UMN-12310",
    )
    assert is_preparation_result("DESIGN_PREPARED: UMN-12312 | UMN-12310")
    assert parse_preparation_result(
        "DESIGN_PREPARED: UMN-12520 | UMN-12517\n\n"
        "🧭 Skill: ug-experiment-design-power\n📚 Context: Data warehouse"
    ) == ("UMN-12520", "UMN-12517")
    assert not is_preparation_result("Still working")
    with pytest.raises(InvalidDesignResult):
        parse_preparation_result("Done")
    with pytest.raises(InvalidDesignResult, match="ambiguous"):
        parse_preparation_result("DESIGN_PREPARED: UMN-1 | UMN-2\nDESIGN_PREPARED: UMN-3 | UMN-4")


async def test_no_candidate_finishes_without_slack_or_second_agent() -> None:
    client = SimpleNamespace(chat_postMessage=AsyncMock())
    agent = SimpleNamespace(
        execute_once=AsyncMock(
            return_value=HeadlessAgentRun(
                provider="claude",
                model="opus",
                session_id="prepare-session",
                text=NO_OP_RESULT,
            )
        ),
        attach_session=AsyncMock(),
    )
    settings = Settings(
        slack_user_id="UOWNER",
        bot_token="xoxb-test",
        app_token="xapp-test",
    )

    selector = AsyncMock(return_value=None)

    assert await run_once(client, agent, settings, selector) is None
    assert agent.execute_once.await_count == 0
    selector.assert_awaited_once_with(settings, excluded_epic_keys=frozenset())
    client.chat_postMessage.assert_not_awaited()


async def test_missing_project_page_stops_before_starting_agents(monkeypatch) -> None:
    from dataclasses import replace

    from sloperator.experiment_design_selector import SelectionError

    client = SimpleNamespace(chat_postMessage=AsyncMock())
    agent = SimpleNamespace(execute_once=AsyncMock(), attach_session=AsyncMock())
    settings = Settings(
        slack_user_id="UOWNER", bot_token="xoxb-test", app_token="xapp-test",
        experiment_design_channel="CDESIGN",
    )
    selector = AsyncMock(return_value=replace(SELECTED, project_page_id=None))
    resolver = AsyncMock(
        side_effect=SelectionError("Confluence page 838613487 could not be read: timeout")
    )
    author = AsyncMock(return_value=None)
    monkeypatch.setattr("sloperator.automation_failure.epic_author_mention", author)
    monkeypatch.setattr(
        "sloperator.experiment_design_planner.resolve_selected_project_page", resolver
    )

    with pytest.raises(SelectionError, match="could not be read"):
        await run_once(client, agent, settings, selector)

    agent.execute_once.assert_not_awaited()
    client.chat_postMessage.assert_awaited_once()
    assert "UMN-12312" in client.chat_postMessage.await_args.kwargs["markdown_text"]
    agent.attach_session.assert_not_awaited()


async def test_epic_setup_failure_mentions_the_epic_author(monkeypatch) -> None:
    from dataclasses import replace

    from sloperator.experiment_design_selector import (
        EpicSetupError,
        JiraRestReader,
        SelectionError,
    )
    from sloperator.slack_identity import DEFAULT_SLACK_MENTION_RESOLVER

    client = SimpleNamespace(chat_postMessage=AsyncMock())
    agent = SimpleNamespace(execute_once=AsyncMock(), attach_session=AsyncMock())
    settings = Settings(
        slack_user_id="UOWNER", bot_token="xoxb-test", app_token="xapp-test",
        experiment_design_channel="CDESIGN", jira_username="bot", jira_api_token="token",
    )
    selector = AsyncMock(side_effect=lambda *_a, **_k: None)
    monkeypatch.setattr(
        "sloperator.experiment_design_planner.resolve_selected_project_page",
        AsyncMock(side_effect=EpicSetupError(
            "Jira epic UMN-12310 links to multiple Confluence pages, and none references the "
            "epic in its header table. Link the epic in the project page header."
        )),
    )
    issue_author = AsyncMock(return_value="Anna Petrova")
    monkeypatch.setattr(JiraRestReader, "issue_author", issue_author)
    monkeypatch.setattr(JiraRestReader, "issue_parent_key", AsyncMock(return_value="UMN-12310"))
    monkeypatch.setattr(
        "sloperator.automation_failure.release_task", AsyncMock(return_value=None)
    )
    lookup = AsyncMock(return_value="UAUTHOR")
    monkeypatch.setattr(DEFAULT_SLACK_MENTION_RESOLVER, "user_id_for_name", lookup)

    async def run() -> str:
        selector.side_effect = [replace(SELECTED, project_page_id=None), None]
        assert await run_once(client, agent, settings, selector) is None
        return client.chat_postMessage.await_args.kwargs["markdown_text"]

    text = await run()
    issue_author.assert_awaited_once_with("UMN-12310")
    lookup.assert_awaited_once_with(client, "Anna Petrova")
    browse = "https://mu--se.atlassian.net/browse"
    assert text.startswith(
        "<@UAUTHOR>, please take a look. Experiment design automation failed: "
        f"[UMN-12312]({browse}/UMN-12312): Jira epic [UMN-12310]({browse}/UMN-12310)"
    )

    # No Slack match keeps the plain name; a Jira failure posts without any author.
    lookup.return_value = None
    assert (await run()).startswith("Anna Petrova, please take a look. Experiment design")
    issue_author.side_effect = SelectionError("Jira GET failed with HTTP 500")
    assert (await run()).startswith("Experiment design automation failed: [UMN-12312]")


async def test_epic_setup_failure_moves_on_to_the_next_task(monkeypatch) -> None:
    from dataclasses import replace

    from sloperator.experiment_design_selector import EpicSetupError

    broken = replace(SELECTED, task_key="UMN-14155", epic_key="UMN-14153", project_page_id=None)
    healthy = replace(SELECTED, project_page_id=None)
    client = SimpleNamespace(chat_postMessage=AsyncMock())
    settings = Settings(
        slack_user_id="UOWNER", bot_token="xoxb-test", app_token="xapp-test",
        experiment_design_channel="CDESIGN",
    )
    selector = AsyncMock(side_effect=[broken, healthy])

    async def resolve(_settings, candidate):
        if candidate.epic_key == "UMN-14153":
            raise EpicSetupError("Jira epic UMN-14153 has no Confluence project-page link.")
        return "838613487"

    monkeypatch.setattr("sloperator.experiment_design_planner.resolve_selected_project_page", resolve)
    monkeypatch.setattr(
        "sloperator.automation_failure.epic_author_mention", AsyncMock(return_value="<@U1>")
    )
    start = HeadlessAgentRun(provider="claude", model="m", session_id="s1", text="stop here")
    agent = SimpleNamespace(execute_once=AsyncMock(return_value=start), attach_session=AsyncMock())

    with pytest.raises(InvalidDesignResult):
        await run_once(client, agent, settings, selector)

    assert selector.await_args_list[1].kwargs == {"excluded_epic_keys": frozenset({"UMN-14153"})}
    client.chat_postMessage.assert_awaited_once()
    assert "UMN-14155" in client.chat_postMessage.await_args.kwargs["markdown_text"]
    # The healthy task reached the reviewer start instead of the run ending on the broken epic.
    agent.execute_once.assert_awaited_once()
    assert "UMN-12312" in agent.execute_once.await_args.args[0]


async def test_failed_task_is_reported_and_the_run_moves_on_to_the_next(monkeypatch) -> None:
    from dataclasses import replace

    failed = replace(SELECTED, task_key="UMN-13943", epic_key="UMN-13941", pitch_key="UMN-13942")
    blocked = replace(SELECTED, task_key="UMN-14603", epic_key="UMN-14599", pitch_key="UMN-14604")
    monkeypatch.setattr(
        "sloperator.experiment_design_planner.select_from_jira", AsyncMock(return_value=SELECTED)
    )
    monkeypatch.setattr(
        "sloperator.automation_failure.epic_author_mention", AsyncMock(return_value=None)
    )
    release = AsyncMock(return_value="To Do")
    monkeypatch.setattr("sloperator.automation_failure.release_task", release)
    notification = (
        "<@UONE> [UMN-12312](https://mu--se.atlassian.net/browse/UMN-12312) — "
        "Reach & Impact and Experiment design are ready. Please check."
    )

    def run(text: str) -> HeadlessAgentRun:
        return HeadlessAgentRun("claude", "opus", "session", text)

    agent = SimpleNamespace(
        execute_once=AsyncMock(side_effect=[
            run("EXPERIMENT_TASK_STARTED: UMN-13943 | UMN-13941 | UMN-13942"),
            run("Experiment design automation failed: page already written by someone else"),
            run("Experiment design automation failed: the pitch has no copy to size"),
            run("EXPERIMENT_TASK_STARTED: UMN-12312 | UMN-12310 | UMN-12311"),
            run("DESIGN_PREPARED: UMN-12312 | UMN-12310"),
            run(notification),
        ]),
        attach_session=AsyncMock(),
    )
    client = SimpleNamespace(
        chat_postMessage=AsyncMock(return_value={"channel": "CDESIGN", "ts": "100.1"})
    )
    settings = Settings(
        slack_user_id="UOWNER", bot_token="xoxb-test", app_token="xapp-test",
        experiment_design_channel="CDESIGN",
    )
    selector = AsyncMock(side_effect=[failed, blocked, SELECTED])

    assert await run_once(client, agent, settings, selector) == notification

    assert [call.kwargs for call in selector.await_args_list] == [
        {"excluded_epic_keys": frozenset()},
        {"excluded_epic_keys": frozenset({"UMN-13941"})},
        {"excluded_epic_keys": frozenset({"UMN-13941", "UMN-14599"})},
    ]
    # The preparation failure and the start failure each reached Slack and released their task.
    posts = [call.kwargs["markdown_text"] for call in client.chat_postMessage.await_args_list]
    assert "UMN-13943" in posts[0] and "someone else" in posts[0]
    assert "UMN-14603" in posts[1] and "no copy" in posts[1]
    assert posts[2] == notification
    assert [call.args[1] for call in release.await_args_list] == ["UMN-13943", "UMN-14603"]


async def test_an_agent_or_protocol_error_still_stops_the_run() -> None:
    selector = AsyncMock(side_effect=[SELECTED, SELECTED])
    agent = SimpleNamespace(
        execute_once=AsyncMock(return_value=HeadlessAgentRun("claude", "opus", "s", "garbage")),
        attach_session=AsyncMock(),
    )
    client = SimpleNamespace(chat_postMessage=AsyncMock())
    settings = Settings(slack_user_id="UOWNER", bot_token="xoxb-test", app_token="xapp-test")

    with pytest.raises(InvalidDesignResult, match="garbage"):
        await run_once(client, agent, settings, selector)

    assert selector.await_count == 1
    client.chat_postMessage.assert_not_awaited()


async def test_task_attempts_are_capped_per_run(monkeypatch) -> None:
    from dataclasses import replace

    from sloperator.experiment_design_planner import MAX_TASK_ATTEMPTS, DesignTaskFailed

    monkeypatch.setattr(
        "sloperator.automation_failure.epic_author_mention", AsyncMock(return_value=None)
    )
    monkeypatch.setattr("sloperator.automation_failure.release_task", AsyncMock(return_value=None))
    candidates = [replace(SELECTED, epic_key=f"UMN-{n}") for n in range(100, 110)]
    selector = AsyncMock(side_effect=candidates)
    agent = SimpleNamespace(
        execute_once=AsyncMock(return_value=HeadlessAgentRun(
            "claude", "opus", "s", "Experiment design automation failed: bad task"
        )),
        attach_session=AsyncMock(),
    )
    client = SimpleNamespace(chat_postMessage=AsyncMock())
    settings = Settings(slack_user_id="UOWNER", bot_token="xoxb-test", app_token="xapp-test")

    with pytest.raises(DesignTaskFailed):
        await run_once(client, agent, settings, selector)

    assert selector.await_count == MAX_TASK_ATTEMPTS
    assert client.chat_postMessage.await_count == MAX_TASK_ATTEMPTS


def test_link_jira_keys_embeds_links_once() -> None:
    from sloperator.automation_failure import link_jira_keys

    base = "https://mu--se.atlassian.net"
    text = (
        "UMN-1: epic `UMN-2`, see https://mu--se.atlassian.net/browse/UMN-3 "
        "and [UMN-4](https://x/browse/UMN-4) <https://y|UMN-5>"
    )
    assert link_jira_keys(text, base + "/") == (
        f"[UMN-1]({base}/browse/UMN-1): epic [UMN-2]({base}/browse/UMN-2), see "
        "https://mu--se.atlassian.net/browse/UMN-3 and [UMN-4](https://x/browse/UMN-4) "
        "<https://y|UMN-5>"
    )


async def test_preparation_then_independent_review_publishes_once(monkeypatch) -> None:
    validator = AsyncMock(return_value=SELECTED)
    monkeypatch.setattr("sloperator.experiment_design_planner.select_from_jira", validator)
    notification = (
        "<@UONE> <@UTWO> "
        "[UMN-12312](https://mu--se.atlassian.net/browse/UMN-12312) — "
        "Reach & Impact and Experiment design are ready. Please check."
    )
    runs = [
        HeadlessAgentRun("claude", "opus", "review-session",
                           "EXPERIMENT_TASK_STARTED: UMN-12312 | UMN-12310 | UMN-12311"),
        HeadlessAgentRun(
            provider="claude",
            model="opus",
            session_id="prepare-session",
            text="DESIGN_PREPARED: UMN-12312 | UMN-12310",
        ),
        HeadlessAgentRun(
            provider="claude",
            model="opus",
            session_id="review-session",
            text=notification,
        ),
    ]
    client = SimpleNamespace(
        chat_postMessage=AsyncMock(return_value={"channel": "CDESIGN", "ts": "100.1"})
    )
    agent = SimpleNamespace(
        execute_once=AsyncMock(side_effect=runs),
        attach_session=AsyncMock(),
    )
    settings = Settings(
        slack_user_id="UOWNER",
        bot_token="xoxb-test",
        app_token="xapp-test",
        experiment_design_channel="CDESIGN",
    )

    selector = AsyncMock(return_value=SELECTED)

    assert await run_once(client, agent, settings, selector) == notification
    assert agent.execute_once.await_count == 3
    start, first, second = agent.execute_once.await_args_list
    assert start.kwargs["job_name"] == "experiment-design-reviewer"
    assert second.kwargs["existing_session_id"] == "review-session"
    assert first.kwargs["job_name"] == "experiment-design-preparer"
    assert second.kwargs["job_name"] == "experiment-design-reviewer"
    assert "UMN-12312" in second.args[0]
    assert "UMN-12311" in first.args[0]
    assert "838613487" in first.args[0]
    assert "838613487" in second.args[0]
    assert selector.await_count == 1
    validator.assert_awaited_once_with(settings, claimed_task_key=SELECTED.task_key)
    client.chat_postMessage.assert_awaited_once_with(
        channel="CDESIGN",
        markdown_text=notification,
        unfurl_links=False,
        unfurl_media=False,
    )
    agent.attach_session.assert_awaited_once()
    assert agent.attach_session.await_args.args[2].session_id == "review-session"


def test_review_notification_rejects_wrong_task_or_verbose_output() -> None:
    with pytest.raises(InvalidDesignResult):
        normalize_review_notification(
            "Please check https://mu--se.atlassian.net/browse/UMN-99999", "UMN-12312"
        )
    assert (
        normalize_review_notification(
            "Internal note\nPlease check "
            "https://mu--se.atlassian.net/browse/UMN-12312\nAudit: done",
            "UMN-12312",
        )
        == "Please check https://mu--se.atlassian.net/browse/UMN-12312"
    )


async def test_changed_start_selection_stops_before_worker() -> None:
    prepared = HeadlessAgentRun(
        provider="claude",
        model="opus",
        session_id="prepare-session",
        text="EXPERIMENT_TASK_STARTED: UMN-99999 | UMN-12310 | UMN-12311",
    )
    client = SimpleNamespace(chat_postMessage=AsyncMock())
    agent = SimpleNamespace(
        execute_once=AsyncMock(return_value=prepared),
        attach_session=AsyncMock(),
    )
    settings = Settings(
        slack_user_id="UOWNER",
        bot_token="xoxb-test",
        app_token="xapp-test",
    )
    selector = AsyncMock(side_effect=[SELECTED, None])

    with pytest.raises(InvalidDesignResult, match="does not match deterministic selection"):
        await run_once(client, agent, settings, selector)

    assert agent.execute_once.await_count == 1
    client.chat_postMessage.assert_not_awaited()


def test_recovered_review_result_extracts_the_linked_task() -> None:
    text = (
        "<@UONE> [UMN-12312](https://mu--se.atlassian.net/browse/UMN-12312) — "
        "design is ready. Please check."
    )

    assert task_key_from_review_result(text) == "UMN-12312"
