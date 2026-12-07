"""Acceptance tests: anomaly-alert ClickHouse query through the corporate bridge relay.

Written by the independent acceptance-test author from the run spec, before implementation.
No real network is used: an in-process aiohttp server plays both the bridge relay and
ClickHouse. Requests that the code under test sends to the configured ClickHouse host are
redirected to that server (and recorded as "direct"); any other non-local host is blocked.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import logging
import socket
import subprocess
import sys
import time
import traceback
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

import aiohttp  # noqa: E402
import pytest  # noqa: E402
from aiohttp import web  # noqa: E402
from multidict import CIMultiDict  # noqa: E402
from yarl import URL  # noqa: E402

import sloperator.config as config_module  # noqa: E402
from sloperator.admin_sql import SQL_INITIAL_INSTRUCTION  # noqa: E402
from sloperator.anomaly_alerts import (  # noqa: E402
    Alert,
    AlertBatch,
    AnomalyAlertResponder,
    build_batch_sql,
    build_batches,
    build_monetisation_agent_prompt,
)
from sloperator.config import ConfigurationError, Settings  # noqa: E402
from sloperator.crm_finalizer import CRM_CALC_PROCEDURE  # noqa: E402
from sloperator.experiment_finalizer import (  # noqa: E402
    FINALIZATION_PROMPT,
    START_PROMPT,
    TRANSIENT_CLICKHOUSE_RETRY_PROMPT,
)

CH_HOST = "clickhouse.bridge-test.invalid"
CH_PORT = 8443
CH_USER = "reader-user"
CH_PASSWORD = "pw-SECRET-ch-7319"
AGENT_TOKEN = "tok-SECRET-agent-4826"
BASIC_VALUE = aiohttp.encode_basic_auth(CH_USER, CH_PASSWORD)
BASIC_B64 = BASIC_VALUE.split(" ", 1)[1]
SECRETS = (AGENT_TOKEN, BASIC_VALUE, BASIC_B64, CH_PASSWORD)
SQL = "select 1 as `x`\nformat JSON"
ORIGINAL_URL_HEADER = "X-Test-Original-Url"
ROWS_BODY = json.dumps(
    {"data": [{"metric": "A", "value": 1}, 5, {"metric": "B", "value": 2}], "rows": 3}
)
DIRECT_DEFAULT_BODY = json.dumps({"data": [{"direct_row": 1}]})
ALERT_TEXT = (
    "Found anomalies in project *UG* for *2026-07-25 10:00:00 (UTC)*\n"
    "*Tab View*, *ios*, change in *events* +17.40% | "
    "was: 87135, expected: 74221 | p-value: 0.000002"
)
SAFETY_POLL_LIMIT = 40

RelayReply = tuple[int, Any]


@dataclasses.dataclass
class Recorded:
    target: str
    method: str
    raw_path: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    body: bytes
    original_url: str | None

    def json(self) -> Any:
        return json.loads(self.body)


@dataclasses.dataclass
class FakeNet:
    """In-process relay and ClickHouse stand-in."""

    port: int = 0
    requests: list[Recorded] = dataclasses.field(default_factory=list)
    unexpected: list[str] = dataclasses.field(default_factory=list)
    relay: Callable[[Recorded], RelayReply] | None = None
    direct_status: int = 200
    direct_body: str = DIRECT_DEFAULT_BODY
    clock_offset: float = 0.0

    @property
    def relay_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def relay_requests(self) -> list[Recorded]:
        return [item for item in self.requests if item.target == "relay"]

    def direct_requests(self) -> list[Recorded]:
        return [item for item in self.requests if item.target == "direct"]

    async def handle(self, request: web.Request) -> web.StreamResponse:
        body = await request.read()
        original = request.headers.get(ORIGINAL_URL_HEADER)
        raw_path = request.raw_path
        record = Recorded(
            target="direct" if original else "relay",
            method=request.method,
            raw_path=raw_path,
            path=raw_path.split("?", 1)[0],
            query=dict(request.rel_url.query),
            headers={key: value for key, value in request.headers.items()},
            body=body,
            original_url=original,
        )
        self.requests.append(record)
        if original:
            return web.Response(status=self.direct_status, text=self.direct_body)
        if self.relay is None:
            return web.Response(status=404, text="no relay behaviour configured")
        status, payload = self.relay(record)
        if isinstance(payload, (bytes, str)):
            return web.Response(status=status, body=payload)
        return web.json_response(payload, status=status)


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def relay_result(body: str, status: int = 200) -> RelayReply:
    return 200, {
        "result": {
            "status": status,
            "headers": {"Content-Type": "application/json; charset=UTF-8"},
            "body_b64": _b64(body),
        }
    }


def relay_always(reply: RelayReply) -> Callable[[Recorded], RelayReply]:
    return lambda record: reply


def _closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
    return port


@pytest.fixture
async def net(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[FakeNet]:
    fake = FakeNet()
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", fake.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    fake.port = int(runner.addresses[0][1])

    original_request = aiohttp.ClientSession._request

    async def intercepted(
        session: aiohttp.ClientSession, method: str, str_or_url: Any, *args: Any, **kwargs: Any
    ) -> aiohttp.ClientResponse:
        url = str_or_url if isinstance(str_or_url, URL) else URL(str(str_or_url))
        if url.is_absolute():
            if url.host == CH_HOST:
                headers: CIMultiDict[str] = CIMultiDict(kwargs.get("headers") or {})
                headers[ORIGINAL_URL_HEADER] = str(url)
                kwargs["headers"] = headers
                redirected = URL.build(
                    scheme="http",
                    host="127.0.0.1",
                    port=fake.port,
                    path=url.path or "/",
                    query_string=url.query_string,
                )
                return await original_request(session, method, redirected, *args, **kwargs)
            if url.host not in {"127.0.0.1", "localhost"}:
                fake.unexpected.append(str(url))
                raise aiohttp.ClientConnectionError("acceptance test: real network is blocked")
        return await original_request(session, method, str_or_url, *args, **kwargs)

    monkeypatch.setattr(aiohttp.ClientSession, "_request", intercepted)
    try:
        yield fake
    finally:
        await runner.cleanup()


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "slack_user_id": "UOPERATOR",
        "bot_token": "xoxb-test",
        "app_token": "xapp-test",
        "clickhouse_host": CH_HOST,
        "clickhouse_port": CH_PORT,
        "clickhouse_username": CH_USER,
        "clickhouse_password": CH_PASSWORD,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def bridge_settings(fake: FakeNet, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "clickhouse_via_bridge": True,
        "bridge_relay_url": fake.relay_url,
        "bridge_agent_token": AGENT_TOKEN,
    }
    values.update(overrides)
    return make_settings(**values)


def direct_settings(fake: FakeNet, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "clickhouse_via_bridge": False,
        "bridge_relay_url": fake.relay_url,
        "bridge_agent_token": AGENT_TOKEN,
    }
    values.update(overrides)
    return make_settings(**values)


def make_responder(settings: Settings) -> AnomalyAlertResponder:
    store = SimpleNamespace(claim_anomaly_analyses=lambda keys: set())
    agent = SimpleNamespace()
    return AnomalyAlertResponder(settings, store, agent)  # type: ignore[arg-type]


def assert_no_secrets(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text, f"secret leaked: {secret[:6]}..."


def exception_text(exc: BaseException) -> str:
    return "".join(traceback.format_exception(exc)) + repr(exc) + str(exc)


def install_fake_clock(monkeypatch: pytest.MonkeyPatch, fake: FakeNet) -> None:
    """Every clock the code could read moves forward with ``fake.clock_offset``."""
    import asyncio

    import sloperator.anomaly_alerts as anomaly_module

    originals: dict[str, Callable[[], float]] = {
        "monotonic": time.monotonic,
        "time": time.time,
        "perf_counter": time.perf_counter,
    }
    shifted: list[tuple[Callable[[], float], Callable[[], float]]] = []
    for name, function in originals.items():

        def moved(function: Callable[[], float] = function) -> float:
            return function() + fake.clock_offset

        shifted.append((function, moved))
        monkeypatch.setattr(time, name, moved)
    for attribute, value in list(vars(anomaly_module).items()):
        for function, moved in shifted:
            if value is function:
                monkeypatch.setattr(anomaly_module, attribute, moved)
    # BaseEventLoop.time() reads time.monotonic at call time; pin it to the unpatched clock
    # so that the offset is applied once.
    real_monotonic = originals["monotonic"]
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "time", lambda: real_monotonic() + fake.clock_offset)


# --------------------------------------------------------------------------- B1: settings


SLACK_ENV = {
    "SLACK_USER_ID": "U1234567890",
    "SLOPERATOR_SLACK_BOT_TOKEN": "xoxb-test",
    "SLOPERATOR_SLACK_BOT_SOCKET_TOKEN_ID": "xapp-test",
}
BRIDGE_ENV_NAMES = ("CLICKHOUSE_VIA_BRIDGE", "BRIDGE_RELAY_URL", "BRIDGE_AGENT_TOKEN")


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in (*BRIDGE_ENV_NAMES, "CLICKHOUSE_HOST", "CLICKHOUSE_USERNAME", "CLICKHOUSE_PORT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("CLICKHOUSE_PASSWORD", raising=False)
    for name, value in SLACK_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(config_module, "load_dotenv", lambda *args, **kwargs: False, raising=False)
    return monkeypatch


def test_b1_switch_unset_defaults_off_and_values_none(clean_env: pytest.MonkeyPatch) -> None:
    settings = Settings.from_environment()

    assert getattr(settings, "clickhouse_via_bridge", None) is False
    assert getattr(settings, "bridge_relay_url", "missing") is None
    assert getattr(settings, "bridge_agent_token", "missing") is None


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", "yes", "on", "  On  "])
def test_b1_switch_on_values_return_stripped_url_and_token(
    clean_env: pytest.MonkeyPatch, raw: str
) -> None:
    clean_env.setenv("CLICKHOUSE_VIA_BRIDGE", raw)
    clean_env.setenv("BRIDGE_RELAY_URL", "  http://127.0.0.1:8765  ")
    clean_env.setenv("BRIDGE_AGENT_TOKEN", "  agent-token-value  ")

    settings = Settings.from_environment()

    assert getattr(settings, "clickhouse_via_bridge", None) is True
    assert getattr(settings, "bridge_relay_url", None) == "http://127.0.0.1:8765"
    assert getattr(settings, "bridge_agent_token", None) == "agent-token-value"


@pytest.mark.parametrize("raw", ["0", "false", "", "maybe"])
def test_b1_switch_off_values(clean_env: pytest.MonkeyPatch, raw: str) -> None:
    clean_env.setenv("CLICKHOUSE_VIA_BRIDGE", raw)
    clean_env.setenv("BRIDGE_RELAY_URL", "http://127.0.0.1:8765")
    clean_env.setenv("BRIDGE_AGENT_TOKEN", "agent-token-value")

    settings = Settings.from_environment()

    assert getattr(settings, "clickhouse_via_bridge", None) is False


@pytest.mark.parametrize(
    ("url", "token"),
    [
        (None, "agent-token-value"),
        ("http://127.0.0.1:8765", None),
        (None, None),
        ("   ", "agent-token-value"),
        ("http://127.0.0.1:8765", "   "),
    ],
)
def test_b1_switch_on_without_url_or_token_fails_startup(
    clean_env: pytest.MonkeyPatch, url: str | None, token: str | None
) -> None:
    clean_env.setenv("CLICKHOUSE_VIA_BRIDGE", "1")
    if url is not None:
        clean_env.setenv("BRIDGE_RELAY_URL", url)
    if token is not None:
        clean_env.setenv("BRIDGE_AGENT_TOKEN", token)

    with pytest.raises(ConfigurationError) as excinfo:
        Settings.from_environment()

    message = str(excinfo.value)
    for name in BRIDGE_ENV_NAMES:
        assert name in message


@pytest.mark.parametrize(
    "present", [("BRIDGE_RELAY_URL", "http://127.0.0.1:8765"), ("BRIDGE_AGENT_TOKEN", "tok")]
)
def test_b1_switch_off_allows_only_one_bridge_value(
    clean_env: pytest.MonkeyPatch, present: tuple[str, str]
) -> None:
    clean_env.setenv(present[0], present[1])

    settings = Settings.from_environment()

    assert getattr(settings, "clickhouse_via_bridge", None) is False


# --------------------------------------------------------------- R1: switch off (regression)


async def test_r1_switch_off_posts_directly_and_never_contacts_relay(net: FakeNet) -> None:
    net.relay = relay_always(relay_result(ROWS_BODY))
    net.direct_body = ROWS_BODY

    rows = await make_responder(direct_settings(net))._query_clickhouse(SQL)

    assert rows == [{"metric": "A", "value": 1}, {"metric": "B", "value": 2}]
    assert net.relay_requests() == []
    assert net.unexpected == []
    [direct] = net.direct_requests()
    assert direct.method == "POST"
    assert direct.original_url == f"https://{CH_HOST}:{CH_PORT}/"
    assert direct.body == SQL.encode("utf-8")
    assert direct.headers.get("Authorization") == BASIC_VALUE


async def test_r1_switch_off_http_error_message_unchanged(net: FakeNet) -> None:
    net.direct_status = 500
    net.direct_body = "Z" * 350

    with pytest.raises(RuntimeError) as excinfo:
        await make_responder(direct_settings(net))._query_clickhouse(SQL)

    assert str(excinfo.value) == "ClickHouse returned HTTP 500: " + "Z" * 300
    assert net.relay_requests() == []


async def test_r1_switch_off_malformed_data_message_unchanged(net: FakeNet) -> None:
    net.direct_body = json.dumps({"data": "not-a-list"})

    with pytest.raises(RuntimeError, match=r"^ClickHouse returned malformed JSON$"):
        await make_responder(direct_settings(net))._query_clickhouse(SQL)


@pytest.mark.parametrize("via_bridge", [False, True])
@pytest.mark.parametrize("missing", ["clickhouse_host", "clickhouse_username"])
async def test_r1_missing_clickhouse_settings_fail_before_network(
    net: FakeNet, via_bridge: bool, missing: str
) -> None:
    net.relay = relay_always(relay_result(ROWS_BODY))
    factory = bridge_settings if via_bridge else direct_settings
    settings = factory(net, **{missing: None})

    with pytest.raises(
        RuntimeError, match=r"^CLICKHOUSE_HOST and CLICKHOUSE_USERNAME are not configured$"
    ):
        await make_responder(settings)._query_clickhouse(SQL)

    assert net.requests == []
    assert net.unexpected == []


# ------------------------------------------------------------------ B2: relay request shape


async def test_b2_switch_on_sends_one_relay_call_and_no_direct_request(net: FakeNet) -> None:
    net.relay = relay_always(relay_result(ROWS_BODY))

    await make_responder(bridge_settings(net))._query_clickhouse(SQL)

    assert net.direct_requests() == [], "switch on must not connect to ClickHouse directly"
    assert net.unexpected == []
    [call] = net.relay_requests()
    assert call.method == "POST"
    assert call.path == "/v1/call"
    assert call.query.get("wait") == "50"
    assert call.headers.get("Authorization") == f"Bearer {AGENT_TOKEN}"
    payload = call.json()
    assert payload["host"] == CH_HOST
    assert payload["method"] == "POST"
    assert payload["path"] == "/"
    assert payload["body"] == SQL
    assert payload["headers"]["Authorization"] == BASIC_VALUE
    assert payload["timeout"] == 60
    assert "port" not in payload


async def test_b2_trailing_slash_on_relay_url_does_not_double_slash(net: FakeNet) -> None:
    net.relay = relay_always(relay_result(ROWS_BODY))
    settings = bridge_settings(net, bridge_relay_url=net.relay_url + "/")

    await make_responder(settings)._query_clickhouse(SQL)

    assert net.direct_requests() == []
    [call] = net.relay_requests()
    assert call.path == "/v1/call", call.raw_path


async def test_b2_basic_value_matches_direct_path(net: FakeNet) -> None:
    net.relay = relay_always(relay_result(ROWS_BODY))
    net.direct_body = ROWS_BODY

    await make_responder(direct_settings(net))._query_clickhouse(SQL)
    await make_responder(bridge_settings(net))._query_clickhouse(SQL)

    directs, calls = net.direct_requests(), net.relay_requests()
    assert len(directs) == 1, "only the switch-off call may reach ClickHouse directly"
    assert len(calls) == 1
    assert calls[0].json()["headers"]["Authorization"] == directs[0].headers["Authorization"]


# ------------------------------------------------------------------ B3: result parsing


async def test_b3_rows_from_relay_match_direct_path(net: FakeNet) -> None:
    net.relay = relay_always(relay_result(ROWS_BODY))
    net.direct_body = ROWS_BODY

    via_relay = await make_responder(bridge_settings(net))._query_clickhouse(SQL)

    assert net.direct_requests() == []
    assert len(net.relay_requests()) == 1
    assert via_relay == [{"metric": "A", "value": 1}, {"metric": "B", "value": 2}]
    direct = await make_responder(direct_settings(net))._query_clickhouse(SQL)
    assert via_relay == direct


@pytest.mark.parametrize("body", [json.dumps({"data": "x"}), json.dumps({"meta": []})])
async def test_b3_relay_body_without_data_list_is_malformed(net: FakeNet, body: str) -> None:
    net.relay = relay_always(relay_result(body))

    with pytest.raises(RuntimeError, match=r"^ClickHouse returned malformed JSON$"):
        await make_responder(bridge_settings(net))._query_clickhouse(SQL)

    assert net.direct_requests() == []


async def test_b3_relay_non_json_body_raises_json_decode_error(net: FakeNet) -> None:
    net.relay = relay_always(relay_result("Code: 62. Syntax error"))

    with pytest.raises(json.JSONDecodeError):
        await make_responder(bridge_settings(net))._query_clickhouse(SQL)

    assert net.direct_requests() == []


async def test_b3_empty_data_list_returns_no_rows(net: FakeNet) -> None:
    net.relay = relay_always(relay_result(json.dumps({"data": []})))

    rows = await make_responder(bridge_settings(net))._query_clickhouse(SQL)

    assert rows == []
    assert net.direct_requests() == []
    assert len(net.relay_requests()) == 1


# ------------------------------------------------------------------ B4: job polling


async def test_b4_accepted_job_is_polled_until_final_result(net: FakeNet) -> None:
    answers = iter(
        [
            (202, {"id": "job-42", "state": "queued"}),
            (202, {"id": "job-42", "state": "running"}),
            relay_result(ROWS_BODY),
        ]
    )
    net.relay = lambda record: next(answers)

    rows = await make_responder(bridge_settings(net))._query_clickhouse(SQL)

    assert rows == [{"metric": "A", "value": 1}, {"metric": "B", "value": 2}]
    assert net.direct_requests() == []
    calls = net.relay_requests()
    assert [(call.method, call.path) for call in calls] == [
        ("POST", "/v1/call"),
        ("GET", "/v1/jobs/job-42"),
        ("GET", "/v1/jobs/job-42"),
    ]
    for call in calls[1:]:
        assert call.query.get("wait") == "50"
        assert call.headers.get("Authorization") == f"Bearer {AGENT_TOKEN}"


async def test_b4_job_that_never_finishes_ends_with_client_timeout(
    net: FakeNet, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_clock(monkeypatch, net)
    polls = 0

    def never_done(record: Recorded) -> RelayReply:
        nonlocal polls
        polls += 1
        net.clock_offset += 50.0  # each relay request is a 50 s long-poll
        if polls > SAFETY_POLL_LIMIT:
            return 500, "test safety stop: polling did not end"
        return 202, {"id": "job-7", "state": "queued"}

    net.relay = never_done

    with pytest.raises(RuntimeError) as excinfo:
        await make_responder(bridge_settings(net))._query_clickhouse(SQL)

    assert str(excinfo.value).startswith("corp bridge: client_timeout"), str(excinfo.value)
    assert polls <= 12, f"polling took {polls} long-polls for a 240 s budget"
    assert net.direct_requests() == []
    assert_no_secrets(exception_text(excinfo.value))


# ------------------------------------------------------------------ B5: error mapping


async def test_b5_upstream_http_500_keeps_direct_message_shape(net: FakeNet) -> None:
    body = "".join(chr(65 + index % 26) for index in range(400)) + "-TAIL"
    net.relay = relay_always(relay_result(body, status=500))

    with pytest.raises(RuntimeError) as excinfo:
        await make_responder(bridge_settings(net))._query_clickhouse(SQL)

    assert str(excinfo.value) == "ClickHouse returned HTTP 500: " + body[:300]
    assert net.direct_requests() == []


async def test_b5_result_error_raises_corp_bridge_code_and_message(net: FakeNet) -> None:
    net.relay = relay_always(
        (200, {"result": {"error": {"code": "worker_offline", "message": "no worker"}}})
    )

    with pytest.raises(RuntimeError) as excinfo:
        await make_responder(bridge_settings(net))._query_clickhouse(SQL)

    assert str(excinfo.value) == "corp bridge: worker_offline: no worker"
    assert net.direct_requests() == []


async def test_b5_relay_http_401_raises_relay_http_with_answer_prefix(net: FakeNet) -> None:
    answer = "unauthorized-" + "q" * 400
    net.relay = relay_always((401, answer))

    with pytest.raises(RuntimeError) as excinfo:
        await make_responder(bridge_settings(net))._query_clickhouse(SQL)

    assert str(excinfo.value).startswith("corp bridge: relay_http_401")
    assert str(excinfo.value) == f"corp bridge: relay_http_401: {answer[:300]}"
    assert net.direct_requests() == []


async def test_b5_unreachable_relay_raises_relay_unreachable(net: FakeNet) -> None:
    settings = bridge_settings(net, bridge_relay_url=f"http://127.0.0.1:{_closed_port()}")

    with pytest.raises(RuntimeError) as excinfo:
        await make_responder(settings)._query_clickhouse(SQL)

    assert str(excinfo.value).startswith("corp bridge: relay_unreachable"), str(excinfo.value)
    assert net.direct_requests() == []
    assert net.unexpected == []


@pytest.mark.parametrize(
    "reply",
    [
        (200, "<html>relay maintenance</html>"),
        (200, {"unexpected": True}),
        (202, {"state": "queued"}),
    ],
    ids=["non-json", "no-result", "job-without-id"],
)
async def test_b5_relay_answer_with_wrong_shape_raises_relay_error(
    net: FakeNet, reply: RelayReply
) -> None:
    net.relay = relay_always(reply)

    with pytest.raises(RuntimeError) as excinfo:
        await make_responder(bridge_settings(net))._query_clickhouse(SQL)

    assert str(excinfo.value).startswith("corp bridge: relay_"), str(excinfo.value)
    assert net.direct_requests() == []


# ------------------------------------------------------- B6: secrets and caller behaviour


FAILURES: dict[str, Callable[[FakeNet], Settings]] = {}


def _failure(name: str) -> Callable[[Callable[[FakeNet], Settings]], Callable[[FakeNet], Settings]]:
    def register(builder: Callable[[FakeNet], Settings]) -> Callable[[FakeNet], Settings]:
        FAILURES[name] = builder
        return builder

    return register


@_failure("result-error")
def _result_error(fake: FakeNet) -> Settings:
    fake.relay = relay_always(
        (200, {"result": {"error": {"code": "worker_offline", "message": "no worker"}}})
    )
    return bridge_settings(fake)


@_failure("upstream-500")
def _upstream_500(fake: FakeNet) -> Settings:
    fake.relay = relay_always(relay_result("Code: 516. Authentication failed", status=500))
    return bridge_settings(fake)


@_failure("relay-401")
def _relay_401(fake: FakeNet) -> Settings:
    fake.relay = relay_always((401, "bad bearer"))
    return bridge_settings(fake)


@_failure("unreachable")
def _unreachable(fake: FakeNet) -> Settings:
    return bridge_settings(fake, bridge_relay_url=f"http://127.0.0.1:{_closed_port()}")


@pytest.mark.parametrize("scenario", sorted(FAILURES))
async def test_b6_failure_messages_carry_no_secrets(net: FakeNet, scenario: str) -> None:
    settings = FAILURES[scenario](net)

    with pytest.raises(RuntimeError) as excinfo:
        await make_responder(settings)._query_clickhouse(SQL)

    assert str(excinfo.value).startswith(("corp bridge: ", "ClickHouse returned HTTP 500: "))
    assert_no_secrets(exception_text(excinfo.value))
    assert net.direct_requests() == []


class FakeSlack:
    def __init__(self, settings: Settings) -> None:
        self.posts: list[dict[str, Any]] = []
        author = {"user": settings.anomaly_bot_user_id, "bot_id": settings.anomaly_bot_id}
        self.messages = [
            {**author, "ts": "100.1", "text": ALERT_TEXT},
            {**author, "ts": "100.2", "text": "please check <@UOPERATOR>"},
        ]

    async def conversations_history(self, **kwargs: Any) -> dict[str, Any]:
        return {"messages": list(self.messages)}

    async def auth_test(self, **kwargs: Any) -> dict[str, Any]:
        return {"user_id": "USLOPERATORBOT"}

    async def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        return {"messages": [{"ts": "100.2", "user": "UOTHER"}]}

    async def chat_postMessage(self, **kwargs: Any) -> dict[str, Any]:
        self.posts.append(kwargs)
        return {"ok": True}


def _expected_sql(settings: Settings) -> str:
    texts = [(message["ts"], message["text"]) for message in FakeSlack(settings).messages]
    [batch] = build_batches(texts, settings.slack_user_id)
    return build_batch_sql(batch, settings)


async def test_b6_handle_replies_with_verdict_from_relay_rows(net: FakeNet) -> None:
    settings = bridge_settings(net)
    rows = {
        "data": [
            {
                "datetime": "2026-07-25 10:00:00",
                "metric": "Tab View",
                "platform": "ios",
                "metric_type": "events",
                "value": 87135,
                "prediction": 74221,
            }
        ]
    }
    net.relay = relay_always(relay_result(json.dumps(rows)))
    slack = FakeSlack(settings)

    await make_responder(settings).handle({"ts": "100.2"}, slack)  # type: ignore[arg-type]

    assert net.direct_requests() == []
    [call] = net.relay_requests()
    assert call.json()["body"] == _expected_sql(settings)
    assert slack.posts, "a verdict reply is posted"
    assert all(post.get("thread_ts") == "100.2" for post in slack.posts)


@pytest.mark.parametrize("scenario", sorted(FAILURES))
async def test_b6_handle_leaves_alert_unanswered_and_logs_no_secrets(
    net: FakeNet, scenario: str, caplog: pytest.LogCaptureFixture
) -> None:
    settings = FAILURES[scenario](net)
    slack = FakeSlack(settings)
    caplog.set_level(logging.DEBUG)

    await make_responder(settings).handle({"ts": "100.2"}, slack)  # type: ignore[arg-type]

    assert slack.posts == []
    assert net.direct_requests() == []
    assert any(
        "ClickHouse validation failed for anomaly alert 100.2" in record.getMessage()
        for record in caplog.records
    )
    formatter = logging.Formatter("%(name)s %(levelname)s %(message)s")
    for record in caplog.records:
        assert_no_secrets(formatter.format(record))


# ------------------------------------------------------------------ B7: prompts


INSERT_LINE = 'sys.path.insert(0, ".claude/clickhouse")'
IMPORT_LINE = "import clickhouse_env"


def _monetisation_prompt() -> str:
    batch = AlertBatch("2026-07-25 10:00:00", "100.1")
    anomaly = Alert("Landing Purchase", "web", "events", "-20", 80, 100, "0.001")
    return build_monetisation_agent_prompt(
        batch, [(anomaly, {"status": "ok", "verdict": "ANOMALY", "value": 80, "last_week": 100})]
    )


PROMPTS: dict[str, Callable[[], str]] = {
    "CRM_CALC_PROCEDURE": lambda: CRM_CALC_PROCEDURE,
    "TRANSIENT_CLICKHOUSE_RETRY_PROMPT": lambda: TRANSIENT_CLICKHOUSE_RETRY_PROMPT,
    "FINALIZATION_PROMPT": lambda: FINALIZATION_PROMPT,
    "START_PROMPT": lambda: START_PROMPT,
    "SQL_INITIAL_INSTRUCTION": lambda: SQL_INITIAL_INSTRUCTION,
    "build_monetisation_agent_prompt": _monetisation_prompt,
}
FINALIZER_PROMPTS = (
    "CRM_CALC_PROCEDURE",
    "TRANSIENT_CLICKHOUSE_RETRY_PROMPT",
    "FINALIZATION_PROMPT",
    "START_PROMPT",
)


@pytest.mark.parametrize("name", list(PROMPTS))
def test_b7_prompt_tells_agent_to_import_clickhouse_env_first(name: str) -> None:
    text = PROMPTS[name]()

    assert INSERT_LINE in text, name
    assert IMPORT_LINE in text, name
    assert text.index(INSERT_LINE) < text.index(IMPORT_LINE), name
    if name in FINALIZER_PROMPTS:
        assert 'set_setting("autogenerate_session_id", False)' in text, name


# ------------------------------------------------------------------ B8: docs


def _docs_root() -> Path:
    return REPO_ROOT


def _env_example_values() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in (_docs_root() / ".env.example").read_text(encoding="utf-8").splitlines():
        stripped = line.strip().lstrip("#").strip()
        if "=" in stripped:
            key, value = stripped.split("=", 1)
            values.setdefault(key.strip(), value.strip())
    return values


def test_b8_env_example_lists_bridge_keys_switched_off() -> None:
    values = _env_example_values()

    for name in BRIDGE_ENV_NAMES:
        assert name in values, name
    assert values["CLICKHOUSE_VIA_BRIDGE"].lower() in {"", "0", "false", "no", "off"}
    assert AGENT_TOKEN not in values["BRIDGE_AGENT_TOKEN"]


def test_b8_readme_names_bridge_keys_and_deploy_note() -> None:
    text = (_docs_root() / "README.md").read_text(encoding="utf-8")
    start = text.index("## Analytics anomaly auto-replies")
    end = text.find("\n## ", start + 1)
    section = text[start : end if end != -1 else len(text)]

    for name in BRIDGE_ENV_NAMES:
        assert name in section, name
    assert "CLICKHOUSE_VIA_BRIDGE=1" in text
    assert ".env" in text


# ------------------------------------------------- L2: ruff delta on the baseline-dirty files


RUFF_DELTA_FILES = {
    "src/sloperator/experiment_finalizer.py": 14,
    "tests/test_anomaly_alerts.py": 2,
}


def _ruff_findings(path: str, content: str) -> list[dict[str, Any]]:
    ruff = Path(sys.executable).with_name("ruff")
    completed = subprocess.run(
        [str(ruff), "check", "--output-format", "json", "--stdin-filename", path, "-"],
        input=content,
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        check=False,
        timeout=120,
    )
    assert completed.returncode in {0, 1}, completed.stderr
    findings: list[dict[str, Any]] = json.loads(completed.stdout or "[]")
    return findings


def _head_content(path: str) -> str | None:
    completed = subprocess.run(
        ["git", "show", f"HEAD:{path}"],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        check=False,
        timeout=60,
    )
    return completed.stdout if completed.returncode == 0 else None


def _changed_lines(old: str, new: str) -> set[int]:
    import difflib

    changed: set[int] = set()
    matcher = difflib.SequenceMatcher(a=old.splitlines(), b=new.splitlines(), autojunk=False)
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag in {"replace", "insert"}:
            changed.update(range(j1 + 1, j2 + 1))
    return changed


@pytest.mark.parametrize("path", sorted(RUFF_DELTA_FILES))
def test_l2_ruff_no_findings_beyond_baseline(path: str) -> None:
    current = (REPO_ROOT / path).read_text(encoding="utf-8")
    findings = _ruff_findings(path, current)

    codes = sorted({finding["code"] for finding in findings})
    assert codes in ([], ["E501"]), codes
    assert len(findings) <= RUFF_DELTA_FILES[path], len(findings)
    head = _head_content(path)
    if head is not None:
        changed = _changed_lines(head, current)
        on_changed = [f["location"]["row"] for f in findings if f["location"]["row"] in changed]
        assert on_changed == [], f"ruff findings on changed lines: {on_changed}"
