"""One-shot run of the SMP alert check on a saved report, always in the test destination."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
from pathlib import Path

from sloperator.agents import AgentNotStartedError, AgentOrchestrator, validate_agent_runtime
from sloperator.config import ConfigurationError, Settings
from sloperator.main import configure_logging
from sloperator.operations_slack import ObservedSlackClient
from sloperator.operations_store import configure_operations
from sloperator.smp_health import (
    SmpHealthResponder,
    build_smp_health_agent_prompt,
    load_smp_context,
    parse_critical_smp_metrics,
)
from sloperator.store import EventStore
from sloperator.vpn import VpnManager


async def launch(settings: Settings, report_text: str) -> bool:
    """Submit one test run and wait for its agent turn; False when it did not start."""
    store = EventStore(settings.database_path)
    await asyncio.to_thread(store.initialize)
    configure_operations(settings.database_path)
    orchestrator = AgentOrchestrator(settings, store, VpnManager(settings))
    client = ObservedSlackClient(token=settings.bot_token)
    orchestrator.set_notification_client(client)
    try:
        started = await SmpHealthResponder(settings, store, orchestrator).run_report(
            report_text, client
        )
        await orchestrator.drain()
    finally:
        await orchestrator.close()
    return started


def run() -> None:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, required=True, help="file with the report text")
    parser.add_argument(
        "--show-prompt",
        action="store_true",
        help="print the prompt without contacting Slack or starting an agent",
    )
    args = parser.parse_args()
    try:
        settings = Settings.from_environment()
        report_text = args.report.read_text(encoding="utf-8")
    except ConfigurationError as error:
        raise SystemExit(f"Configuration error: {error}") from error
    except (OSError, UnicodeDecodeError) as error:
        raise SystemExit(f"Cannot read the report: {error}") from error
    metrics = parse_critical_smp_metrics(report_text)
    if not metrics:
        print("The report has no new critical alerts, nothing to check.")
        return
    try:
        if args.show_prompt:
            context = load_smp_context(settings.smp_health_context_file)
            print(
                build_smp_health_agent_prompt(
                    report_text, metrics, context, today=dt.date.today()
                )
            )
            return
        validate_agent_runtime(settings)
    except (AgentNotStartedError, ValueError) as error:
        raise SystemExit(f"Cannot start: {error}") from error
    configure_logging(settings.log_level)
    if not asyncio.run(launch(settings, report_text)):
        raise SystemExit("AI check did not run, the reason is in the log above.")


if __name__ == "__main__":
    run()
