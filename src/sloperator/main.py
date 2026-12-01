"""Application lifecycle."""

from __future__ import annotations

import asyncio
import logging
import signal
from pathlib import Path
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from typing import Any

from aiohttp import web
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

from sloperator.admin import create_admin_routes
from sloperator.agents import AgentOrchestrator, SlackCommunicationLayer, validate_agent_runtime
from sloperator.airflow_owner_alerts import AirflowOwnerResponder, is_airflow_owner_trigger
from sloperator.archive import periodically_synchronize_archive, synchronize_archive
from sloperator.automation_controls import AutomationControls
from sloperator.automation_error_audit import PROJECT_ROOT, TIMEOUT_SECONDS
from sloperator.automation_error_audit import (
    cancel_task as cancel_automation_error_audit,
)
from sloperator.automation_error_audit import (
    is_final_result as is_automation_error_audit_result,
)
from sloperator.automation_error_audit import (
    publish_run as publish_automation_error_audit,
)
from sloperator.automation_error_audit import (
    run_daily as run_daily_automation_error_audit,
)
from sloperator.bot import create_app
from sloperator.config import ConfigurationError, Settings
from sloperator.crm_finalizer import (
    CRM_SWEEP_JOB_NAME,
    recover_interrupted_crm_runs,
    run_crm_daily,
)
from sloperator.daily_activity_digest import cancel_task as cancel_daily_activity_digest
from sloperator.daily_activity_digest import resume_interrupted as resume_daily_activity_digest
from sloperator.daily_activity_digest import run_weekdays as run_daily_activity_digest
from sloperator.experiment_analytics_planner import (
    InvalidAnalyticsResult,
)
from sloperator.experiment_analytics_planner import cancel_task as cancel_experiment_analytics
from sloperator.experiment_analytics_planner import (
    is_preparation_result as is_analytics_preparation_result,
)
from sloperator.experiment_analytics_planner import (
    is_review_result as is_analytics_review_result,
)
from sloperator.experiment_analytics_planner import (
    parse_preparation_result as parse_analytics_preparation_result,
)
from sloperator.experiment_analytics_planner import (
    publish_failure as publish_analytics_failure,
)
from sloperator.experiment_analytics_planner import (
    publish_notification as publish_experiment_analytics,
)
from sloperator.experiment_analytics_planner import run_daily as run_daily_experiment_analytics
from sloperator.experiment_analytics_planner import run_preparation as run_analytics_preparation
from sloperator.experiment_analytics_planner import (
    run_review as run_analytics_review,
)
from sloperator.experiment_analytics_planner import select_from_jira as select_analytics_from_jira
from sloperator.experiment_analytics_planner import started_candidate as analytics_started_candidate
from sloperator.experiment_analytics_planner import (
    task_key_from_review_result as analytics_task_key_from_review_result,
)
from sloperator.experiment_config_check import (
    ExperimentConfigResponder,
    is_experiment_config_trigger,
)
from sloperator.experiment_design_planner import (
    InvalidDesignResult,
    is_preparation_result,
    is_review_result,
    parse_preparation_result,
    publish_failure,
    run_review,
    select_from_jira,
    task_key_from_review_result,
)
from sloperator.experiment_design_planner import (
    cancel_task as cancel_experiment_design,
)
from sloperator.experiment_design_planner import (
    publish_notification as publish_experiment_design,
)
from sloperator.experiment_design_planner import (
    resolve_selected_project_page as resolve_design_project_page,
)
from sloperator.experiment_design_planner import (
    run_daily as run_daily_experiment_design,
)
from sloperator.experiment_design_planner import (
    run_preparation as run_design_preparation,
)
from sloperator.experiment_design_planner import (
    started_candidate as design_started_candidate,
)
from sloperator.experiment_design_selector import SelectionError
from sloperator.experiment_finalizer import (
    STARTED_RE as FINALIZATION_STARTED_RE,
)
from sloperator.experiment_finalizer import (
    SWEEP_JOB_NAME,
    InvalidFinalizationNotification,
    cancel_task,
    publish_run,
    rerun_interrupted_overdue_sweep,
    run_daily,
)
from sloperator.experiment_finalizer import (
    is_preparation_result as is_finalization_preparation_result,
)
from sloperator.experiment_finalizer import (
    is_reviewer_result as is_finalization_reviewer_result,
)
from sloperator.experiment_finalizer import (
    run_preparation_from_started_run as run_finalization_preparation,
)
from sloperator.experiment_finalizer import (
    run_review as run_finalization_review,
)
from sloperator.health import create_health_app
from sloperator.jira_code_tasks import ORCHESTRATOR_JOB_NAME as CODE_TASK_ORCHESTRATOR_JOB_NAME
from sloperator.jira_code_tasks import TrustedReporters
from sloperator.jira_code_tasks import run_launcher as run_code_task_launcher
from sloperator.jira_code_tasks import run_poll as run_code_task_poll
from sloperator.jira_task_automation import (
    ClaudeUsageAlert,
    JiraTaskCandidate,
)
from sloperator.jira_task_automation import (
    poll_active_tasks as poll_jira_task_automation,
)
from sloperator.jira_task_automation import (
    run_hourly as run_jira_task_automation,
)
from sloperator.operations_store import configure_operations
from sloperator.payment_layer import PaymentLayerResponder, is_payment_layer_trigger
from sloperator.scratch_space import configure_disk_tmp
from sloperator.scratch_space import run_periodic_sweep as run_scratch_sweep
from sloperator.scheduled_jobs import (
    EMBEDDED_SCHEDULED_JOBS,
    EMBEDDED_SCHEDULED_JOBS_BY_JOB_NAME,
)
from sloperator.scheduler_catchup import RecoveryGate, SlotRunner
from sloperator.agent_cost_trend import cancel_task as cancel_agent_cost_trend
from sloperator.agent_cost_trend import run_weekly as run_weekly_agent_cost_trend
from sloperator.mysql_docs_sync import cancel_task as cancel_mysql_docs_sync
from sloperator.mysql_docs_sync import run_weekly as run_weekly_mysql_docs_sync
from sloperator.skill_docs_sync import cancel_task as cancel_skill_docs_sync
from sloperator.skill_docs_sync import run_daily as run_daily_skill_docs_sync
from sloperator.store import EventStore
from sloperator.subscription_flow import (
    SubscriptionFlowResponder,
    is_subscription_flow_event,
)
from sloperator.vpn import VpnError, VpnManager, VpnState

LOGGER = logging.getLogger(__name__)


def configure_logging(level: str) -> None:
    """Configure concise structured-enough server logs."""
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


async def serve(settings: Settings) -> None:
    """Run Socket Mode and the health endpoint until termination."""
    validate_agent_runtime(settings)
    disk_tmp = configure_disk_tmp(settings.database_path.parent / "tmp")
    scratch_sweep_task = asyncio.create_task(
        run_scratch_sweep([disk_tmp, Path("/tmp")]), name="scratch-sweep"
    )
    store = EventStore(settings.database_path)
    await asyncio.to_thread(store.initialize)
    await asyncio.to_thread(store.begin_recovery_epoch)
    configure_operations(settings.database_path)
    recovered = await asyncio.to_thread(store.recover_interrupted_agent_work)
    if recovered:
        LOGGER.warning("Recovered %d interrupted agent session(s)", recovered)
    vpn = VpnManager(settings)
    orchestrator = AgentOrchestrator(
        settings,
        store,
        vpn,
        communication=SlackCommunicationLayer(settings),
    )
    automation_controls = AutomationControls(
        settings.database_path.parent / "automation-controls.json"
    )
    finalizer_job = EMBEDDED_SCHEDULED_JOBS_BY_JOB_NAME["experiment-finalizer"]
    crm_finalizer_job = EMBEDDED_SCHEDULED_JOBS_BY_JOB_NAME["crm-finalizer"]
    experiment_design_job = EMBEDDED_SCHEDULED_JOBS_BY_JOB_NAME["experiment-design-planner"]
    experiment_analytics_job = EMBEDDED_SCHEDULED_JOBS_BY_JOB_NAME[
        "experiment-analytics-planner"
    ]
    error_audit_job = EMBEDDED_SCHEDULED_JOBS_BY_JOB_NAME["automation-error-audit"]
    activity_digest_job = EMBEDDED_SCHEDULED_JOBS_BY_JOB_NAME["daily-activity-digest"]
    skill_docs_job = EMBEDDED_SCHEDULED_JOBS_BY_JOB_NAME["skill-docs-sync"]
    mysql_docs_job = EMBEDDED_SCHEDULED_JOBS_BY_JOB_NAME["mysql-docs-sync"]
    agent_cost_trend_job = EMBEDDED_SCHEDULED_JOBS_BY_JOB_NAME["agent-cost-trend"]
    code_task_job = EMBEDDED_SCHEDULED_JOBS_BY_JOB_NAME["jira-code-tasks"]
    subscription_flow_responder = SubscriptionFlowResponder(settings, store, orchestrator)
    payment_layer_responder = PaymentLayerResponder(settings, store, orchestrator)
    experiment_config_responder = ExperimentConfigResponder(settings, orchestrator)
    airflow_owner_responder = AirflowOwnerResponder(settings, store)
    app = create_app(
        settings,
        store,
        orchestrator,
        vpn,
        subscription_flow_responder=subscription_flow_responder,
        payment_layer_responder=payment_layer_responder,
        automation_controls=automation_controls,
        airflow_owner_responder=airflow_owner_responder,
    )
    orchestrator.set_notification_client(app.client)

    async def handle_new_history_message(
        channel_id: str,
        message: Mapping[str, object],
    ) -> None:
        event = {**message, "channel": channel_id}
        if not automation_controls.disabled(
            "triggers", "subscription-flow"
        ) and is_subscription_flow_event(event, settings):
            await subscription_flow_responder.handle(event, app.client)
        if not automation_controls.disabled(
            "triggers", "payment-layer"
        ) and is_payment_layer_trigger(event, settings):
            await payment_layer_responder.handle(event, app.client)
        if not automation_controls.disabled(
            "triggers", "experiment-config"
        ) and is_experiment_config_trigger(event):
            await experiment_config_responder.handle(event, app.client)
        if not automation_controls.disabled(
            "triggers", "airflow-owner"
        ) and is_airflow_owner_trigger(event, settings):
            await airflow_owner_responder.handle(event, app.client)

    async def handle_jira_abuse(
        task: JiraTaskCandidate,
        comments: list[dict[str, Any]],
    ) -> None:
        await app.client.chat_postMessage(
            channel=settings.slack_user_id,
            text=(f"Инцидент в задаче Jira {task.key}: предпроверка обнаружила возможную prompt-инъекцию или абьюз. "
                  "Новые Jira-кроны приостановлены; задача требует ручной проверки."),
        )

    def pause_jira_automation() -> None:
        automation_controls.set_enabled("crons", "jira-task-automation (sloperator.service)", False)

    async def handle_code_task_abuse(task: Any, comments: list[dict[str, Any]]) -> None:
        await app.client.chat_postMessage(
            channel=settings.slack_user_id,
            text=(f"Инцидент в задаче Jira {task.key} (claude-pr): предпроверка обнаружила "
                  "возможную prompt-инъекцию или абьюз. Jira code tasks приостановлены; "
                  "задача требует ручной проверки."),
        )

    def pause_code_tasks() -> None:
        automation_controls.set_enabled("crons", code_task_job.display_name, False)

    slack_handler = AsyncSocketModeHandler(app, settings.app_token)
    http_app = create_health_app()
    create_admin_routes(http_app, store, orchestrator, app.client, automation_controls)

    async def trigger_experiment_config(request: web.Request) -> web.Response:
        """Accept a local cron handoff after its Slack top-level message is posted."""
        if request.remote not in {"127.0.0.1", "::1"}:
            raise web.HTTPForbidden(text="loopback only")
        try:
            payload = await request.json()
        except (ValueError, TypeError) as error:
            raise web.HTTPBadRequest(text="invalid JSON") from error
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest(text="JSON object required")
        try:
            notified = await experiment_config_responder.review_and_publish(
                payload,
                app.client,
                timeout_seconds=settings.experiment_config_timeout_seconds,
            )
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error)) from error
        return web.json_response({"ok": True, "completed": True, "notified": notified})

    http_app.router.add_post(
        "/internal/experiment-config-check",
        trigger_experiment_config,
    )
    runner = web.AppRunner(http_app, access_log=None)
    stop_event = asyncio.Event()
    archive_task: asyncio.Task[None] | None = None
    vpn_task: asyncio.Task[None] | None = None
    experiment_finalizer_task: asyncio.Task[None] | None = None
    crm_finalizer_task: asyncio.Task[None] | None = None
    experiment_design_task: asyncio.Task[None] | None = None
    experiment_analytics_task: asyncio.Task[None] | None = None
    jira_task_automation_task: asyncio.Task[None] | None = None
    jira_task_poll_task: asyncio.Task[None] | None = None
    code_task_launcher_task: asyncio.Task[None] | None = None
    code_task_poll_task: asyncio.Task[None] | None = None
    automation_error_audit_task: asyncio.Task[None] | None = None
    daily_activity_digest_task: asyncio.Task[None] | None = None
    skill_docs_sync_task: asyncio.Task[None] | None = None
    mysql_docs_sync_task: asyncio.Task[None] | None = None
    agent_cost_trend_task: asyncio.Task[None] | None = None
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    await runner.setup()
    site = web.TCPSite(runner, settings.host, settings.port)

    try:
        await site.start()
        await slack_handler.connect_async()  # type: ignore[no-untyped-call]
        # Scheduler loops start before the recovery chain, which can take most of an hour; the
        # recovery gate keeps a job from racing the recovery of its own interrupted run.
        gate_run_names = {
            job.job_name: job.run_job_names for job in EMBEDDED_SCHEDULED_JOBS
        }
        gate_run_names["experiment-finalizer"] += (SWEEP_JOB_NAME,)
        gate_run_names["crm-finalizer"] += (CRM_SWEEP_JOB_NAME,)
        recovery_gate = await RecoveryGate.snapshot(store, gate_run_names)
        archive_synchronized = asyncio.Event()

        def slot_runner(
            job_name: str,
            ready: Callable[[], Awaitable[Any]] | None = None,
        ) -> SlotRunner:
            return SlotRunner(job_name, store, gate=recovery_gate, ready=ready)

        async def wait_for_jira_recovery() -> None:
            await recovery_gate.wait("jira-task-automation")

        if settings.experiment_finalizer_enabled:
            experiment_finalizer_task = asyncio.create_task(
                run_daily(
                    app.client,
                    orchestrator,
                    settings,
                    lambda: not automation_controls.disabled("crons", finalizer_job.display_name),
                    slots=slot_runner("experiment-finalizer"),
                ),
                name="daily-experiment-finalizer",
            )
        if settings.crm_finalizer_enabled:
            crm_finalizer_task = asyncio.create_task(
                run_crm_daily(
                    app.client,
                    orchestrator,
                    settings,
                    lambda: (
                        not automation_controls.disabled("crons", crm_finalizer_job.display_name)
                    ),
                    slots=slot_runner("crm-finalizer"),
                ),
                name="daily-crm-finalizer",
            )
        if settings.experiment_design_enabled:
            experiment_design_task = asyncio.create_task(
                run_daily_experiment_design(
                    app.client,
                    orchestrator,
                    settings,
                    lambda: (
                        not automation_controls.disabled(
                            "crons", experiment_design_job.display_name
                        )
                    ),
                    slots=slot_runner("experiment-design-planner"),
                ),
                name="daily-experiment-design-planner",
            )
        if settings.experiment_analytics_enabled:
            experiment_analytics_task = asyncio.create_task(
                run_daily_experiment_analytics(
                    app.client,
                    orchestrator,
                    settings,
                    lambda: not automation_controls.disabled(
                        "crons", experiment_analytics_job.display_name
                    ),
                    slots=slot_runner("experiment-analytics-planner"),
                ),
                name="daily-experiment-analytics-planner",
            )
        if settings.jira_task_automation_enabled:
            claude_usage_alert = ClaudeUsageAlert(app.client, settings)
            jira_task_automation_task = asyncio.create_task(
                run_jira_task_automation(
                    settings,
                    orchestrator,
                    lambda: not automation_controls.disabled("crons", "jira-task-automation (sloperator.service)"),
                    handle_jira_abuse,
                    pause_jira_automation,
                    claude_usage_alert,
                    wait_ready=wait_for_jira_recovery,
                ),
                name="hourly-jira-task-automation",
            )
            jira_task_poll_task = asyncio.create_task(
                poll_jira_task_automation(
                    settings, orchestrator,
                    lambda: not automation_controls.disabled("crons", "jira-task-automation (sloperator.service)"),
                    handle_jira_abuse,
                    pause_jira_automation,
                    claude_usage_alert,
                    wait_ready=wait_for_jira_recovery,
                ),
                name="ten-minute-jira-task-poll",
            )
        else:
            LOGGER.warning("Jira task automation is disabled by JIRA_TASK_AUTOMATION_ENABLED")
        if settings.code_task_enabled:
            code_task_usage_alert = ClaudeUsageAlert(app.client, settings)
            trusted_reporters = TrustedReporters(settings, app.client)

            def code_tasks_enabled() -> bool:
                return not automation_controls.disabled("crons", code_task_job.display_name)

            async def wait_for_code_task_recovery() -> None:
                await recovery_gate.wait("jira-code-tasks")

            code_task_launcher_task = asyncio.create_task(
                run_code_task_launcher(
                    settings, orchestrator, trusted=trusted_reporters,
                    enabled=code_tasks_enabled, on_abuse=handle_code_task_abuse,
                    pause=pause_code_tasks, on_usage_error=code_task_usage_alert,
                    wait_ready=wait_for_code_task_recovery,
                ),
                name="ten-minute-code-task-launcher",
            )
            code_task_poll_task = asyncio.create_task(
                run_code_task_poll(
                    settings, orchestrator, trusted=trusted_reporters,
                    enabled=code_tasks_enabled, on_abuse=handle_code_task_abuse,
                    pause=pause_code_tasks, on_usage_error=code_task_usage_alert,
                    wait_ready=wait_for_code_task_recovery,
                ),
                name="ten-minute-code-task-poll",
            )
        else:
            LOGGER.info("Jira code tasks are disabled by CODE_TASK_ENABLED")
        automation_error_audit_task = asyncio.create_task(
            run_daily_automation_error_audit(
                app.client,
                orchestrator,
                settings,
                lambda: not automation_controls.disabled("crons", error_audit_job.display_name),
                slots=slot_runner("automation-error-audit"),
            ),
            name="daily-automation-error-audit",
        )
        daily_activity_digest_task = asyncio.create_task(
            run_daily_activity_digest(
                app.client,
                orchestrator,
                settings,
                store,
                lambda: not automation_controls.disabled(
                    "crons", activity_digest_job.display_name
                ),
                slots=slot_runner("daily-activity-digest", ready=archive_synchronized.wait),
            ),
            name="weekday-daily-activity-digest",
        )
        skill_docs_sync_task = asyncio.create_task(
            run_daily_skill_docs_sync(
                settings,
                lambda: not automation_controls.disabled(
                    "crons", skill_docs_job.display_name
                ),
                slots=slot_runner("skill-docs-sync"),
            ),
            name="daily-skill-docs-sync",
        )
        mysql_docs_sync_task = asyncio.create_task(
            run_weekly_mysql_docs_sync(
                settings,
                lambda: not automation_controls.disabled(
                    "crons", mysql_docs_job.display_name
                ),
                slots=slot_runner("mysql-docs-sync"),
            ),
            name="weekly-mysql-docs-sync",
        )
        agent_cost_trend_task = asyncio.create_task(
            run_weekly_agent_cost_trend(
                app.client,
                settings,
                lambda: not automation_controls.disabled(
                    "crons", agent_cost_trend_job.display_name
                ),
                slots=slot_runner("agent-cost-trend"),
            ),
            name="weekly-agent-cost-trend",
        )
        await orchestrator.resume_interrupted(app.client)
        abandoned_runs = await asyncio.to_thread(store.abandon_stale_scheduled_agent_runs)
        if abandoned_runs:
            LOGGER.warning(
                "Abandoned %d stale unfinished scheduled run(s): %s",
                len(abandoned_runs),
                ", ".join(abandoned_runs),
            )
        # Config checks are not resumed here: the hourly exp-segment timer re-submits every
        # experiment whose review never returned completed, so resuming as well would review and
        # notify twice. Close the orphaned turns instead of leaving them "running".
        orphaned_config_checks = await asyncio.to_thread(
            store.list_interrupted_scheduled_agent_runs, "experiment-config-check"
        )
        for row in orphaned_config_checks:
            await asyncio.to_thread(
                store.finish_scheduled_agent_run,
                str(row["run_id"]),
                status="abandoned",
                last_error="interrupted by a service restart; the exp-segment timer re-submits it",
            )
        if orphaned_config_checks:
            LOGGER.warning(
                "Closed %d interrupted experiment-config-check run(s); the timer re-submits them",
                len(orphaned_config_checks),
            )
        recovered_headless = await orchestrator.resume_interrupted_headless(
            settings.experiment_finalizer_timeout_seconds,
            job_name="experiment-finalizer-reviewer",
            accept_result=is_finalization_reviewer_result,
        )
        for run in recovered_headless:
            try:
                if FINALIZATION_STARTED_RE.fullmatch(run.text.strip()):
                    preparation_exists = await asyncio.to_thread(
                        store.has_scheduled_agent_run_with_prompt_marker,
                        "experiment-finalizer-preparer",
                        run.text.strip(),
                    )
                    if preparation_exists:
                        LOGGER.warning(
                            "Recovered experiment finalizer start already has a preparation; "
                            "skipping duplicate handoff"
                        )
                    else:
                        await run_finalization_preparation(
                            app.client, orchestrator, settings, run
                        )
                else:
                    await publish_run(app.client, orchestrator, settings, run)
            except (InvalidFinalizationNotification, SelectionError) as error:
                LOGGER.error("Recovered experiment finalizer could not continue: %s", error)
                if run.run_id is not None:
                    await asyncio.to_thread(
                        store.finish_scheduled_agent_run,
                        run.run_id,
                        status="failed",
                        external_session_id=run.session_id,
                        result_text=run.text,
                        last_error=repr(error),
                    )
                conversation = await app.client.conversations_open(users=settings.slack_user_id)
                await app.client.chat_postMessage(
                    channel=conversation["channel"]["id"],
                    markdown_text=(
                        f"<@{settings.slack_user_id}> ⚠️ Experiment finalizer остановлен: "
                        "восстановленный запуск не прошёл проверку или вернул нефинальный "
                        "результат. Сервис продолжает работать; задачу нужно запустить повторно."
                    ),
                )
                continue
            if run.run_id is not None:
                await asyncio.to_thread(
                    store.finish_scheduled_agent_run,
                    run.run_id,
                    status="completed",
                    external_session_id=run.session_id,
                    result_text=run.text,
                )
        recovered_finalization_preparations = await orchestrator.resume_interrupted_headless(
            settings.experiment_finalizer_timeout_seconds,
            job_name="experiment-finalizer-preparer",
            accept_result=is_finalization_preparation_result,
        )
        for run in recovered_finalization_preparations:
            try:
                await run_finalization_review(app.client, orchestrator, settings, run.text)
            except InvalidFinalizationNotification as error:
                status = "failed"
                last_error: str | None = repr(error)
            else:
                status = "completed"
                last_error = None
            if run.run_id is not None:
                await asyncio.to_thread(
                    store.finish_scheduled_agent_run, run.run_id, status=status,
                    external_session_id=run.session_id, result_text=run.text,
                    last_error=last_error,
                )
        # Code-task orchestrator turns are not replayed: the ten-minute poll continues each task
        # from its stored phase, so an unfinished run of the previous process is only closed.
        for code_task_run in await asyncio.to_thread(
            store.list_interrupted_scheduled_agent_runs, CODE_TASK_ORCHESTRATOR_JOB_NAME
        ):
            await asyncio.to_thread(
                store.finish_scheduled_agent_run, str(code_task_run["run_id"]),
                status="abandoned",
                last_error="interrupted by a service restart; the code-task poll continues it",
            )
            LOGGER.info("Closed interrupted %s run %s", CODE_TASK_ORCHESTRATOR_JOB_NAME,
                        code_task_run["run_id"])
        await rerun_interrupted_overdue_sweep(orchestrator, store, settings)
        await recover_interrupted_crm_runs(app.client, orchestrator, store, settings)
        for task_job in ("jira-task-worker", "jira-task-reviewer"):
            recovered_task_runs = await orchestrator.resume_interrupted_headless(
                settings.agent_timeout_seconds,
                job_name=task_job,
                accept_result=lambda _text: True,
            )
            if recovered_task_runs:
                LOGGER.info("Recovered %d interrupted %s run(s)", len(recovered_task_runs), task_job)
            # The hourly Jira automation picks the task up again from Jira state; close the
            # recovered turn so it is not handed back on every later restart.
            for run in recovered_task_runs:
                if run.run_id is not None:
                    await asyncio.to_thread(
                        store.finish_scheduled_agent_run,
                        run.run_id,
                        status="completed",
                        external_session_id=run.session_id,
                        result_text=run.text,
                    )
        recovered_design_reviews = await orchestrator.resume_interrupted_headless(
            settings.experiment_design_timeout_seconds,
            job_name="experiment-design-reviewer",
            accept_result=is_review_result,
        )
        for run in recovered_design_reviews:
            try:
                started = design_started_candidate(run.text)
                if started is not None:
                    await run_design_preparation(app.client, orchestrator, settings, started, run.session_id)
                else:
                    task_key = task_key_from_review_result(run.text)
                    await publish_experiment_design(app.client, orchestrator, settings, run, task_key)
            except InvalidDesignResult as error:
                if str(error).startswith("Experiment design automation failed:"):
                    await publish_failure(app.client, settings, str(error))
                status = "failed"
                last_error = repr(error)
            else:
                status = "completed"
                last_error = None
            if run.run_id is not None:
                await asyncio.to_thread(
                    store.finish_scheduled_agent_run,
                    run.run_id,
                    status=status,
                    external_session_id=run.session_id,
                    result_text=run.text,
                    last_error=last_error,
                )
        recovered_design_preparations = await orchestrator.resume_interrupted_headless(
            settings.experiment_design_timeout_seconds,
            job_name="experiment-design-preparer",
            accept_result=is_preparation_result,
        )
        for run in recovered_design_preparations:
            try:
                prepared = parse_preparation_result(run.text)
                if prepared is not None:
                    selected = await select_from_jira(settings, claimed_task_key=prepared[0])
                    if selected is None or prepared != (selected.task_key, selected.epic_key):
                        raise InvalidDesignResult("Recovered claimed task is no longer eligible")
                    project_page_id = selected.project_page_id
                    if project_page_id is None:
                        project_page_id = await resolve_design_project_page(settings, selected)
                    await run_review(
                        app.client,
                        orchestrator,
                        settings,
                        prepared[0],
                        prepared[1],
                        project_page_id,
                    )
            except (InvalidDesignResult, SelectionError) as error:
                if str(error).startswith("Experiment design automation failed:"):
                    await publish_failure(app.client, settings, str(error))
                status = "failed"
                last_error = repr(error)
            else:
                status = "completed"
                last_error = None
            if run.run_id is not None:
                await asyncio.to_thread(
                    store.finish_scheduled_agent_run,
                    run.run_id,
                    status=status,
                    external_session_id=run.session_id,
                    result_text=run.text,
                    last_error=last_error,
                )
        recovered_analytics_reviews = await orchestrator.resume_interrupted_headless(
            settings.experiment_analytics_timeout_seconds,
            job_name="experiment-analytics-reviewer",
            accept_result=is_analytics_review_result,
        )
        for run in recovered_analytics_reviews:
            try:
                started = analytics_started_candidate(run.text)
                if started is not None:
                    await run_analytics_preparation(app.client, orchestrator, settings, started, run.session_id)
                else:
                    task_key = analytics_task_key_from_review_result(run.text)
                    await publish_experiment_analytics(
                        app.client, orchestrator, settings, run, task_key
                    )
            except InvalidAnalyticsResult as error:
                if str(error).startswith("Experiment analytics automation failed:"):
                    await publish_analytics_failure(app.client, settings, str(error))
                status = "failed"
                last_error = repr(error)
            else:
                status = "completed"
                last_error = None
            if run.run_id is not None:
                await asyncio.to_thread(
                    store.finish_scheduled_agent_run,
                    run.run_id,
                    status=status,
                    external_session_id=run.session_id,
                    result_text=run.text,
                    last_error=last_error,
                )
        recovered_analytics_preparations = await orchestrator.resume_interrupted_headless(
            settings.experiment_analytics_timeout_seconds,
            job_name="experiment-analytics-preparer",
            accept_result=is_analytics_preparation_result,
        )
        for run in recovered_analytics_preparations:
            try:
                prepared = parse_analytics_preparation_result(run.text)
                if prepared is not None:
                    selected = await select_analytics_from_jira(settings, claimed_task_key=prepared[0])
                    if selected is None or prepared != (selected.task_key, selected.epic_key):
                        raise InvalidAnalyticsResult("Recovered claimed task is no longer eligible")
                    project_page_id = selected.project_page_id
                    if project_page_id is None:
                        project_page_id = await resolve_design_project_page(settings, selected)
                    await run_analytics_review(
                        app.client,
                        orchestrator,
                        settings,
                        prepared[0],
                        prepared[1],
                        project_page_id,
                    )
            except (InvalidAnalyticsResult, SelectionError) as error:
                if str(error).startswith("Experiment analytics automation failed:"):
                    await publish_analytics_failure(app.client, settings, str(error))
                status = "failed"
                last_error = repr(error)
            else:
                status = "completed"
                last_error = None
            if run.run_id is not None:
                await asyncio.to_thread(
                    store.finish_scheduled_agent_run,
                    run.run_id,
                    status=status,
                    external_session_id=run.session_id,
                    result_text=run.text,
                    last_error=last_error,
                )
        recovered_audits = await orchestrator.resume_interrupted_headless(
            TIMEOUT_SECONDS,
            job_name="automation-error-audit",
            workspace=PROJECT_ROOT,
            accept_result=is_automation_error_audit_result,
        )
        for run in recovered_audits:
            await publish_automation_error_audit(app.client, settings, run)
            if run.run_id is not None:
                await asyncio.to_thread(
                    store.finish_scheduled_agent_run,
                    run.run_id,
                    status="completed",
                    external_session_id=run.session_id,
                    result_text=run.text,
                )
        recovered_digests = await resume_daily_activity_digest(
            app.client,
            orchestrator,
            settings,
            store,
        )
        if recovered_digests:
            LOGGER.info(
                "Recovered and published %d interrupted daily activity digest(s)",
                recovered_digests,
            )
        recovery_gate.release()
        await synchronize_archive(app.client, store, settings.backfill_limit)
        archive_synchronized.set()
        archive_task = asyncio.create_task(
            periodically_synchronize_archive(
                app.client,
                store,
                settings.backfill_limit,
                settings.sync_interval_seconds,
                on_new_message=handle_new_history_message,
            ),
            name="slack-archive-sync",
        )
        if vpn.configured:
            vpn_task = asyncio.create_task(
                _monitor_vpn(app, settings, vpn),
                name="vpn-monitor",
            )
        LOGGER.info(
            "Sloperator started; health http://%s:%d/healthz; admin /admin; archive %s",
            settings.host,
            settings.port,
            store.path,
        )
        await stop_event.wait()
    finally:
        LOGGER.info("Sloperator is shutting down")
        scratch_sweep_task.cancel()
        with suppress(asyncio.CancelledError):
            await scratch_sweep_task
        if archive_task is not None:
            archive_task.cancel()
            with suppress(asyncio.CancelledError):
                await archive_task
        if vpn_task is not None:
            vpn_task.cancel()
            with suppress(asyncio.CancelledError):
                await vpn_task
        await cancel_task(experiment_finalizer_task)
        await cancel_task(crm_finalizer_task)
        await cancel_task(jira_task_automation_task)
        await cancel_task(jira_task_poll_task)
        await cancel_task(code_task_launcher_task)
        await cancel_task(code_task_poll_task)
        await cancel_experiment_design(experiment_design_task)
        await cancel_experiment_analytics(experiment_analytics_task)
        await cancel_automation_error_audit(automation_error_audit_task)
        await cancel_daily_activity_digest(daily_activity_digest_task)
        await cancel_skill_docs_sync(skill_docs_sync_task)
        await cancel_mysql_docs_sync(mysql_docs_sync_task)
        await cancel_agent_cost_trend(agent_cost_trend_task)
        await orchestrator.close()
        await slack_handler.close_async()  # type: ignore[no-untyped-call]
        await runner.cleanup()


async def _monitor_vpn(
    app: AsyncApp,
    settings: Settings,
    vpn: VpnManager,
) -> None:
    """Report unavailable VPN and wait for explicit owner readiness."""
    client = app.client
    ready_notice_sent = False
    waiting_notice_sent = False

    while True:
        try:
            state = await vpn.state()

            if state in {VpnState.STOPPED, VpnState.FAILED} and not ready_notice_sent:
                message = (
                    "VPN сейчас не подключён. Когда будешь готов сразу прислать "
                    "одноразовый код, напиши `vpn ready` или `готов`. "
                    "Только после этого я начну подключение."
                )
                conversation = await client.conversations_open(users=settings.slack_user_id)
                await client.chat_postMessage(
                    channel=conversation["channel"]["id"],
                    text=message,
                )
                ready_notice_sent = True
            elif state is VpnState.WAITING_OTP and not waiting_notice_sent:
                message = (
                    "VPN запущен, LDAP принят. Нужен одноразовый код: "
                    "пришлите сюда 6-8 цифр отдельным сообщением."
                )
                conversation = await client.conversations_open(users=settings.slack_user_id)
                await client.chat_postMessage(
                    channel=conversation["channel"]["id"],
                    text=message,
                )
                waiting_notice_sent = True
            elif state is VpnState.CONNECTED:
                ready_notice_sent = False
                waiting_notice_sent = False
        except VpnError as error:
            LOGGER.error("VPN monitoring failed: %s", type(error).__name__)

        await asyncio.sleep(60)


def run() -> None:
    """CLI entry point."""
    try:
        settings = Settings.from_environment()
    except ConfigurationError as error:
        raise SystemExit(f"Configuration error: {error}") from error

    configure_logging(settings.log_level)
    with suppress(KeyboardInterrupt):
        asyncio.run(serve(settings))


if __name__ == "__main__":
    run()
