"""Answer the "Recalculate" button under the revenue digest and the watch in #ug-crm-alerts.

`scripts/crm_alerts.py` of `ug-ai-analyst` posts both messages with the button and computes the
numbers; its `--recalc` mode prints the same message with current data as one JSON line. This
trigger runs it for the day in the button value and answers in the thread of the message. No
agent is involved, and anybody who sees the button may press it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
from contextlib import suppress
from datetime import UTC, date, datetime
from typing import Any

from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

from sloperator.config import Settings
from sloperator.store import EventStore

LOGGER = logging.getLogger(__name__)

ACTION_ID = "crm_alerts_recalc"
CHANNEL_ID = "C0CEVB3KDLZ"  # the only channel crm_alerts.py posts to; shown in the admin
SCRIPT = "scripts/crm_alerts.py"
SCRIPT_TIMEOUT_SECONDS = 300
EX_TEMPFAIL = 75
MESSAGE_LIMIT = 4_000  # chat.update rejects a longer text
MIN_MESSAGE_LIMIT = 500

VALUE_RE = re.compile(r"(digest|watch):(\d{4}-\d\d-\d\d)", re.ASCII)

FAILED = "Recalculation failed."
UNREACHABLE = "The data source is unreachable, try again later."


class CrmRecalcError(RuntimeError):
    """The script gave no result; `answer` is the line for Slack, the message is for the log."""

    def __init__(self, answer: str, detail: str) -> None:
        super().__init__(detail)
        self.answer = answer


def parse_value(value: object) -> tuple[str, date] | None:
    """Read the message kind and the day from the button value."""
    match = VALUE_RE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    try:
        return match[1], date.fromisoformat(match[2])
    except ValueError:
        return None


def first_part(text: str, limit: int) -> str:
    """The beginning of a long text that fits one message, cut at a line end or a space."""
    if len(text) <= limit:
        return text
    cut = max(text.rfind("\n", 0, limit), 0) or max(text.rfind(" ", 0, limit), 0)
    return text[:cut or limit]


class CrmRecalcResponder:
    """Recalculate the day of a pressed message and answer in its thread."""

    TRIGGER_KEY = "crm-recalc"

    def __init__(self, settings: Settings, store: EventStore | None = None) -> None:
        self.store = store
        self.workspace = settings.agent_workspace.resolve()
        self._in_flight: set[tuple[str, str]] = set()
        self._one_script = asyncio.Lock()

    async def handle(self, body: dict[str, Any], client: AsyncWebClient) -> None:
        value = body["actions"][0].get("value")
        request = parse_value(value)
        if request is None:
            LOGGER.warning("Ignoring a malformed recalculation value %r", value)
            return
        channel, message = body["channel"]["id"], body["message"]
        press = (channel, message["ts"])
        if press in self._in_flight:
            await self.notify(body, client, "Already recalculating.")
            return
        self._in_flight.add(press)
        try:
            thread_ts = message.get("thread_ts") or message["ts"]
            await self._answer(client, channel, thread_ts, body["user"]["id"], *request)
        finally:
            self._in_flight.discard(press)

    async def notify(self, body: dict[str, Any], client: AsyncWebClient, text: str) -> None:
        """Tell only the person who pressed."""
        try:
            await client.chat_postEphemeral(
                channel=body["channel"]["id"], user=body["user"]["id"], text=text
            )
        except Exception:
            LOGGER.exception("Could not send the recalculation notice: %s", text)

    async def _answer(
        self, client: AsyncWebClient, channel: str, thread_ts: str, user: str, kind: str, day: date
    ) -> None:
        try:
            response = await client.chat_postMessage(
                channel=channel,
                thread_ts=thread_ts,
                text=f"Recalculating {day:%d.%m}… requested by <@{user}>",
            )
        except Exception:
            LOGGER.exception("Could not post the recalculation status for %s %s", kind, day)
            return
        status_ts = str(response["ts"])
        running = self._record(channel, status_ts, "running")
        try:
            await asyncio.shield(running)
            text, status = await self._result(user, kind, day)
            if not await self._deliver(client, channel, thread_ts, status_ts, text):
                status = "failed"
        except asyncio.CancelledError:  # the service is stopping
            await self._deliver(client, channel, thread_ts, status_ts, FAILED)
            await running  # a late "running" must not replace "failed"
            await self._record(channel, status_ts, "failed", "the service was stopped")
            raise
        await self._record(channel, status_ts, status, f"{kind} {day}")

    async def _result(self, user: str, kind: str, day: date) -> tuple[str, str]:
        """Wait for the turn, run the script and return the answer with the run status."""
        try:
            async with self._one_script:
                text, loaded = await self.recalculate(kind, day)
        except CrmRecalcError as error:
            LOGGER.warning("Recalculation of %s %s failed: %s", kind, day, error)
            return error.answer, "failed"
        except Exception:
            LOGGER.exception("Recalculation of %s %s failed", kind, day)
            return FAILED, "failed"
        header = f"Recalculated {datetime.now(UTC):%H:%M} UTC, requested by <@{user}>\n"
        if not loaded:
            header += (
                f"Revenue for {day:%d.%m} is still not fully loaded, the numbers may change.\n"
            )
        return f"{header}\n{text}", "completed"

    async def recalculate(self, kind: str, day: date) -> tuple[str, bool]:
        """Run the repository script; return its text and whether the revenue is fully loaded."""
        process = await asyncio.create_subprocess_exec(
            str(self.workspace / ".venv" / "bin" / "python"), str(self.workspace / SCRIPT),
            "--recalc", kind, "--date", day.isoformat(),
            cwd=self.workspace,
            env={**os.environ, "UG_SKIP_PREFLIGHT": "1"},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), SCRIPT_TIMEOUT_SECONDS)
        except (asyncio.CancelledError, TimeoutError) as error:
            # `--recalc` writes nothing, so it needs no time to clean up.
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
            if isinstance(error, TimeoutError):
                raise CrmRecalcError(
                    UNREACHABLE, f"{SCRIPT} timed out after {SCRIPT_TIMEOUT_SECONDS} s"
                ) from error
            raise
        last_line = stdout.decode(errors="replace").rstrip().rpartition("\n")[2]
        try:
            answer = json.loads(last_line)
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            answer = {}
        text, loaded = answer.get("text"), answer.get("loaded")
        if (
            process.returncode == 0
            and isinstance(text, str)
            and text.strip()
            and isinstance(loaded, bool)
        ):
            return text, loaded
        match process.returncode, answer.get("error"):
            case code, _ if code == EX_TEMPFAIL:
                line = UNREACHABLE
            case 2, "bad date":
                line = f"{day:%d.%m} is too old to recalculate."
            case 1, "no data":
                line = f"There is no data for {day:%d.%m}."
            case _:
                line = FAILED
        errors = stderr.decode(errors="replace").strip()
        raise CrmRecalcError(
            line,
            f"{SCRIPT} exited {process.returncode}: {last_line[-500:]!r}; "
            f"stderr: {errors[-1_500:]}",
        )

    async def _deliver(
        self, client: AsyncWebClient, channel: str, thread_ts: str, status_ts: str, text: str
    ) -> bool:
        """Replace the status message; what does not fit, or cannot replace it, goes below it."""
        replace = True
        limit = MESSAGE_LIMIT
        while text.strip():
            part = first_part(text, limit)
            try:
                if replace:
                    # Without `parse`, chat.update formats a text differently from chat.postMessage.
                    await client.chat_update(
                        channel=channel, ts=status_ts, text=part, parse="none"
                    )
                else:
                    await client.chat_postMessage(
                        channel=channel,
                        thread_ts=thread_ts,
                        text=part,
                        unfurl_links=False,
                        unfurl_media=False,
                    )
            except Exception as error:
                too_long = (
                    isinstance(error, SlackApiError)
                    and error.response.get("error") == "msg_too_long"
                )
                if too_long and limit > MIN_MESSAGE_LIMIT:
                    limit //= 2
                elif replace:
                    LOGGER.warning("Could not update the recalculation status: %s", error)
                    replace = False
                else:
                    LOGGER.exception("Could not post the recalculation answer in %s", thread_ts)
                    return False
                continue
            replace = False
            text = text[len(part):].lstrip("\n")
        return True

    def _record(
        self, channel: str, status_ts: str, status: str, detail: str | None = None
    ) -> asyncio.Future[None]:
        """Start the report to the admin calendar; a plain future, so a stop can wait for it."""
        return asyncio.get_running_loop().run_in_executor(
            None, self._save, channel, status_ts, status, detail
        )

    def _save(self, channel: str, status_ts: str, status: str, detail: str | None) -> None:
        if self.store is None:
            return
        try:
            self.store.record_pipeline_trigger_run(
                self.TRIGGER_KEY, channel, status_ts, status, detail
            )
        except Exception:  # never fail the answer over bookkeeping
            LOGGER.exception("Could not record the recalculation %s", status_ts)
