"""Daily autonomous preparation and review of one experiment analytics specification."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import replace

from slack_sdk.web.async_client import AsyncWebClient

from sloperator.agents import HeadlessAgentRun
from sloperator.automated_session_policy import (
    AUTOMATED_ATLASSIAN_IDENTITY,
    AUTOMATED_RESPONSE_STYLE,
    AUTOMATED_SESSION_REPOSITORY_POLICY,
    LOCAL_CONFLUENCE_USER_DIRECTORY,
)
from sloperator.automation_failure import address_failure, link_jira_keys
from sloperator.config import Settings
from sloperator.dri_failure_streak import DRI_FAILURE_RULE
from sloperator.experiment_agent_tools import agent_instructions
from sloperator.experiment_design_planner import (
    AgentSubmitter,
    ReportedTaskFailure,
    next_run_at,
    run_task_queue,
)
from sloperator.experiment_design_selector import (
    ANALYTICS_TITLE,
    DesignCandidate,
    JiraRestReader,
    SelectionError,
    select_candidate,
)
from sloperator.jira_agent_policy import (
    ISSUE_SELECTION_POLICY,
    REVIEWER_OWNERSHIP_POLICY,
    REVIEWER_START_POLICY,
    WORKER_JIRA_POLICY,
)
from sloperator.scheduler_catchup import SlotRunner
from sloperator.team_channel import channel_for_task, first_task_key

LOGGER = logging.getLogger(__name__)
NO_OP_RESULT = "No eligible experiment-analytics task was found."
PREPARED_RE = re.compile(r"ANALYTICS_PREPARED: (?P<task>UMN-\d+) \| (?P<epic>UMN-\d+)")
FAILURE_PREFIX = "Experiment analytics automation failed:"
TASK_LINK_RE = re.compile(r"mu--se\.atlassian\.net/browse/(?P<task>UMN-\d+)")

SELECTION_RULES = (
    ISSUE_SELECTION_POLICY
    + "\nSelected task kind: `Аналитика`; "
    "paired prerequisite task: `Визуализация и копирайты`.\n"
)

PREPARATION_PROMPT = f"""\
[claude]
This is the authorised daily autonomous UG experiment-analytics preparation job. You cannot
communicate with a human during this pass: do not ask questions, wait for approval, or offer
choices. Complete the work autonomously and never invent product behaviour or analytics events.

{AUTOMATED_SESSION_REPOSITORY_POLICY}

{AUTOMATED_ATLASSIAN_IDENTITY}

{AUTOMATED_RESPONSE_STYLE}

{DRI_FAILURE_RULE}

{LOCAL_CONFLUENCE_USER_DIRECTORY}

Use the `ug-analytics-spec-writer` skill for the entire workflow, including every required
neighboring skill, reference, source-of-truth check, project-page builder, and post-write
verification. The scheduled job explicitly authorises the Confluence writes required by that skill
for the selected task. Preserve unrelated page content and other iterations.

Sloperator selects the Jira candidate deterministically before launching you. Do not search for or
substitute another candidate. The exact selected keys are appended at runtime.

{SELECTION_RULES}
The reviewer has claimed this exact task; its expected current status is In Progress. Re-check
its issue-level facts and scope without selecting another candidate.

Execution:
1. The reviewer has already started this exact task. Read and verify its In Progress status,
   bot assignee, and Start date; do not change Jira. If the verified start is missing, stop with
   `{FAILURE_PREFIX} Jira start verification failed`.
{WORKER_JIRA_POLICY}
2. Work only with the project page ID supplied below and its matching iteration. Do not search,
   enumerate, fetch, or publish any other Confluence page. If it does not match the selected epic
   and Analytics task, stop with a concise failure instead of searching for a replacement. Build
   and populate the complete analytics specification through `ug-analytics-spec-writer`, using its
   required structure, naming, source validation, implementation details, and verification gates.
   Closed lists come from the code, not from the pitch: every closed list in the specification (the
   surfaces or mechanics a rule applies to, decision values, reasons) must cover every case the
   current product code has. Enumerate them from the app source and the existing event catalog, and
   give a value to every branch where the event fires, including the branch where a pre-existing rule
   of the surface blocks it before the new logic is consulted. Name a list item the code does not
   confirm as an assumption.
3. You are the preparation pass only. Do not comment on Jira, send Slack, or move the task beyond
   In Progress. The final reviewer owns all Jira writes and communication.
4. Re-fetch the page and verify the analytics specification is complete, belongs to the selected
   iteration, and did not remove unrelated content.
5. On success return exactly `ANALYTICS_PREPARED: <Analytics task key> | <epic key>` on one line.
   On failure return one concise line beginning exactly `{FAILURE_PREFIX}`.
"""


def preparation_prompt(candidate: DesignCandidate) -> str:
    context_read = agent_instructions(
        candidate.project_page_id or "", candidate.task_key, candidate.pitch_key, candidate.epic_key
    )
    return f"""{PREPARATION_PROMPT}

Authoritative scheduler selection context:
{candidate.to_json()}
- Analytics task: `{candidate.task_key}`
- paired `Визуализация и копирайты` task: `{candidate.pitch_key}`
- epic: `{candidate.epic_key}`
- project page ID: `{candidate.project_page_id}`

{context_read}

Work only on this exact task, pair, epic, and matching project-page iteration. If any current Jira
fact contradicts the selection, make no writes and return `{FAILURE_PREFIX} selection changed`.
Your success marker must contain `{candidate.task_key} | {candidate.epic_key}`.
"""


def start_prompt(candidate: DesignCandidate) -> str:
    return f"""[claude]
{AUTOMATED_SESSION_REPOSITORY_POLICY}
{AUTOMATED_ATLASSIAN_IDENTITY}
{AUTOMATED_RESPONSE_STYLE}
{DRI_FAILURE_RULE}
{LOCAL_CONFLUENCE_USER_DIRECTORY}
{REVIEWER_OWNERSHIP_POLICY}

Authoritative scheduler selection context:
{candidate.to_json()}

Start only task {candidate.task_key}, paired prerequisite {candidate.pitch_key},
epic {candidate.epic_key}.
{SELECTION_RULES}
{REVIEWER_START_POLICY}
Do not prepare the deliverable in this pass. After verifying the start, return exactly:
EXPERIMENT_TASK_STARTED: {candidate.task_key} | {candidate.epic_key} | {candidate.pitch_key}
On failure return one line starting with {FAILURE_PREFIX}.
"""


def started_candidate(text: str) -> DesignCandidate | None:
    match = re.fullmatch(
        r"EXPERIMENT_TASK_STARTED: (UMN-\d+) \| (UMN-\d+) \| (UMN-\d+)", text.strip()
    )
    if match is None:
        return None
    return DesignCandidate(match[1], match[2], match[3], "", "")


def review_prompt(task_key: str, epic_key: str, project_page_id: str) -> str:
    return f"""\
[claude]
This is the authorised independent review pass for an autonomously prepared UG analytics
specification. During this autonomous pass you cannot communicate with a human. Another agent has
populated the project page for Analytics task `{task_key}` in epic `{epic_key}`. Its authoritative
Confluence page ID is `{project_page_id}`. Independently review only that page, task, and iteration;
do not search, enumerate, or fetch other Confluence pages. If it does not match the task, stop with
a concise failure instead of searching for a replacement. Correct every issue on the bound page.

{agent_instructions(project_page_id, task_key, epic_key)}

{AUTOMATED_SESSION_REPOSITORY_POLICY}

{AUTOMATED_ATLASSIAN_IDENTITY}

{AUTOMATED_RESPONSE_STYLE}

{DRI_FAILURE_RULE}

{LOCAL_CONFLUENCE_USER_DIRECTORY}

{REVIEWER_OWNERSHIP_POLICY}

Use `ug-analytics-spec-writer` in review/validation mode, including all required sources, naming and
coverage checks, page-builder rules, and rendered-page verification. The job authorises necessary
Confluence, Jira comment, and Jira transition writes for this exact task. Verify the specification
from authoritative product and analytics sources; do not trust the first draft merely because it
is already published.
Closed lists come from the code, not from the pitch: every closed list in the specification (the
surfaces or mechanics a rule applies to, decision values, reasons) must cover every case the
current product code has. Enumerate them from the app source and the existing event catalog, and
give a value to every branch where the event fires, including the branch where a pre-existing rule
of the surface blocks it before the new logic is consulted. Name a list item the code does not
confirm as an assumption.

Session ownership after publication:
- On success Sloperator attaches this same session to the Slack notification thread. The no-human
  constraint ends after publication; respond normally to subsequent user messages.
- Own the final corrected analytics specification as the responsible author. Be accountable for
  its event model, properties, triggers, naming, evidence, assumptions, and recommendations.
- Never describe yourself as merely a reviewer or hand responsibility to the preparation agent.
  Re-check sources when challenged and make requested in-scope corrections under the same gates.

Before any write, re-fetch the exact task, epic, pair, and iteration. The claimed task is now
In Progress and must not be reselected from the remaining queue. On recovery, if already In Review
or Done, verify the existing result and avoid duplicate comments or backward transitions;
preserve completed fields. Fail if the task, pair, or scope changed unexpectedly.
{SELECTION_RULES}

After the page is correct and verified:
1. Add one short English Jira comment to `{task_key}` through the repository helper: state that you prepared
   and published the analytics specification and include the page link.
   Re-fetch and verify the comment.
2. Only after the comment is successfully added and verified, transition `{task_key}` to the status
   using transition ID `181` (target status `In Review`) and verify the result. The verified Jira field ID for
   `Due date` is `duedate`; set it to today's date in `YYYY-MM-DD` format. Use the repository Jira helper with
   `--as-bot` for these writes and re-fetch the issue to verify the final status, due date, and the
   comment. If any write or verification fails, return `{FAILURE_PREFIX} Jira review update failed`.
3. Resolve Slack identities for the epic assignee and Analytics-task assignee. Deduplicate mentions,
   never guess ids, and fall back to plain display names when necessary.
4. Do not send Slack yourself. Return exactly one compact Slack-ready line with the mentions/names,
   a link to `{task_key}`, and a statement that the analytics specification is ready asking them to
   check it. No calculations, evidence, transition details, raw URLs, headings, or bullets.

On failure return one concise line beginning exactly `{FAILURE_PREFIX}`.
"""


class InvalidAnalyticsResult(ValueError):
    """The analytics agent returned an unsafe or ambiguous terminal result."""


class AnalyticsTaskFailed(InvalidAnalyticsResult, ReportedTaskFailure):
    """The agent stopped on a problem with the selected task itself and reported it."""


def parse_preparation_result(text: str) -> tuple[str, str] | None:
    stripped = text.strip()
    prepared = {(m.group("task"), m.group("epic")) for m in PREPARED_RE.finditer(stripped)}
    no_op = any(line.strip() == NO_OP_RESULT for line in stripped.splitlines())
    failures = [
        line.strip()
        for line in stripped.splitlines()
        if line.strip().startswith(FAILURE_PREFIX)
    ]
    if bool(prepared) + no_op + bool(failures) > 1 or len(prepared) > 1:
        raise InvalidAnalyticsResult("Preparation agent returned ambiguous terminal markers")
    if no_op:
        return None
    if prepared:
        return next(iter(prepared))
    if failures:
        raise InvalidAnalyticsResult(failures[0])
    raise InvalidAnalyticsResult("Preparation agent returned no valid terminal marker")


def is_preparation_result(text: str) -> bool:
    try:
        parse_preparation_result(text)
    except InvalidAnalyticsResult as error:
        return str(error).startswith(FAILURE_PREFIX)
    return True


def normalize_review_notification(text: str, task_key: str) -> str:
    stripped = text.strip()
    failures = [
        line.strip()
        for line in stripped.splitlines()
        if line.strip().startswith(FAILURE_PREFIX)
    ]
    candidates = {
        line.strip()
        for line in stripped.splitlines()
        if f"browse/{task_key}" in line
        and any(word in line.lower() for word in ("check", "провер", "посмотр"))
    }
    if (failures and candidates) or len(failures) > 1 or len(candidates) > 1:
        raise InvalidAnalyticsResult("Review agent returned ambiguous terminal results")
    if failures:
        return failures[0]
    if not candidates:
        raise InvalidAnalyticsResult("Review agent returned no valid notification")
    result = next(iter(candidates))
    # A one-line notification must never be wrapped in a pair of backticks:
    # Slack renders the entire notification as inline code in that form.
    if result.startswith("`") and result.endswith("`"):
        result = result[1:-1].strip()
    links = set(TASK_LINK_RE.findall(result))
    if (
        links != {task_key}
        or not any(word in result.lower() for word in ("analytics", "аналитик"))
        or "\n" in result
    ):
        raise InvalidAnalyticsResult("Review notification has an invalid task or format")
    return result


def review_result_validator(task_key: str) -> Callable[[str], bool]:
    def validate(text: str) -> bool:
        try:
            normalize_review_notification(text, task_key)
        except InvalidAnalyticsResult:
            return text.strip().startswith(FAILURE_PREFIX)
        return True

    return validate


def task_key_from_review_result(text: str) -> str:
    if text.strip().startswith(FAILURE_PREFIX):
        raise InvalidAnalyticsResult(text.strip())
    match = TASK_LINK_RE.search(text)
    if match is None:
        raise InvalidAnalyticsResult("Recovered reviewer result has no Jira task link")
    task_key = match.group("task")
    normalize_review_notification(text, task_key)
    return task_key


def is_review_result(text: str) -> bool:
    if started_candidate(text) is not None:
        return True
    try:
        task_key_from_review_result(text)
    except InvalidAnalyticsResult as error:
        return str(error).startswith(FAILURE_PREFIX)
    return True


async def publish_notification(
    client: AsyncWebClient,
    agent: AgentSubmitter,
    settings: Settings,
    run: HeadlessAgentRun,
    task_key: str,
) -> str:
    notification = normalize_review_notification(run.text, task_key)
    if notification.startswith(FAILURE_PREFIX):
        notification = await address_failure(
            client, settings, task_failure(notification, task_key), task_key=task_key
        )
    else:
        notification = link_jira_keys(notification, settings.jira_url)
    channel = await channel_for_task(settings, task_key, settings.experiment_analytics_channel)
    response = await client.chat_postMessage(
        channel=channel,
        markdown_text=notification,
        unfurl_links=False,
        unfurl_media=False,
    )
    await agent.attach_session(
        response.get("channel", channel),
        response["ts"],
        replace(run, text=notification),
    )
    return notification


def task_failure(message: str, task_key: str) -> str:
    """Name the task in a failure so the daily digest can attribute it."""
    reason = message.removeprefix(FAILURE_PREFIX).strip()
    if reason.startswith(f"{task_key}:"):
        return message
    return f"{FAILURE_PREFIX} {task_key}: {reason}"


async def publish_failure(client: AsyncWebClient, settings: Settings, message: str) -> None:
    await client.chat_postMessage(
        channel=await channel_for_task(
            settings, first_task_key(message), settings.experiment_analytics_channel
        ),
        markdown_text=await address_failure(client, settings, message),
        unfurl_links=False,
        unfurl_media=False,
    )


async def run_review(
    client: AsyncWebClient,
    agent: AgentSubmitter,
    settings: Settings,
    task_key: str,
    epic_key: str,
    project_page_id: str,
    reviewer_session_id: str | None = None,
) -> str:
    run = await agent.execute_once(
        review_prompt(task_key, epic_key, project_page_id),
        settings.experiment_analytics_timeout_seconds,
        job_name="experiment-analytics-reviewer",
        accept_result=review_result_validator(task_key),
        existing_session_id=reviewer_session_id,
    )
    return await publish_notification(client, agent, settings, run, task_key)


async def run_once(
    client: AsyncWebClient,
    agent: AgentSubmitter,
    settings: Settings,
    selector: Callable[[Settings], Awaitable[DesignCandidate | None]] | None = None,
) -> str | None:
    """Prepare and review one task; a reported task failure moves on to the next task."""
    return await run_task_queue(
        client, settings, selector or select_from_jira, FAILURE_PREFIX, "experiment-analytics",
        publish_failure,
        lambda selected: run_selected(client, agent, settings, selected),
    )


async def run_selected(
    client: AsyncWebClient,
    agent: AgentSubmitter,
    settings: Settings,
    selected: DesignCandidate,
) -> str:
    start_run = await agent.execute_once(
        start_prompt(selected), settings.experiment_analytics_timeout_seconds,
        job_name="experiment-analytics-reviewer",
        accept_result=lambda text: started_candidate(text) is not None or text.strip().startswith(FAILURE_PREFIX),
    )
    started = started_candidate(start_run.text)
    if started is None:
        failure = start_run.text.strip()
        if failure.startswith(FAILURE_PREFIX):
            await publish_failure(client, settings, task_failure(failure, selected.task_key))
            raise AnalyticsTaskFailed(failure)
        raise InvalidAnalyticsResult(start_run.text)
    if (started.task_key, started.epic_key, started.pitch_key) != (selected.task_key, selected.epic_key, selected.pitch_key):
        raise InvalidAnalyticsResult("Reviewer start does not match deterministic selection")
    return await run_preparation(client, agent, settings, selected, start_run.session_id)


async def run_preparation(
    client: AsyncWebClient,
    agent: AgentSubmitter,
    settings: Settings,
    selected: DesignCandidate,
    reviewer_session_id: str,
) -> str:
    prepared_run = await agent.execute_once(
        preparation_prompt(selected),
        settings.experiment_analytics_timeout_seconds,
        job_name="experiment-analytics-preparer",
        accept_result=is_preparation_result,
    )
    try:
        prepared = parse_preparation_result(prepared_run.text)
    except InvalidAnalyticsResult as error:
        if str(error).startswith(FAILURE_PREFIX):
            await publish_failure(client, settings, task_failure(str(error), selected.task_key))
            raise AnalyticsTaskFailed(str(error)) from error
        raise
    if prepared is None:
        raise InvalidAnalyticsResult("Preparation agent contradicted deterministic selection")
    if prepared != (selected.task_key, selected.epic_key):
        raise InvalidAnalyticsResult("Preparation result does not match deterministic selection")
    confirmed = await select_from_jira(settings, claimed_task_key=selected.task_key)
    if confirmed is None or (confirmed.task_key, confirmed.epic_key, confirmed.pitch_key) != (
        selected.task_key, selected.epic_key, selected.pitch_key
    ):
        raise InvalidAnalyticsResult("Claimed Jira task or pairing changed before review")
    if selected.project_page_id is None:
        raise InvalidAnalyticsResult("Selected project page is missing before review")
    return await run_review(
        client, agent, settings, *prepared, selected.project_page_id,
        reviewer_session_id=reviewer_session_id,
    )


async def select_from_jira(
    settings: Settings,
    *,
    claimed_task_key: str | None = None,
    excluded_epic_keys: frozenset[str] = frozenset(),
) -> DesignCandidate | None:
    if not settings.jira_username or not settings.jira_api_token:
        raise SelectionError("Jira credentials are unavailable to experiment-analytics selector")
    return await select_candidate(
        JiraRestReader(settings.jira_url, settings.jira_username, settings.jira_api_token),
        task_title=ANALYTICS_TITLE,
        claimed_task_key=claimed_task_key,
        excluded_epic_keys=excluded_epic_keys,
    )


async def run_daily(
    client: AsyncWebClient,
    agent: AgentSubmitter,
    settings: Settings,
    enabled: Callable[[], bool] = lambda: True,
    slots: SlotRunner | None = None,
) -> None:
    slots = slots or SlotRunner("experiment-analytics-planner")
    while True:
        target = await slots.next_slot(
            lambda now: next_run_at(
                now, settings.experiment_analytics_timezone, settings.experiment_analytics_hour
            ),
            LOGGER,
            "Next experiment analytics run scheduled for %s",
        )
        if target is None:
            continue
        if not enabled():
            LOGGER.info("Scheduled experiment analytics run disabled from admin")
            continue
        run_task: asyncio.Task[str | None] | None = None
        try:
            LOGGER.info("Starting scheduled experiment analytics run")
            run_task = asyncio.create_task(
                run_once(client, agent, settings), name="scheduled-experiment-analytics-run"
            )
            await run_task
            LOGGER.info("Experiment analytics run completed")
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                if run_task is not None:
                    run_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await run_task
                raise
            LOGGER.info("Scheduled experiment analytics run cancelled from admin")
        except Exception:
            LOGGER.exception("Could not complete the daily experiment analytics run")


async def cancel_task(task: asyncio.Task[None] | None) -> None:
    if task is None:
        return
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
