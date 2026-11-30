from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sloperator.agents import HeadlessAgentRun
from sloperator.automated_session_policy import LOCAL_CONFLUENCE_USER_DIRECTORY
from sloperator.config import Settings
from sloperator.experiment_analytics_planner import (
    PREPARATION_PROMPT,
    InvalidAnalyticsResult,
    normalize_review_notification,
    review_prompt,
    review_result_validator,
    run_once,
)
from sloperator.experiment_design_selector import DesignCandidate

CANDIDATE = DesignCandidate(
    task_key="UMN-13002",
    epic_key="UMN-13000",
    pitch_key="UMN-13001",
    task_created_at="2026-09-03T10:00:02+00:00",
    pitch_reviewed_at="2026-09-04T09:00:00+00:00",
    project_page_id="838613487",
)


def test_prompts_use_analytics_skill_service_accounts_and_owner_session() -> None:
    prompt = review_prompt(CANDIDATE.task_key, CANDIDATE.epic_key, CANDIDATE.project_page_id)
    assert "ug-analytics-spec-writer" in PREPARATION_PROMPT
    assert "AUTOMATED RESPONSE STYLE" in PREPARATION_PROMPT
    assert "AUTOMATED ATLASSIAN IDENTITY" in PREPARATION_PROMPT
    assert LOCAL_CONFLUENCE_USER_DIRECTORY in PREPARATION_PROMPT
    assert LOCAL_CONFLUENCE_USER_DIRECTORY in prompt
    assert "`Аналитика`" in PREPARATION_PROMPT
    assert "`Визуализация и копирайты`" in PREPARATION_PROMPT
    assert "responsible author" in prompt
    assert "Never describe yourself as merely a reviewer" in prompt
    assert "838613487" in prompt


async def test_two_pass_pipeline_uses_analytics_jobs_and_attaches_reviewer(monkeypatch) -> None:
    validator = AsyncMock(return_value=CANDIDATE)
    monkeypatch.setattr("sloperator.experiment_analytics_planner.select_from_jira", validator)
    notification = (
        "<@UONE> [UMN-13002](https://mu--se.atlassian.net/browse/UMN-13002) — "
        "analytics specification is ready. Please check."
    )
    runs = [
        HeadlessAgentRun("claude", "opus", "review-session",
                           "EXPERIMENT_TASK_STARTED: UMN-13002 | UMN-13000 | UMN-13001"),
        HeadlessAgentRun(
            "claude",
            "opus",
            "prepare-session",
            "ANALYTICS_PREPARED: UMN-13002 | UMN-13000",
        ),
        HeadlessAgentRun("claude", "opus", "review-session", notification),
    ]
    client = SimpleNamespace(
        chat_postMessage=AsyncMock(return_value={"channel": "CANALYTICS", "ts": "100.1"})
    )
    agent = SimpleNamespace(execute_once=AsyncMock(side_effect=runs), attach_session=AsyncMock())
    settings = Settings(
        slack_user_id="UOWNER",
        bot_token="xoxb-test",
        app_token="xapp-test",
        experiment_analytics_channel="CANALYTICS",
    )
    selector = AsyncMock(return_value=CANDIDATE)

    assert await run_once(client, agent, settings, selector) == notification
    assert [call.kwargs["job_name"] for call in agent.execute_once.await_args_list] == [
        "experiment-analytics-reviewer",
        "experiment-analytics-preparer",
        "experiment-analytics-reviewer",
    ]
    assert selector.await_count == 1
    validator.assert_awaited_once_with(settings, claimed_task_key=CANDIDATE.task_key)
    assert agent.execute_once.await_args_list[2].kwargs["existing_session_id"] == "review-session"
    assert agent.attach_session.await_args.args[2].session_id == "review-session"


async def test_missing_project_page_stops_analytics_before_start(monkeypatch) -> None:
    from dataclasses import replace

    from sloperator.experiment_design_selector import SelectionError

    client = SimpleNamespace(chat_postMessage=AsyncMock())
    agent = SimpleNamespace(execute_once=AsyncMock())
    settings = Settings(
        slack_user_id="UOWNER", bot_token="xoxb-test", app_token="xapp-test",
        experiment_analytics_channel="CANALYTICS",
    )
    selector = AsyncMock(return_value=replace(CANDIDATE, project_page_id=None))
    resolver = AsyncMock(side_effect=SelectionError("Confluence page 1 could not be read: timeout"))
    monkeypatch.setattr(
        "sloperator.experiment_design_planner.resolve_selected_project_page", resolver
    )

    with pytest.raises(SelectionError, match="could not be read"):
        await run_once(client, agent, settings, selector)

    agent.execute_once.assert_not_awaited()
    client.chat_postMessage.assert_awaited_once()


async def test_analytics_epic_setup_failure_tags_author_and_moves_on(monkeypatch) -> None:
    from dataclasses import replace

    from sloperator.experiment_design_selector import EpicSetupError

    client = SimpleNamespace(chat_postMessage=AsyncMock())
    agent = SimpleNamespace(execute_once=AsyncMock())
    settings = Settings(
        slack_user_id="UOWNER", bot_token="xoxb-test", app_token="xapp-test",
        experiment_analytics_channel="CANALYTICS",
    )
    selector = AsyncMock(side_effect=[replace(CANDIDATE, project_page_id=None), None])
    monkeypatch.setattr(
        "sloperator.experiment_design_planner.resolve_selected_project_page",
        AsyncMock(side_effect=EpicSetupError(
            f"Jira epic {CANDIDATE.epic_key} has no Confluence project-page link."
        )),
    )
    author = AsyncMock(return_value="<@UAUTHOR>")
    monkeypatch.setattr("sloperator.automation_failure.epic_author_mention", author)
    monkeypatch.setattr(
        "sloperator.automation_failure.epic_key_for", AsyncMock(return_value=CANDIDATE.epic_key)
    )

    assert await run_once(client, agent, settings, selector) is None

    author.assert_awaited_once_with(client, settings, CANDIDATE.epic_key)
    text = client.chat_postMessage.await_args.kwargs["markdown_text"]
    assert text.startswith(
        "<@UAUTHOR>, please take a look. Experiment analytics automation failed: "
        f"[{CANDIDATE.task_key}](https://mu--se.atlassian.net/browse/{CANDIDATE.task_key}):"
    )
    assert selector.await_args_list[1].kwargs == {
        "excluded_epic_keys": frozenset({CANDIDATE.epic_key})
    }
    agent.execute_once.assert_not_awaited()


def test_review_notification_rejects_wrong_task() -> None:
    with pytest.raises(InvalidAnalyticsResult):
        normalize_review_notification(
            "Analytics is ready, please check https://mu--se.atlassian.net/browse/UMN-99999",
            CANDIDATE.task_key,
        )


@pytest.mark.parametrize("project", ["Checkout button visibility on low viewports", "Новый экран"])
@pytest.mark.parametrize("review_request", ["посмотрите, пожалуйста", "проверьте, пожалуйста"])
def test_review_notification_accepts_russian_result(project: str, review_request: str) -> None:
    notification = (
        f"<@U02Q5ETBB08> спека аналитики по проекту «{project}» готова и опубликована "
        f"на странице проекта — {review_request}: "
        "<https://mu--se.atlassian.net/browse/UMN-12869|UMN-12869>"
    )
    assert normalize_review_notification(notification, "UMN-12869") == notification
    assert review_result_validator("UMN-12869")(notification)


@pytest.mark.parametrize("text", [
    "Документ готов, посмотрите, пожалуйста",  # Missing analytics subject.
    "Спека аналитики готова",  # Missing review request.
    "Спека аналитики готова, посмотрите https://mu--se.atlassian.net/browse/UMN-99999",
])
def test_review_notification_preserves_validation_guards(text: str) -> None:
    notification = f"{text}: <https://mu--se.atlassian.net/browse/UMN-12869|UMN-12869>"
    assert not review_result_validator("UMN-12869")(notification)


def test_reviewer_starts_and_worker_has_read_only_jira() -> None:
    from sloperator.experiment_analytics_planner import start_prompt

    prompt = start_prompt(CANDIDATE)
    assert "assign the task to that account" in prompt
    assert "transition ID 281" in prompt
    assert "customfield_10312" in prompt
    assert "Jira is read-only for you" in PREPARATION_PROMPT
    assert "transition ID 281" not in PREPARATION_PROMPT


def test_reviewer_prompt_owns_jira_review_metadata_after_comment() -> None:
    prompt = review_prompt("UMN-13024", "UMN-12345", "838613487")
    assert "Only after the comment is successfully added and verified" in prompt
    assert "target status `In Review`" in prompt
    assert "transition ID `181`" in prompt
    assert "Due date" in prompt
    assert "`duedate`" in prompt
    assert "Jira review update failed" in prompt


def test_review_notification_removes_accidental_outer_code_ticks() -> None:
    notification = (
        f"`<@U123> analytics specification is ready in "
        f"<https://mu--se.atlassian.net/browse/{CANDIDATE.task_key}|{CANDIDATE.task_key}> "
        "— please check it.`"
    )

    assert normalize_review_notification(notification, CANDIDATE.task_key) == notification[1:-1]


@pytest.mark.parametrize("kind", ["design", "analytics"])
def test_all_agent_phases_use_issue_checks_and_scheduler_context(kind: str) -> None:
    from importlib import import_module

    from sloperator.jira_agent_policy import ISSUE_SELECTION_POLICY

    planner = import_module(f"sloperator.experiment_{kind}_planner")
    prompts = [
        planner.start_prompt(CANDIDATE),
        planner.preparation_prompt(CANDIDATE),
        planner.review_prompt(
            CANDIDATE.task_key, CANDIDATE.epic_key, CANDIDATE.project_page_id
        ),
    ]
    for prompt in prompts:
        assert ISSUE_SELECTION_POLICY in prompt
        assert "Read its current board configuration and filter" not in prompt
        assert "Derive eligibility from board columns" not in prompt
        assert "Derive status eligibility from the board columns" not in prompt
        assert "AUTOMATED RESPONSE STYLE" in prompt
    for prompt in prompts[:2]:
        assert CANDIDATE.to_json() in prompt


async def test_failed_analytics_task_moves_on_to_the_next(monkeypatch) -> None:
    from dataclasses import replace

    failed = replace(CANDIDATE, task_key="UMN-14643", epic_key="UMN-14639", pitch_key="UMN-14642")
    monkeypatch.setattr(
        "sloperator.experiment_analytics_planner.select_from_jira",
        AsyncMock(return_value=CANDIDATE),
    )
    monkeypatch.setattr(
        "sloperator.automation_failure.epic_author_mention", AsyncMock(return_value=None)
    )
    monkeypatch.setattr("sloperator.automation_failure.release_task", AsyncMock(return_value=None))
    notification = (
        "<@UONE> [UMN-13002](https://mu--se.atlassian.net/browse/UMN-13002) — "
        "analytics specification is ready. Please check."
    )
    texts = [
        "EXPERIMENT_TASK_STARTED: UMN-14643 | UMN-14639 | UMN-14642",
        "Experiment analytics automation failed: the design section is empty",
        "EXPERIMENT_TASK_STARTED: UMN-13002 | UMN-13000 | UMN-13001",
        "ANALYTICS_PREPARED: UMN-13002 | UMN-13000",
        notification,
    ]
    agent = SimpleNamespace(
        execute_once=AsyncMock(
            side_effect=[HeadlessAgentRun("claude", "opus", "s", text) for text in texts]
        ),
        attach_session=AsyncMock(),
    )
    client = SimpleNamespace(
        chat_postMessage=AsyncMock(return_value={"channel": "CANALYTICS", "ts": "1.1"})
    )
    settings = Settings(
        slack_user_id="UOWNER", bot_token="xoxb-test", app_token="xapp-test",
        experiment_analytics_channel="CANALYTICS",
    )
    selector = AsyncMock(side_effect=[failed, CANDIDATE])

    assert await run_once(client, agent, settings, selector) == notification
    assert selector.await_args_list[1].kwargs == {"excluded_epic_keys": frozenset({"UMN-14639"})}
    first_post = client.chat_postMessage.await_args_list[0].kwargs["markdown_text"]
    assert "UMN-14643" in first_post and "design section is empty" in first_post
