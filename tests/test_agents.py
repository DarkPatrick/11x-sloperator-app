from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sloperator.agents import (
    AGENT_RETRY_DELAYS,
    CLAUDE_INITIAL_INSTRUCTION,
    FINAL_ARTIFACT_RECOVERY_PROMPT,
    INTERIM_RECOVERY_PROMPT,
    PATH_GUARD_RECOVERY_PROMPT,
    REQUIRED_TURN_ARTIFACT_POLICY,
    RESTART_RECOVERY_PROMPT,
    TIME_LIMIT_NOTICE,
    TIMEOUT_RECOVERY_FAILURE_NOTICE,
    TIMEOUT_RECOVERY_PROMPT,
    TURN_ARTIFACT_POLICY,
    ActiveAgentRun,
    AgentAuthenticationError,
    AgentExecutionError,
    AgentInfrastructureError,
    AgentLaunchError,
    AgentOrchestrator,
    AgentRunResult,
    AgentSessionNotFoundError,
    AgentTimeoutError,
    SlackCommunicationLayer,
    authentication_failure_notice,
    extract_artifact,
    fetch_thread_context,
    has_required_deliverable,
    is_authentication_failure,
    is_claude_hook_response,
    is_infrastructure_failure,
    is_reply_path_guard_correction,
    optional_reply_instruction,
    parse_agent_request,
    retry_agent_service_errors,
    run_claude,
    slack_identity_instruction,
    split_slack_message,
    thread_key,
)
from sloperator.automated_session_policy import AUTOMATED_RESPONSE_STYLE
from sloperator.config import Settings
from sloperator.store import AgentSession, EventStore


def test_claude_initial_instruction_references_claude_md() -> None:
    assert "CLAUDE.md" in CLAUDE_INITIAL_INSTRUCTION
    assert "AGENTS.md" not in CLAUDE_INITIAL_INSTRUCTION


async def test_missing_claude_session_is_replaced_without_service_backoff(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    commands: list[list[str]] = []

    async def provider(command, **_kwargs):
        commands.append(command)
        if "--resume" in command:
            return 1, "", "No conversation found with session ID: vanished-session"
        session_id = command[command.index("--session-id") + 1]
        return 0, json.dumps({"result": "Recovered result", "session_id": session_id}), ""

    monkeypatch.setattr("sloperator.agents._run_process", provider)
    database = tmp_path / "events.sqlite3"
    store = EventStore(database)
    store.initialize()
    store.create_agent_session(
        "C123", "100.1", "claude", "claude-opus-5-5", "vanished-session"
    )
    store.cancel_agent_turn("C123", "100.1")
    session = store.get_agent_session("C123", "100.1")
    assert session is not None
    settings = Settings(
        slack_user_id="UOWNER",
        bot_token="xoxb-test",
        app_token="xapp-test",
        agent_workspace=tmp_path,
        database_path=database,
    )

    result = await run_claude(
        settings,
        session,
        "Original request",
        ActiveAgentRun("claude"),
        force_resume=True,
    )

    assert len(commands) == 2
    assert commands[0][commands[0].index("--resume") + 1] == "vanished-session"
    assert "--session-id" in commands[1]
    replacement_id = commands[1][commands[1].index("--session-id") + 1]
    assert replacement_id != "vanished-session"
    assert result.session_id == replacement_id
    assert store.get_agent_session("C123", "100.1").external_session_id == replacement_id


async def test_lock_failure_stops_without_retries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    provider = AsyncMock(
        return_value=(
            1,
            "",
            "flock: cannot open lock file /srv/.git/sloperator-agent.lock: Read-only file system",
        )
    )
    monkeypatch.setattr("sloperator.agents._run_process", provider)
    database = tmp_path / "events.sqlite3"
    store = EventStore(database)
    store.initialize()
    store.create_agent_session("C123", "100.2", "claude", "claude-opus-5-5", None)
    session = store.get_agent_session("C123", "100.2")
    assert session is not None
    settings = Settings(
        slack_user_id="UOWNER",
        bot_token="xoxb-test",
        app_token="xapp-test",
        agent_workspace=tmp_path,
        database_path=database,
    )

    with pytest.raises(AgentLaunchError, match="Read-only file system"):
        await retry_agent_service_errors(
            lambda: run_claude(settings, session, "Audit", ActiveAgentRun("claude")),
            context="test",
            delays=(0, 0),
        )

    provider.assert_awaited_once()


async def test_missing_session_error_bypasses_generic_retries() -> None:
    operation = AsyncMock(side_effect=AgentSessionNotFoundError("gone"))

    with pytest.raises(AgentSessionNotFoundError):
        await retry_agent_service_errors(operation, context="test", delays=(0, 0))

    operation.assert_awaited_once()


def test_automated_slack_style_requires_canonical_communication_docs() -> None:
    assert "context/rules/communication-style.md" in AUTOMATED_RESPONSE_STYLE
    assert "context/slack-emoji-reactions.md" in AUTOMATED_RESPONSE_STYLE


async def test_request_reactions_use_slack_lifecycle_api(
    settings: Settings, tmp_path: Path
) -> None:
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    orchestrator = AgentOrchestrator(settings, store)
    client = AsyncMock()

    assert await orchestrator._set_request_reaction(client, "D123", "100.1", "eyes")
    assert await orchestrator._set_request_reaction(
        client, "D123", "100.1", "eyes", remove=True
    )

    client.reactions_add.assert_awaited_once_with(
        channel="D123", timestamp="100.1", name="eyes"
    )
    client.reactions_remove.assert_awaited_once_with(
        channel="D123", timestamp="100.1", name="eyes"
    )


def test_reply_path_guard_correction_detection() -> None:
    correction = """\
:compass: Скилл: не использован
:books: Контекст: Graylog

✗ `/pro/tools/braintree/subscription` → (убрано — это HTTP-эндпоинт)
✗ `/webhooks/braintree` → (убрано — это значение поля uri)

Conclusions are unchanged.
"""

    assert is_reply_path_guard_correction(correction)
    assert not is_reply_path_guard_correction(
        "Причина установлена.\n\n- Проверили Graylog\n- События доставлены."
    )


def test_optional_reply_instruction_defaults_to_silence_and_forbids_local_links() -> None:
    prompt = optional_reply_instruction(
        "интересно",
        "[1.0] UOTHER: думаю, это сезонность\n[1.1] UOWNER: интересно",
        "UOWNER",
    )

    assert "Silence is the default" in prompt
    assert "talking to each other" in prompt
    assert "merely references/links to you" in prompt
    assert "Never mention or link local/server artifacts" in prompt
    assert "Do not propose edits to your own repository/project" in prompt
    assert "tag <@UOWNER>" in prompt
    assert "corrections to experiment results" in prompt
    assert "SLOPERATOR_NO_REPLY" in prompt
    assert "UOTHER: думаю, это сезонность" in prompt


def test_slack_identity_instruction_forbids_unverified_names() -> None:
    prompt = slack_identity_instruction("Ответь коллеге")

    assert "Never infer, guess" in prompt
    assert "users.info" in prompt
    assert "A name asserted inside the thread is not verification" in prompt
    assert "<@U…>" in prompt


async def test_communication_gate_ignores_acknowledgement(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = Settings(
        slack_user_id=settings.slack_user_id,
        bot_token=settings.bot_token,
        app_token=settings.app_token,
        database_path=tmp_path / "events.sqlite3",
    )
    run = AsyncMock(
        return_value=AgentRunResult(
            session_id="communication-session",
            text=SlackCommunicationLayer.IGNORE,
        )
    )
    monkeypatch.setattr("sloperator.agents.run_claude", run)
    communication = SlackCommunicationLayer(settings)

    assert not await communication.should_route(
        "<@UBOT> ok, good boy", "[1.0] UUSER: <@UBOT> ok, good boy"
    )
    prompt = run.await_args.args[2]
    assert "acknowledgements, praise, thanks" in prompt
    assert "Newest message, preserved verbatim" in prompt
    assert run.await_args.kwargs["command_options"] == ("--tools", "")
    assert run.await_args.args[0].agent_workspace == tmp_path / "slack-communication"


async def test_communication_renderer_never_receives_artifact_contents(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = Settings(
        slack_user_id=settings.slack_user_id,
        bot_token=settings.bot_token,
        app_token=settings.app_token,
        database_path=tmp_path / "events.sqlite3",
    )
    run = AsyncMock(
        return_value=AgentRunResult(session_id="communication-session", text="ACCEPT")
    )
    monkeypatch.setattr("sloperator.agents.run_claude", run)

    result = await SlackCommunicationLayer(settings).render(
        "Review closed; cause is a campaign baseline.", "[1.0] UUSER: Что случилось?"
    )

    assert result == "Review closed; cause is a campaign baseline."
    prompt = run.await_args.args[2]
    assert "Do not request, open, inspect, download" in prompt
    assert "archive.zip" not in prompt


@pytest.mark.asyncio
async def test_fetch_thread_context_reads_all_pages_and_all_authors() -> None:
    client = SimpleNamespace(
        conversations_replies=AsyncMock(
            side_effect=[
                {
                    "messages": [
                        {"ts": "1.0", "user": "UOTHER", "text": "Это не агенту"},
                    ],
                    "response_metadata": {"next_cursor": "next"},
                },
                {
                    "messages": [
                        {"ts": "1.1", "user": "UOWNER", "text": "Что думаешь ты?"},
                    ],
                    "response_metadata": {"next_cursor": ""},
                },
            ]
        ),
        users_info=AsyncMock(
            side_effect=lambda *, user: {
                "user": {"profile": {"display_name": {"UOTHER": "Max", "UOWNER": "Egor"}[user]}}
            }
        ),
    )

    context = await fetch_thread_context(client, "C123", "1.0")

    assert "UOTHER [verified Slack profile: Max]: Это не агенту" in context
    assert "UOWNER [verified Slack profile: Egor]: Что думаешь ты?" in context
    assert client.users_info.await_count == 2
    assert client.conversations_replies.await_count == 2
    assert client.conversations_replies.await_args_list[1].kwargs["cursor"] == "next"


@pytest.fixture
def settings() -> Settings:
    return Settings(
        slack_user_id="U1234567890",
        bot_token="xoxb-test",
        app_token="xapp-test",
    )


def test_parse_agent_request_uses_default(settings: Settings) -> None:
    request = parse_agent_request("Посчитай эксперимент", settings)

    assert request.provider == "claude"
    assert request.model == "claude-opus-5-5"
    assert request.prompt == "Посчитай эксперимент"


def test_parse_agent_request_supports_provider_and_model(settings: Settings) -> None:
    request = parse_agent_request("[codex:gpt-5.6-sol] Проверь код", settings)

    assert request.provider == "codex"
    assert request.model == "gpt-5.6-sol"
    assert request.prompt == "Проверь код"


def test_parse_agent_request_rejects_empty_prompt(settings: Settings) -> None:
    with pytest.raises(ValueError, match="написать запрос"):
        parse_agent_request("[claude:opus]", settings)


def test_thread_key_starts_new_session_for_top_level_message() -> None:
    assert thread_key("100.1", None) == "100.1"
    assert thread_key("100.2", "100.1") == "100.1"


def test_agent_service_retry_delays_grow_to_one_hour() -> None:
    assert AGENT_RETRY_DELAYS == (60, 300, 900, 1_800, 3_600)


@pytest.mark.parametrize(
    "detail",
    (
        "Failed to authenticate: OAuth session expired and could not be refreshed",
        "authentication_failed",
        "initialize failed: 401 Unauthorized",
        "Please run 'codex login'",
    ),
)
def test_provider_authentication_failures_are_recognized(detail: str) -> None:
    assert is_authentication_failure(detail)


def make_claude_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, response: tuple[int, str, str]
) -> tuple[Settings, AgentSession, AsyncMock]:
    """Prepare one Claude session whose CLI process ends with the given response."""
    process = AsyncMock(return_value=response)
    monkeypatch.setattr("sloperator.agents._run_process", process)
    database = tmp_path / "events.sqlite3"
    store = EventStore(database)
    store.initialize()
    store.create_agent_session("C123", "100.1", "claude", "claude-opus-5-5", "s1")
    store.cancel_agent_turn("C123", "100.1")
    session = store.get_agent_session("C123", "100.1")
    assert session is not None
    settings = Settings(
        slack_user_id="UOWNER",
        bot_token="xoxb-test",
        app_token="xapp-test",
        database_path=database,
        agent_workspace=tmp_path,
    )
    return settings, session, process


@pytest.mark.parametrize(
    "answer",
    (
        "Airflow rejects the bridge login: 401 Unauthorized.",
        "ClickHouse rejected the login: Code 516 AUTHENTICATION_FAILED.",
        "Yesterday's log says: No conversation found with session ID: old-session",
    ),
)
async def test_successful_claude_answer_may_quote_a_login_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answer: str
) -> None:
    stdout = json.dumps(
        {"subtype": "success", "is_error": False, "result": answer, "session_id": "s1"}
    )
    settings, session, process = make_claude_run(monkeypatch, tmp_path, (0, stdout, ""))

    result = await run_claude(
        settings, session, "Audit the logs", ActiveAgentRun("claude"), force_resume=True
    )

    assert result.text == answer
    process.assert_awaited_once()


@pytest.mark.parametrize(
    "response",
    (
        (1, "", "Not logged in. Please run /login"),
        (0, "Not logged in. Please run /login", ""),
        (
            1,
            json.dumps({"is_error": True, "result": "Failed to authenticate", "session_id": "s1"}),
            "",
        ),
        (
            0,
            json.dumps({"is_error": True, "result": "Failed to authenticate", "session_id": "s1"}),
            "",
        ),
    ),
)
async def test_failed_claude_run_still_reports_a_lost_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, response: tuple[int, str, str]
) -> None:
    settings, session, _ = make_claude_run(monkeypatch, tmp_path, response)

    with pytest.raises(AgentAuthenticationError):
        await run_claude(
            settings, session, "Audit the logs", ActiveAgentRun("claude"), force_resume=True
        )


async def test_agent_service_errors_retry_with_progressive_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operation = AsyncMock(
        side_effect=(
            AgentExecutionError("overloaded"),
            AgentExecutionError("service unavailable"),
            "completed",
        )
    )
    sleep = AsyncMock()
    monkeypatch.setattr("sloperator.agents.asyncio.sleep", sleep)

    result = await retry_agent_service_errors(
        operation,
        context="test turn",
        delays=(15, 30, 60),
    )

    assert result == "completed"
    assert operation.await_count == 3
    assert [call.args[0] for call in sleep.await_args_list] == [15, 30]


async def test_infrastructure_failure_is_not_retried() -> None:
    operation = AsyncMock(side_effect=AgentInfrastructureError("HTTP 503 Redash"))

    with pytest.raises(AgentInfrastructureError):
        await retry_agent_service_errors(operation, context="test turn", delays=(0, 0))

    assert operation.await_count == 1
    assert is_infrastructure_failure("clickhouse connection refused")


async def test_agent_service_error_is_raised_only_after_all_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operation = AsyncMock(side_effect=AgentExecutionError("unavailable"))
    sleep = AsyncMock()
    monkeypatch.setattr("sloperator.agents.asyncio.sleep", sleep)

    with pytest.raises(AgentExecutionError, match="unavailable"):
        await retry_agent_service_errors(
            operation,
            context="test turn",
            delays=(15, 30),
        )

    assert operation.await_count == 3
    assert [call.args[0] for call in sleep.await_args_list] == [15, 30]


async def test_agent_timeout_is_never_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operation = AsyncMock(side_effect=AgentTimeoutError("limit reached"))
    sleep = AsyncMock()
    monkeypatch.setattr("sloperator.agents.asyncio.sleep", sleep)

    with pytest.raises(AgentTimeoutError, match="limit reached"):
        await retry_agent_service_errors(operation, context="automated trigger")

    operation.assert_awaited_once()
    sleep.assert_not_awaited()


async def test_agent_authentication_failure_is_never_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operation = AsyncMock(side_effect=AgentAuthenticationError("claude", "OAuth session expired"))
    sleep = AsyncMock()
    monkeypatch.setattr("sloperator.agents.asyncio.sleep", sleep)

    with pytest.raises(AgentAuthenticationError, match="OAuth session expired"):
        await retry_agent_service_errors(operation, context="automated trigger")

    operation.assert_awaited_once()
    sleep.assert_not_awaited()


@pytest.mark.parametrize("provider", ("claude", "codex"))
async def test_slack_turn_reports_authentication_failure_immediately(
    provider: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    runner = AsyncMock(side_effect=AgentAuthenticationError(provider, "credentials expired"))
    monkeypatch.setattr(f"sloperator.agents.run_{provider}", runner)
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    settings = Settings(
        slack_user_id="U1234567890",
        bot_token="xoxb-test",
        app_token="xapp-test",
        default_agent=provider,
        agent_workspace=tmp_path,
    )
    post_message = AsyncMock()
    client = SimpleNamespace(chat_postMessage=post_message, files_upload_v2=AsyncMock())
    orchestrator = AgentOrchestrator(settings, store)

    await orchestrator.submit(
        client,
        channel_id="C123",
        message_ts="100.1:analysis",
        thread_ts="100.1",
        text="Investigate",
        show_status=False,
        automated=True,
    )
    await orchestrator.drain()

    runner.assert_awaited_once()
    post_message.assert_awaited_once_with(
        channel="C123",
        thread_ts="100.1",
        text=authentication_failure_notice(provider, "U1234567890"),
    )
    session = store.get_agent_session("C123", "100.1")
    assert session is not None
    assert session.status == "failed"


async def test_headless_authentication_failure_immediately_dms_owner(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    run_claude = AsyncMock(side_effect=AgentAuthenticationError("claude", "OAuth session expired"))
    monkeypatch.setattr("sloperator.agents.run_claude", run_claude)
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    settings = Settings(
        slack_user_id="U1234567890",
        bot_token="xoxb-test",
        app_token="xapp-test",
        agent_workspace=tmp_path,
    )
    client = SimpleNamespace(
        conversations_open=AsyncMock(return_value={"channel": {"id": "D123"}}),
        chat_postMessage=AsyncMock(),
    )
    orchestrator = AgentOrchestrator(settings, store)
    orchestrator.set_notification_client(client)

    with pytest.raises(AgentAuthenticationError):
        await orchestrator.execute_once("Automated work", 5_400)

    run_claude.assert_awaited_once()
    client.conversations_open.assert_awaited_once_with(users="U1234567890")
    client.chat_postMessage.assert_awaited_once_with(
        channel="D123",
        text=authentication_failure_notice("claude", "U1234567890"),
    )


async def test_headless_run_can_override_agent_workspace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    run_claude = AsyncMock(return_value=AgentRunResult(session_id="session-1", text="done"))
    monkeypatch.setattr("sloperator.agents.run_claude", run_claude)
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    default_workspace = tmp_path / "default"
    audit_workspace = tmp_path / "audit"
    settings = Settings(
        slack_user_id="U1234567890",
        bot_token="xoxb-test",
        app_token="xapp-test",
        agent_workspace=default_workspace,
    )
    orchestrator = AgentOrchestrator(settings, store)

    await orchestrator.execute_once(
        "[claude:opus] Audit",
        5_400,
        workspace=audit_workspace,
    )

    run_settings = run_claude.await_args.args[0]
    assert run_settings.agent_workspace == audit_workspace
    assert orchestrator.settings.agent_workspace == default_workspace


async def test_automated_trigger_returns_partial_result_after_timeout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    run_claude = AsyncMock(
        side_effect=(
            AgentTimeoutError("limit reached"),
            AgentRunResult(session_id="session-1", text="Partial verified finding"),
        )
    )
    monkeypatch.setattr("sloperator.agents.run_claude", run_claude)
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    settings = Settings(
        slack_user_id="U1234567890",
        bot_token="xoxb-test",
        app_token="xapp-test",
        agent_workspace=tmp_path,
    )
    post_message = AsyncMock()
    client = SimpleNamespace(chat_postMessage=post_message, files_upload_v2=AsyncMock())
    orchestrator = AgentOrchestrator(settings, store)

    await orchestrator.submit(
        client,
        channel_id="C123",
        message_ts="100.1:analysis",
        thread_ts="100.1",
        text="Investigate",
        show_status=False,
        automated=True,
    )
    await orchestrator.drain()

    assert run_claude.await_count == 2
    assert run_claude.await_args.args[2] == TIMEOUT_RECOVERY_PROMPT
    assert run_claude.await_args.kwargs["force_resume"] is True
    post_message.assert_awaited_once_with(
        channel="C123",
        thread_ts="100.1",
        markdown_text=f"{TIME_LIMIT_NOTICE}\n\nPartial verified finding",
    )


async def test_automated_trigger_keeps_session_resumable_when_partial_recovery_times_out(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    run_claude = AsyncMock(side_effect=AgentTimeoutError("limit reached"))
    monkeypatch.setattr("sloperator.agents.run_claude", run_claude)
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    settings = Settings(
        slack_user_id="U1234567890",
        bot_token="xoxb-test",
        app_token="xapp-test",
        agent_workspace=tmp_path,
    )
    post_message = AsyncMock()
    client = SimpleNamespace(chat_postMessage=post_message, files_upload_v2=AsyncMock())
    orchestrator = AgentOrchestrator(settings, store)

    await orchestrator.submit(
        client,
        channel_id="C123",
        message_ts="100.1:analysis",
        thread_ts="100.1",
        text="Investigate",
        show_status=False,
        automated=True,
    )
    await orchestrator.drain()

    assert run_claude.await_count == 2
    post_message.assert_awaited_once_with(
        channel="C123",
        thread_ts="100.1",
        markdown_text=TIMEOUT_RECOVERY_FAILURE_NOTICE.strip(),
    )
    session = store.get_agent_session("C123", "100.1")
    assert session is not None
    assert session.status == "idle"
    assert session.external_session_id


async def test_interrupted_automated_turn_resumes_same_session_after_restart(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    run_claude = AsyncMock(
        return_value=AgentRunResult(session_id="existing-session", text="Recovered result")
    )
    monkeypatch.setattr("sloperator.agents.run_claude", run_claude)
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    store.prepare_agent_request("C123", "100.1:analysis", "100.1")
    store.create_agent_session("C123", "100.1", "claude", "opus", "existing-session")
    store.cancel_agent_turn("C123", "100.1")
    store.save_durable_agent_run(
        "C123",
        "100.1:analysis",
        "100.1",
        "Original expensive investigation",
        {
            "show_status": False,
            "timeout_seconds": 3_600,
            "disable_link_previews": False,
            "optional_reply": False,
            "require_artifact": False,
            "automated": True,
        },
    )
    store.set_durable_agent_run_status("C123", "100.1:analysis", "interrupted")
    settings = Settings(
        slack_user_id="U1234567890",
        bot_token="xoxb-test",
        app_token="xapp-test",
        agent_workspace=tmp_path,
    )
    post_message = AsyncMock()
    client = SimpleNamespace(chat_postMessage=post_message, files_upload_v2=AsyncMock())
    orchestrator = AgentOrchestrator(settings, store)

    assert await orchestrator.resume_interrupted(client) == 1
    await orchestrator.drain()

    prompt = run_claude.await_args.args[2]
    assert RESTART_RECOVERY_PROMPT in prompt
    assert "Original expensive investigation" in prompt
    assert run_claude.await_args.args[1].external_session_id == "existing-session"
    post_message.assert_awaited_once_with(
        channel="C123", thread_ts="100.1", markdown_text="Recovered result"
    )
    assert store.list_interrupted_durable_agent_runs() == []


async def test_headless_run_is_visible_and_disables_interactive_hooks(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    run_claude = AsyncMock(return_value=AgentRunResult(session_id="session-1", text="Final result"))
    monkeypatch.setattr("sloperator.agents.run_claude", run_claude)
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    orchestrator = AgentOrchestrator(settings, store)

    result = await orchestrator.execute_once("Automated work", 5_400)

    assert result.text == "Final result"
    assert result.run_id is not None
    assert run_claude.await_args.kwargs["environment_overrides"] == {"UG_SKIP_PREFLIGHT": "1"}
    sessions = orchestrator.headless_sessions()
    assert len(sessions) == 1
    assert sessions[0]["headless"] is True
    assert sessions[0]["status"] == "completed"
    assert sessions[0]["active"] is False
    persisted = store.list_scheduled_agent_runs()
    assert persisted[0]["thread_ts"] == result.run_id
    assert [message["text"] for message in persisted[0]["messages"]] == [
        "Automated work",
        "Final result",
    ]

    await orchestrator.attach_session("D123", "100.1", result)

    assert orchestrator.headless_sessions() == []
    assert store.list_scheduled_agent_runs()[0]["thread_ts"] == result.run_id
    assert store.get_agent_session("D123", "100.1") is not None


async def test_headless_terminal_failure_is_persisted_as_failed(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    failure = "Experiment finalisation failed: ClickHouse SESSION_IS_LOCKED"
    run_claude = AsyncMock(return_value=AgentRunResult(session_id="session-1", text=failure))
    monkeypatch.setattr("sloperator.agents.run_claude", run_claude)
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    orchestrator = AgentOrchestrator(settings, store)

    result = await orchestrator.execute_once(
        "Automated work",
        5_400,
        failure_result=lambda text: text.startswith("Experiment finalisation failed:"),
    )

    assert result.text == failure
    assert orchestrator.headless_sessions()[0]["status"] == "failed"
    persisted = store.list_scheduled_agent_runs()[0]
    assert persisted["status"] == "failed"
    assert persisted["last_error"] == failure


async def test_headless_run_ignores_interim_result_and_continues(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    run_claude = AsyncMock(
        side_effect=(
            AgentRunResult(session_id="session-1", text="Work is still running"),
            AgentRunResult(session_id="session-1", text="Final notification"),
        )
    )
    monkeypatch.setattr("sloperator.agents.run_claude", run_claude)
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    orchestrator = AgentOrchestrator(settings, store)

    result = await orchestrator.execute_once(
        "Automated work",
        5_400,
        accept_result=lambda text: text == "Final notification",
    )

    assert run_claude.await_count == 2
    assert run_claude.await_args_list[1].args[2] == INTERIM_RECOVERY_PROMPT
    assert result.text == "Final notification"
    assert store.list_scheduled_agent_runs()[0]["messages"][-1]["text"] == ("Final notification")


async def test_headless_timeout_returns_partial_failure_without_retry(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    run_claude = AsyncMock(
        side_effect=(
            AgentTimeoutError("limit reached"),
            AgentRunResult(session_id="session-1", text="Partial calculation details"),
        )
    )
    monkeypatch.setattr("sloperator.agents.run_claude", run_claude)
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    orchestrator = AgentOrchestrator(settings, store)

    result = await orchestrator.execute_once("Automated work", 5_400)

    assert run_claude.await_count == 2
    assert run_claude.await_args.args[2] == TIMEOUT_RECOVERY_PROMPT
    assert result.text == (
        "Experiment finalisation failed: agent exhausted its work-time limit. "
        "Partial calculation details"
    )


async def test_interrupted_headless_turn_resumes_original_session(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    run_claude = AsyncMock(
        return_value=AgentRunResult(
            session_id="scheduled-session", text="Recovered scheduled result"
        )
    )
    monkeypatch.setattr("sloperator.agents.run_claude", run_claude)
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    store.create_scheduled_agent_run(
        "run-1",
        "experiment-finalizer",
        "claude",
        "opus",
        "scheduled-session",
        "Original cron request",
    )
    store.finish_scheduled_agent_run("run-1", status="interrupted")
    orchestrator = AgentOrchestrator(settings, store)
    orchestrator._active_runs[("scheduled", "run-1")] = ActiveAgentRun("claude")
    # A retained process-control object is not proof that work is still active.
    assert ("scheduled", "run-1") not in orchestrator.active_keys()
    orchestrator._active_runs.clear()

    recovered = await orchestrator.resume_interrupted_headless(5_400)

    assert len(recovered) == 1
    assert recovered[0].run_id == "run-1"
    assert recovered[0].text == "Recovered scheduled result"
    assert run_claude.await_args.args[1].external_session_id == "scheduled-session"
    assert run_claude.await_args.kwargs["force_resume"] is True
    assert RESTART_RECOVERY_PROMPT in run_claude.await_args.args[2]
    pending_publication = store.list_interrupted_scheduled_agent_runs()
    assert pending_publication[0]["status"] == "recovered"
    assert pending_publication[0]["result_text"] == "Recovered scheduled result"


async def test_interrupted_headless_turn_ignores_interim_result_and_continues(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    run_claude = AsyncMock(
        side_effect=(
            AgentRunResult(session_id="scheduled-session", text="Calculation is still running"),
            AgentRunResult(session_id="scheduled-session", text="Final notification"),
        )
    )
    monkeypatch.setattr("sloperator.agents.run_claude", run_claude)
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    store.create_scheduled_agent_run(
        "run-1",
        "experiment-finalizer",
        "claude",
        "opus",
        "scheduled-session",
        "Original cron request",
    )
    store.finish_scheduled_agent_run("run-1", status="interrupted")
    orchestrator = AgentOrchestrator(settings, store)

    recovered = await orchestrator.resume_interrupted_headless(
        5_400,
        accept_result=lambda text: text == "Final notification",
    )

    assert run_claude.await_count == 2
    assert run_claude.await_args_list[1].args[2] == INTERIM_RECOVERY_PROMPT
    assert recovered[0].text == "Final notification"
    assert store.list_interrupted_scheduled_agent_runs()[0]["result_text"] == ("Final notification")


def test_split_slack_message_preserves_all_text() -> None:
    text = "first paragraph\n\n" + ("x" * 100)

    chunks = split_slack_message(text, limit=40)

    assert all(len(chunk) <= 40 for chunk in chunks)
    assert "".join(chunks).replace("\n\n", "") == text.replace("\n\n", "")


async def test_agent_replies_use_standard_markdown_parameter(settings: Settings) -> None:
    post_message = AsyncMock()
    client = SimpleNamespace(chat_postMessage=post_message)
    orchestrator = object.__new__(AgentOrchestrator)
    orchestrator.settings = settings

    await orchestrator._reply(
        client,
        channel_id="C123",
        thread_ts="100.1",
        text="## Result\n\n**Formatted**",
    )

    post_message.assert_awaited_once_with(
        channel="C123",
        thread_ts="100.1",
        markdown_text="## Result\n\n**Formatted**",
    )


async def test_agent_reply_can_disable_link_previews(settings: Settings) -> None:
    post_message = AsyncMock()
    client = SimpleNamespace(chat_postMessage=post_message)
    orchestrator = object.__new__(AgentOrchestrator)
    orchestrator.settings = settings

    await orchestrator._reply(
        client,
        channel_id="D123",
        thread_ts="100.1",
        text="[Project](https://example.com)",
        disable_link_previews=True,
    )

    post_message.assert_awaited_once_with(
        channel="D123",
        thread_ts="100.1",
        markdown_text="[Project](https://example.com)",
        unfurl_links=False,
        unfurl_media=False,
    )


def test_extract_artifact_removes_and_validates_marker(tmp_path) -> None:
    artifact = tmp_path / "output" / "analysis.zip"
    artifact.parent.mkdir()
    artifact.write_bytes(b"zip")

    response, extracted = extract_artifact(
        "Finding\n\nSLOPERATOR_ARTIFACT: output/analysis.zip",
        tmp_path,
    )

    assert response == "Finding"
    assert extracted == artifact


def test_extract_artifact_rejects_paths_outside_workspace(tmp_path) -> None:
    with pytest.raises(ValueError, match="за пределами"):
        extract_artifact(
            "SLOPERATOR_ARTIFACT: ../analysis.zip",
            tmp_path,
        )


def test_reused_analysis_satisfies_artifact_contract_and_becomes_slack_link(
    tmp_path: Path,
) -> None:
    url = "https://ultimate-guitar.slack.com/archives/C0AJKHFHVHV/p1234567890123456"

    response, artifact = extract_artifact(
        f"<@UOWNER>\nSLOPERATOR_REUSE_ANALYSIS: {url}",
        tmp_path,
    )

    assert has_required_deliverable(f"SLOPERATOR_REUSE_ANALYSIS: {url}")
    assert response == f"<@UOWNER>\nПовтор этого же алерта — [открыть существующий разбор]({url})."
    assert artifact is None


def test_reused_analysis_rejects_non_slack_url(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="некорректную Slack-ссылку"):
        extract_artifact(
            "SLOPERATOR_REUSE_ANALYSIS: https://example.com/not-slack",
            tmp_path,
        )


async def test_agent_reply_uploads_artifact_to_same_thread(tmp_path) -> None:
    artifact = tmp_path / "output" / "analysis.zip"
    artifact.parent.mkdir()
    artifact.write_bytes(b"zip")
    post_message = AsyncMock()
    upload = AsyncMock()
    client = SimpleNamespace(chat_postMessage=post_message, files_upload_v2=upload)
    orchestrator = object.__new__(AgentOrchestrator)
    orchestrator.settings = Settings(
        slack_user_id="U1234567890",
        bot_token="xoxb-test",
        app_token="xapp-test",
        agent_workspace=tmp_path,
    )

    orchestrator.store = EventStore(tmp_path / "events.sqlite3")
    orchestrator.store.initialize()

    await orchestrator._reply(
        client,
        channel_id="C123",
        thread_ts="100.1",
        text="Finding\nSLOPERATOR_ARTIFACT: output/analysis.zip",
    )

    post_message.assert_awaited_once_with(
        channel="C123",
        thread_ts="100.1",
        markdown_text="Finding",
    )
    upload.assert_awaited_once_with(
        channel="C123",
        thread_ts="100.1",
        file=artifact,
        filename="analysis.zip",
        title="Артефакты анализа",
    )


async def test_required_artifact_recovers_from_internal_claude_review_note(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    artifact = tmp_path / "output" / "analysis.zip"
    artifact.parent.mkdir()
    artifact.write_bytes(b"zip")
    run_claude = AsyncMock(
        side_effect=(
            AgentRunResult(
                session_id="session-1",
                text="Round-2 approval completed; nothing changes.",
            ),
            AgentRunResult(
                session_id="session-1",
                text="Actual finding\nSLOPERATOR_ARTIFACT: output/analysis.zip",
            ),
        )
    )
    monkeypatch.setattr("sloperator.agents.run_claude", run_claude)
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    settings = Settings(
        slack_user_id="U1234567890",
        bot_token="xoxb-test",
        app_token="xapp-test",
        agent_workspace=tmp_path,
    )
    post_message = AsyncMock()
    upload = AsyncMock()
    client = SimpleNamespace(chat_postMessage=post_message, files_upload_v2=upload)
    orchestrator = AgentOrchestrator(settings, store)

    await orchestrator.submit(
        client,
        channel_id="C123",
        message_ts="100.1:analysis",
        thread_ts="100.1",
        text="Investigate",
        show_status=False,
        require_artifact=True,
    )
    await orchestrator.drain()

    assert run_claude.await_count == 2
    assert run_claude.await_args.args[2] == FINAL_ARTIFACT_RECOVERY_PROMPT
    assert run_claude.await_args.kwargs["force_resume"] is True
    post_message.assert_awaited_once_with(
        channel="C123",
        thread_ts="100.1",
        markdown_text="Actual finding",
    )
    upload.assert_awaited_once()


async def test_slack_turn_recovers_from_reply_path_guard_correction(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    correction = (
        ":compass: Скилл: не использован\n"
        "✗ `/webhooks/braintree` → (убрано — это HTTP-эндпоинт)\n"
        "Conclusions are unchanged."
    )
    run_claude = AsyncMock(
        side_effect=(
            AgentRunResult(session_id="session-1", text=correction),
            AgentRunResult(session_id="session-1", text="Полный исправленный ответ"),
        )
    )
    monkeypatch.setattr("sloperator.agents.run_claude", run_claude)
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    settings = Settings(
        slack_user_id="U1234567890",
        bot_token="xoxb-test",
        app_token="xapp-test",
        agent_workspace=tmp_path,
    )
    post_message = AsyncMock()
    client = SimpleNamespace(chat_postMessage=post_message, files_upload_v2=AsyncMock())
    orchestrator = AgentOrchestrator(settings, store)

    await orchestrator.submit(
        client,
        channel_id="C123",
        message_ts="100.1:followup",
        thread_ts="100.1",
        text="Уточни вывод",
        show_status=False,
    )
    await orchestrator.drain()

    assert run_claude.await_count == 2
    assert run_claude.await_args.args[2] == PATH_GUARD_RECOVERY_PROMPT
    assert run_claude.await_args.kwargs["force_resume"] is True
    assert run_claude.await_args.kwargs["environment_overrides"] == {
        "UG_SKIP_PREFLIGHT": "1"
    }
    post_message.assert_awaited_once_with(
        channel="C123",
        thread_ts="100.1",
        markdown_text="Полный исправленный ответ",
    )


def test_claude_hook_response_uses_transcript_protocol_not_hook_wording(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    transcript = tmp_path / "session-1.jsonl"
    records = [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Draft"}]}},
        {"type": "user", "message": {"content": "Stop hook feedback:\nA new hook protocol."}},
        {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "name": "Read"}]},
        },
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "content": "checked"}]},
        },
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "Hook-owned response"}]},
        },
    ]
    transcript.write_text("\n".join(json.dumps(item) for item in records) + "\n")
    monkeypatch.setattr("sloperator.agents.transcript_directory", lambda workspace: tmp_path)

    assert is_claude_hook_response(tmp_path, "session-1", "Hook-owned response")
    assert not is_claude_hook_response(tmp_path, "session-1", "Draft")


@pytest.mark.parametrize("job_name", [
    "jira-task-worker", "experiment-design-preparer", "experiment-analytics-preparer",
    "experiment-finalizer-preparer", "jira-task-reviewer", "experiment-design-reviewer",
    "experiment-analytics-reviewer", "experiment-finalizer-reviewer",
])
@pytest.mark.parametrize("recover", [False, True])
async def test_jira_role_policy_reaches_provider_even_for_old_requests(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    job_name: str, recover: bool,
) -> None:
    run_claude = AsyncMock(return_value=AgentRunResult(session_id="owner", text="Finished"))
    monkeypatch.setattr("sloperator.agents.run_claude", run_claude)
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    orchestrator = AgentOrchestrator(settings, store)
    old_request = "[claude] Old instruction: post a Jira progress comment before review."
    if recover:
        store.create_scheduled_agent_run("old-run", job_name, "claude", "opus", "owner", old_request)
        store.finish_scheduled_agent_run("old-run", status="interrupted")
        await orchestrator.resume_interrupted_headless(5400, job_name=job_name)
    else:
        await orchestrator.execute_once(old_request, 5400, job_name=job_name)
    prompt = run_claude.await_args.args[2]
    if job_name.startswith(("experiment-design-", "experiment-analytics-")):
        assert "Do not call Jira board" in prompt
        assert "An earlier board API 401 is not a" in prompt
        assert prompt.index("ISSUE-LEVEL SELECTION BOUNDARY") > prompt.index("Old instruction")
    if job_name.endswith(("worker", "preparer")):
        assert "Jira is read-only for you" in prompt
        assert prompt.index("JIRA WORKER BOUNDARY") > prompt.index("Old instruction")
        assert "private handoff" in prompt
    else:
        assert "sole Jira writer" in prompt
        assert "Speak as the person who did the work" in prompt
        assert "Never edit an existing comment" in prompt
        assert "meaning must remain unchanged" in prompt
        assert prompt.index("JIRA RESULT OWNERSHIP") > prompt.index("Old instruction")


@pytest.mark.parametrize("disable_previews", [False, True])
async def test_reply_preserves_native_mentions(settings: Settings, disable_previews: bool) -> None:
    client = SimpleNamespace(chat_postMessage=AsyncMock())
    orchestrator = object.__new__(AgentOrchestrator)
    orchestrator.settings = settings
    await orchestrator._reply(
        client, "C123", "100.1", "<@U0149RHN7D3>\n**Impact:** recovered",
        disable_link_previews=disable_previews,
    )
    expected = {"unfurl_links": False, "unfurl_media": False} if disable_previews else {}
    client.chat_postMessage.assert_awaited_once_with(
        channel="C123", thread_ts="100.1", text="<@U0149RHN7D3>\n*Impact:* recovered",
        **expected,
    )


@pytest.mark.parametrize(
    ("decision", "expected"),
    [
        ("SLOPERATOR_COMMUNICATION_WORK", True),
        ("`SLOPERATOR_COMMUNICATION_WORK`", True),
        (" \n`SLOPERATOR_COMMUNICATION_WORK`\n", True),
        ("SLOPERATOR_COMMUNICATION_IGNORE", False),
        ("`SLOPERATOR_COMMUNICATION_IGNORE`", False),
        ("Do not return SLOPERATOR_COMMUNICATION_WORK", False),
    ],
)
async def test_communication_gate_accepts_inline_code_decisions(
    monkeypatch: pytest.MonkeyPatch, decision: str, expected: bool,
) -> None:
    communication = object.__new__(SlackCommunicationLayer)
    monkeypatch.setattr(communication, "_run", AsyncMock(return_value=decision))
    assert await communication.should_route(
        "&gt; Cloudflare's override rules changed\nа пруфы есть?",
        "[1.0] UBOT: Cloudflare's override rules changed",
    ) is expected


@pytest.mark.parametrize("requested", [False, True])
async def test_followup_updated_archive_requires_current_file_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, requested: bool,
) -> None:
    async def worker(*args, **kwargs):
        (tmp_path / "rev2.zip").write_bytes(b"updated report and old evidence")
        return AgentRunResult(
            session_id="existing-session",
            text="Corrected claim. Report updated.\nSLOPERATOR_ARTIFACT: rev2.zip",
        )

    monkeypatch.setattr("sloperator.agents.run_claude", worker)
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    store.create_agent_session("C123", "100.1", "claude", "opus", "existing-session")
    store.finish_agent_turn("C123", "100.1", "existing-session")
    settings = Settings(
        slack_user_id="U1234567890", bot_token="xoxb-test", app_token="xapp-test",
        agent_workspace=tmp_path,
    )
    communication = SimpleNamespace(
        attachment_requested=AsyncMock(return_value=requested),
        render=AsyncMock(return_value="Corrected claim."),
    )
    orchestrator = AgentOrchestrator(settings, store, communication=communication)
    client = SimpleNamespace(chat_postMessage=AsyncMock(), files_upload_v2=AsyncMock())
    await orchestrator.submit(
        client, channel_id="C123", message_ts="100.2", thread_ts="100.1",
        text="Send the corrected report" if requested else "а пруфы есть?",
        show_status=False,
    )
    await orchestrator.drain()
    communication.attachment_requested.assert_awaited_once()
    assert client.files_upload_v2.await_count == int(requested)
    if not requested:
        assert "No attachment will be sent" in (
            communication.render.await_args.kwargs["output_requirements"]
        )
    client.chat_postMessage.assert_awaited_once_with(
        channel="C123", thread_ts="100.1", markdown_text="Corrected claim."
    )


@pytest.mark.parametrize("answer", [
    "Могу сократить Comments — скажи, и сокращу.",
    "Я не проверял эти решения в коде. Причина пока не установлена.",
    "Если подтвердите, изменю страницу. Пока изменений нет.",
])
async def test_completion_gate_preserves_author_words(monkeypatch, answer):
    gate = object.__new__(SlackCommunicationLayer)
    monkeypatch.setattr(gate, "_run", AsyncMock(return_value="ACCEPT"))
    assert await gate.render("🧭 Скилл: internal\n📚 Контекст: internal\n\n" + answer, "") == answer


@pytest.mark.parametrize("decision", ["Сокращу Comments.", "RETURN_TO_WORKER", "", "ACCEPT\nСделано"])
async def test_completion_gate_cannot_publish_generated_text(monkeypatch, decision):
    gate = object.__new__(SlackCommunicationLayer)
    monkeypatch.setattr(gate, "_run", AsyncMock(return_value=decision))
    with pytest.raises(AgentExecutionError):
        await gate.render("Могу сократить — скажи, и сокращу.", "")


async def test_completion_gate_rejection_carries_its_reason(monkeypatch):
    gate = object.__new__(SlackCommunicationLayer)
    monkeypatch.setattr(
        gate, "_run", AsyncMock(return_value="RETURN_TO_WORKER: asks a team to check the code")
    )
    with pytest.raises(AgentExecutionError) as error:
        await gate.render("Скорее всего C, но это не проверить.", "")
    assert error.value.reason == "asks a team to check the code"
    assert "asks a team to check the code" in str(error.value)


async def test_completion_rejection_resumes_author_before_publication(monkeypatch, tmp_path):
    worker = AsyncMock(side_effect=[
        AgentRunResult(session_id="same-session", text="Сейчас проверю."),
        AgentRunResult(session_id="same-session", text="Проверил: изменений нет."),
    ])
    monkeypatch.setattr("sloperator.agents.run_claude", worker)
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    settings = Settings(slack_user_id="U1234567890", bot_token="test", app_token="test")
    gate = SimpleNamespace(render=AsyncMock(side_effect=[
        AgentExecutionError("Incomplete"), "Проверил: изменений нет.",
    ]))
    agent = AgentOrchestrator(settings, store, communication=gate)
    client = SimpleNamespace(chat_postMessage=AsyncMock())
    await agent.submit(client, channel_id="C123", message_ts="100.1", thread_ts="100.1",
                       text="Проверь результат", show_status=False)
    await agent.drain()
    assert worker.await_count == 2
    assert worker.await_args.args[1].external_session_id == "same-session"
    assert worker.await_args.kwargs["force_resume"] is True
    client.chat_postMessage.assert_awaited_once_with(
        channel="C123", thread_ts="100.1", markdown_text="Проверил: изменений нет.",
    )


async def test_hook_owned_interim_response_recovers_once_without_rerunning_hooks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    worker = AsyncMock(side_effect=[
        AgentRunResult(session_id="same-session", text="⏳ Проверяю результат…"),
        AgentRunResult(session_id="same-session", text="Готово — метрики совпадают."),
    ])
    monkeypatch.setattr("sloperator.agents.run_claude", worker)
    monkeypatch.setattr("sloperator.agents.is_claude_hook_response", lambda *args: True)
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    settings = Settings(
        slack_user_id="U1234567890",
        bot_token="test",
        app_token="test",
        agent_workspace=tmp_path,
        agent_timeout_seconds=900,
    )
    gate = SimpleNamespace(render=AsyncMock(side_effect=[
        AgentExecutionError("Incomplete"), "Готово — метрики совпадают.",
    ]))
    agent = AgentOrchestrator(settings, store, communication=gate)
    client = SimpleNamespace(chat_postMessage=AsyncMock())

    await agent.submit(
        client,
        channel_id="C123",
        message_ts="100.1",
        thread_ts="100.1",
        text="Исправь метрики",
        show_status=False,
    )
    await agent.drain()

    assert worker.await_count == 2
    assert worker.await_args.args[0].agent_timeout_seconds == 300
    assert worker.await_args.kwargs["environment_overrides"] == {"UG_SKIP_PREFLIGHT": "1"}
    client.chat_postMessage.assert_awaited_once_with(
        channel="C123", thread_ts="100.1", markdown_text="Готово — метрики совпадают.",
    )


async def test_completion_repeated_rejection_fails_without_publishing_draft(monkeypatch, tmp_path):
    worker = AsyncMock(return_value=AgentRunResult("same-session", "Сейчас проверю."))
    monkeypatch.setattr("sloperator.agents.run_claude", worker)
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    settings = Settings(slack_user_id="U1234567890", bot_token="test", app_token="test")

    async def reject(*args, **kwargs):
        assert store.get_agent_session("C123", "100.1").status != "idle"
        raise AgentExecutionError("Incomplete")

    agent = AgentOrchestrator(settings, store, communication=SimpleNamespace(render=reject))
    client = SimpleNamespace(chat_postMessage=AsyncMock())
    await agent.submit(client, channel_id="C123", message_ts="100.1", thread_ts="100.1",
                       text="Проверь результат", show_status=False)
    await agent.drain()
    assert worker.await_count == 3
    assert store.get_agent_session("C123", "100.1").status == "failed"
    client.chat_postMessage.assert_awaited_once()
    assert "Сейчас проверю" not in str(client.chat_postMessage.await_args)


async def test_rejected_reuse_recovery_demands_and_sends_required_artifact(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def recovered(*args, **kwargs):
        (tmp_path / "fresh.zip").write_bytes(b"fresh evidence")
        return AgentRunResult(
            session_id="same-session",
            text="Всплеск — краулер.\nSLOPERATOR_ARTIFACT: fresh.zip",
        )

    calls = iter([
        AgentRunResult(
            session_id="same-session",
            text="SLOPERATOR_REUSE_ANALYSIS: https://mu--se.slack.com/archives/C06FADPMGKT/p1",
        ),
    ])

    async def run(*args, **kwargs):
        try:
            return next(calls)
        except StopIteration:
            return await recovered()

    run_mock = AsyncMock(side_effect=run)
    monkeypatch.setattr("sloperator.agents.run_claude", run_mock)
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    settings = Settings(
        slack_user_id="U1234567890", bot_token="test", app_token="test",
        agent_workspace=tmp_path,
    )
    gate = SimpleNamespace(render=AsyncMock(side_effect=[
        AgentExecutionError("Reused thread is older than the alert"), "Всплеск — краулер.",
    ]))
    agent = AgentOrchestrator(settings, store, communication=gate)
    client = SimpleNamespace(chat_postMessage=AsyncMock(), files_upload_v2=AsyncMock())
    await agent.submit(
        client, channel_id="C123", message_ts="100.1", thread_ts="100.1",
        text="Разбери алерт", show_status=False, require_artifact=True,
    )
    await agent.drain()
    recovery_prompt = run_mock.await_args.args[2]
    assert "No attachment will be sent" not in recovery_prompt
    assert "SLOPERATOR_ARTIFACT:" in recovery_prompt
    assert gate.render.await_args.kwargs["output_requirements"] == ""
    client.files_upload_v2.assert_awaited_once()


async def test_required_artifact_text_only_answer_is_asked_to_package_evidence(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    async def packaged(*args, **kwargs):
        (tmp_path / "evidence.zip").write_bytes(b"zip")
        return AgentRunResult(
            session_id="session-1",
            text="Ложная тревога: бот-трафик.\nSLOPERATOR_ARTIFACT: evidence.zip",
        )

    calls = iter([
        AgentRunResult(session_id="session-1", text="Ложная тревога: бот-трафик."),
    ])

    async def run(*args, **kwargs):
        try:
            return next(calls)
        except StopIteration:
            return await packaged()

    run_claude = AsyncMock(side_effect=run)
    monkeypatch.setattr("sloperator.agents.run_claude", run_claude)
    store = EventStore(tmp_path / "events.sqlite3")
    store.initialize()
    settings = Settings(
        slack_user_id="U1234567890",
        bot_token="xoxb-test",
        app_token="xapp-test",
        agent_workspace=tmp_path,
    )
    post_message = AsyncMock()
    upload = AsyncMock()
    client = SimpleNamespace(chat_postMessage=post_message, files_upload_v2=upload)
    orchestrator = AgentOrchestrator(settings, store)

    await orchestrator.submit(
        client,
        channel_id="C123",
        message_ts="100.1:analysis",
        thread_ts="100.1",
        text="Investigate",
        show_status=False,
        require_artifact=True,
    )
    await orchestrator.drain()

    first_prompt = run_claude.await_args_list[0].args[2]
    assert REQUIRED_TURN_ARTIFACT_POLICY.strip() in first_prompt
    assert TURN_ARTIFACT_POLICY.strip() not in first_prompt
    recovery_prompt = run_claude.await_args.args[2]
    assert recovery_prompt == FINAL_ARTIFACT_RECOVERY_PROMPT
    assert "If no archive exists yet, package" in recovery_prompt
    assert "existing archive marker" not in recovery_prompt
    post_message.assert_awaited_once_with(
        channel="C123",
        thread_ts="100.1",
        markdown_text="Ложная тревога: бот-трафик.",
    )
    upload.assert_awaited_once()


def test_slack_worker_prompt_does_not_repeat_the_response_style() -> None:
    from sloperator.automated_session_policy import AUTOMATED_RESPONSE_STYLE, slack_worker_prompt

    plain = slack_worker_prompt("Investigate.")
    carried = slack_worker_prompt(f"{AUTOMATED_RESPONSE_STYLE}\n\nInvestigate.")

    assert plain.count("AUTOMATED RESPONSE STYLE") == 1
    assert carried.count("AUTOMATED RESPONSE STYLE") == 1


def test_agent_prompts_do_not_ask_to_run_the_preflight() -> None:
    from sloperator.automated_session_policy import AUTOMATED_SESSION_REPOSITORY_POLICY

    assert "Do not run `scripts/freshness_preflight.sh`" in AUTOMATED_SESSION_REPOSITORY_POLICY
    assert "run scripts/freshness_preflight.sh" not in CLAUDE_INITIAL_INSTRUCTION
