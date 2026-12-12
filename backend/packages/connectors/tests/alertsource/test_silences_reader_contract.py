"""``SilencesReader`` contract (T133; connector-spi.md "Silences reader case").

respx stubs Alertmanager (``GET /api/v2/silences``) and Grafana's built-in Alertmanager
(``GET /api/alertmanager/grafana/api/v2/silences``); the reader gets the real
``ReadOnlyTransport(ReadOnlyGuard(..., ALERTSOURCE_RULES))`` of ``roottrail_safety.policy``, as the
wiring builds it. C5 (pagination) and C6 (scope) are N/A: the v2 silences API has no paging
parameters (the reader caps the list instead, C8) and the reader has no per-service scope (it only
reads the configured alert-source instances); a test documents that no paging parameters are sent.
"""

import asyncio
import time
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx

from roottrail_connectors.alertsource import (
    SilenceEndpoint,
    SilenceRead,
    SilencesReader,
)
from roottrail_connectors.spi import (
    ConnectorError,
    QueryInvalid,
    ReadOnlyViolation,
    SourceRejected,
    SourceTimeout,
    SourceUnavailable,
)
from roottrail_domain.model import AlertSourceType, SilenceMatcher
from roottrail_safety.policy import ALERTSOURCE_RULES, ReadOnlyGuard, ReadOnlyTransport

AM_URL = "http://alertmanager.monitoring:9093"
GRAFANA_URL = "https://grafana.example.test"
AM_PATH = "/api/v2/silences"
GRAFANA_PATH = "/api/alertmanager/grafana/api/v2/silences"
SECRET = "glsa_" + "S1l3nc3sT0k3nXyZ0123456789abcdef"  # fake canary, built at runtime
T0 = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def _iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _silence(
    silence_id: str,
    *,
    state: str = "active",
    starts: datetime = T0,
    ends: datetime | None = None,
    matchers: list[dict[str, Any]] | None = None,
    created_by: str = "alice",
) -> dict[str, Any]:
    return {
        "id": silence_id,
        "status": {"state": state},
        "updatedAt": _iso(starts),
        "comment": "maintenance window",
        "createdBy": created_by,
        "startsAt": _iso(starts),
        "endsAt": _iso(ends or starts + timedelta(hours=2)),
        "matchers": matchers
        if matchers is not None
        else [{"name": "alertname", "value": "PodinfoHighErrorRate", "isRegex": False}],
    }


def _transport(host: str) -> ReadOnlyTransport:
    return ReadOnlyTransport(ReadOnlyGuard("alertsource", ALERTSOURCE_RULES, allowed_hosts=[host]))


_READERS: list[SilencesReader] = []


def _reader(
    *, timeout: timedelta = timedelta(seconds=5), max_results: int = 1000, am_url: str = AM_URL
) -> SilencesReader:
    reader = SilencesReader(
        {
            "local-alertmanager": SilenceEndpoint(
                base_url=am_url,
                api=AlertSourceType.ALERTMANAGER,
                transport=_transport(httpx.URL(am_url).host),
            ),
            "grafana": SilenceEndpoint(
                base_url=GRAFANA_URL,
                api=AlertSourceType.GRAFANA,
                transport=_transport("grafana.example.test"),
                headers={"Authorization": f"Bearer {SECRET}"},
            ),
        },
        timeout=timeout,
        max_results=max_results,
    )
    _READERS.append(reader)
    return reader


@pytest.fixture(autouse=True)
async def _close_readers() -> AsyncIterator[None]:
    yield
    while _READERS:
        await _READERS.pop().aclose()


@pytest.fixture
def mock() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        yield router


def _chain(exc: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and current not in seen:
        seen.append(current)
        current = current.__cause__ or current.__context__
    return seen


# --- C1 -----------------------------------------------------------------------------------------


async def test_c1_active_and_expired_silences_parsed_with_executed_request(
    mock: respx.MockRouter,
) -> None:
    route = mock.get(f"{AM_URL}{AM_PATH}").respond(
        json=[
            _silence(
                "s-active",
                matchers=[
                    {"name": "alertname", "value": "PodinfoHighErrorRate", "isRegex": False},
                    {"name": "namespace", "value": "pod.*", "isRegex": True, "isEqual": True},
                    {"name": "env", "value": "dev", "isRegex": False, "isEqual": False},
                ],
            ),
            _silence(
                "s-expired",
                state="expired",
                starts=T0 - timedelta(hours=5),
                ends=T0 - timedelta(hours=4),
                created_by="bob@example.test",
            ),
        ]
    )
    snapshot = await _reader().silences("local-alertmanager")
    assert route.call_count == 1
    assert isinstance(snapshot, SilenceRead)
    assert snapshot.executed_request == f"GET {AM_URL}{AM_PATH}"
    assert snapshot.truncated is False
    by_id = {s.id: s for s in snapshot.silences}
    assert set(by_id) == {"s-active", "s-expired"}
    active = by_id["s-active"]
    assert active.state == "active"
    assert active.source_instance == "local-alertmanager"
    assert active.starts_at == T0
    assert active.ends_at == T0 + timedelta(hours=2)
    assert active.created_by == "alice"
    assert active.matchers == (
        SilenceMatcher(name="alertname", value="PodinfoHighErrorRate"),
        SilenceMatcher(name="namespace", value="pod.*", is_regex=True),
        SilenceMatcher(name="env", value="dev", is_equal=False),
    )
    expired = by_id["s-expired"]
    assert expired.state == "expired"
    assert expired.created_by == "bob@example.test"


async def test_c1_grafana_path_and_credentials(mock: respx.MockRouter) -> None:
    route = mock.get(f"{GRAFANA_URL}{GRAFANA_PATH}").respond(json=[_silence("g-1")])
    snapshot = await _reader().silences("grafana")
    assert [s.id for s in snapshot.silences] == ["g-1"]
    assert isinstance(snapshot, SilenceRead)
    assert snapshot.executed_request == f"GET {GRAFANA_URL}{GRAFANA_PATH}"
    request = route.calls.last.request
    assert request.headers["Authorization"] == f"Bearer {SECRET}"


async def test_unknown_source_instance_is_query_invalid(mock: respx.MockRouter) -> None:
    del mock
    with pytest.raises(QueryInvalid):
        await _reader().silences("not-configured")


async def test_malformed_entries_are_skipped_and_malformed_body_is_unavailable(
    mock: respx.MockRouter,
) -> None:
    route = mock.get(f"{AM_URL}{AM_PATH}")
    route.respond(json=[_silence("ok"), {"id": "broken"}, "junk"])
    snapshot = await _reader().silences("local-alertmanager")
    assert [s.id for s in snapshot.silences] == ["ok"]
    route.respond(json={"not": "a list"})
    with pytest.raises(SourceUnavailable):
        await _reader().silences("local-alertmanager")


# --- C2 -----------------------------------------------------------------------------------------


async def test_c2_empty_list_is_empty_result(mock: respx.MockRouter) -> None:
    mock.get(f"{AM_URL}{AM_PATH}").respond(json=[])
    snapshot = await _reader().silences("local-alertmanager")
    assert snapshot.silences == ()
    assert snapshot.truncated is False


# --- C3 -----------------------------------------------------------------------------------------


async def test_c3_server_error_is_source_unavailable(mock: respx.MockRouter) -> None:
    mock.get(f"{AM_URL}{AM_PATH}").respond(503, text="upstream down")
    with pytest.raises(SourceUnavailable):
        await _reader().silences("local-alertmanager")


async def test_c3_connection_refused_is_source_unavailable(mock: respx.MockRouter) -> None:
    mock.get(f"{AM_URL}{AM_PATH}").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(SourceUnavailable):
        await _reader().silences("local-alertmanager")


async def test_c3_client_error_is_query_invalid(mock: respx.MockRouter) -> None:
    mock.get(f"{AM_URL}{AM_PATH}").respond(400, json={"error": "bad filter"})
    with pytest.raises(QueryInvalid):
        await _reader().silences("local-alertmanager")


async def test_c3_auth_failure_is_source_rejected(mock: respx.MockRouter) -> None:
    mock.get(f"{GRAFANA_URL}{GRAFANA_PATH}").respond(401)
    with pytest.raises(SourceRejected):
        await _reader().silences("grafana")


# --- C4 -----------------------------------------------------------------------------------------


async def test_c4_timeout_is_source_timeout_within_grace(mock: respx.MockRouter) -> None:
    async def slow(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return httpx.Response(200, json=[])

    mock.get(f"{AM_URL}{AM_PATH}").mock(side_effect=slow)
    reader = _reader(timeout=timedelta(seconds=0.5))
    started = time.monotonic()
    with pytest.raises(SourceTimeout):
        await reader.silences("local-alertmanager")
    assert time.monotonic() - started < 0.5 + 1.0


async def test_c4_cancellation_propagates_promptly(mock: respx.MockRouter) -> None:
    async def slow(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return httpx.Response(200, json=[])

    mock.get(f"{AM_URL}{AM_PATH}").mock(side_effect=slow)
    reader = _reader(timeout=timedelta(seconds=10))
    task = asyncio.create_task(reader.silences("local-alertmanager"))
    await asyncio.sleep(0.1)
    started = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - started < 1.0


# --- C5 / C6 (N/A) ------------------------------------------------------------------------------


async def test_c5_not_applicable_no_paging_parameters_are_sent(mock: respx.MockRouter) -> None:
    """C5 N/A: the v2 silences API returns the full list; the reader sends no query string."""
    route = mock.get(f"{AM_URL}{AM_PATH}").respond(json=[_silence("s1")])
    await _reader().silences("local-alertmanager")
    request = route.calls.last.request
    assert request.url.query == b""
    assert request.method == "GET"


# --- C7 -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", AM_PATH),  # create/update a silence
        ("DELETE", "/api/v2/silence/abc"),  # expire a silence
        ("GET", "/api/v2/alerts"),  # not on the allow-list
        ("GET", "/api/v2/status"),
    ],
)
async def test_c7_only_the_allow_listed_gets_reach_the_wire(
    mock: respx.MockRouter, method: str, path: str
) -> None:
    catch_all = mock.route().respond(200, json=[])
    reader = _reader()
    with pytest.raises(ReadOnlyViolation):
        await reader._raw_request("local-alertmanager", method, path)  # pyright: ignore[reportPrivateUsage]
    assert catch_all.call_count == 0


async def test_c7_redirect_is_refused(mock: respx.MockRouter) -> None:
    mock.get(f"{AM_URL}{AM_PATH}").respond(302, headers={"Location": "http://169.254.169.254/"})
    with pytest.raises(ReadOnlyViolation):
        await _reader().silences("local-alertmanager")


# --- C8 -----------------------------------------------------------------------------------------


async def test_c8_list_is_capped_and_flagged_truncated(mock: respx.MockRouter) -> None:
    silences = [
        _silence(f"exp-{i}", state="expired", starts=T0 - timedelta(hours=10 + i)) for i in range(5)
    ] + [_silence(f"act-{i}", starts=T0 - timedelta(minutes=i)) for i in range(3)]
    mock.get(f"{AM_URL}{AM_PATH}").respond(json=silences)
    snapshot = await _reader(max_results=4).silences("local-alertmanager")
    assert snapshot.truncated is True
    assert len(snapshot.silences) == 4
    # Active silences are kept first, then the most recent expired ones.
    assert {s.id for s in snapshot.silences} == {"act-0", "act-1", "act-2", "exp-0"}


async def test_c8_oversized_created_by_is_clipped(mock: respx.MockRouter) -> None:
    mock.get(f"{AM_URL}{AM_PATH}").respond(json=[_silence("s", created_by="x" * 5000)])
    snapshot = await _reader().silences("local-alertmanager")
    assert len(snapshot.silences[0].created_by) <= 256


# --- C9 -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("status", [400, 401, 500])
async def test_c9_no_secrets_or_bodies_in_errors(
    mock: respx.MockRouter, status: int, caplog: pytest.LogCaptureFixture
) -> None:
    mock.get(f"{GRAFANA_URL}{GRAFANA_PATH}").respond(
        status, json={"message": f"invalid token {SECRET}", "body": "raw-body-marker"}
    )
    reader = _reader()
    with pytest.raises(ConnectorError) as info:
        await reader.silences("grafana")
    for exc in _chain(info.value):
        assert SECRET not in str(exc)
        assert "raw-body-marker" not in str(exc)
        assert not isinstance(exc, httpx.HTTPError)
    assert SECRET not in caplog.text
    assert SECRET not in repr(reader)


async def test_c9_transport_error_has_no_chain(mock: respx.MockRouter) -> None:
    mock.get(f"{GRAFANA_URL}{GRAFANA_PATH}").mock(
        side_effect=httpx.ConnectError(f"refused {SECRET}")
    )
    with pytest.raises(SourceUnavailable) as info:
        await _reader().silences("grafana")
    for exc in _chain(info.value):
        assert SECRET not in str(exc)


def test_endpoint_requires_http_url() -> None:
    with pytest.raises(ValueError, match="http"):
        SilenceEndpoint(
            base_url="ftp://alertmanager",
            api=AlertSourceType.ALERTMANAGER,
            transport=_transport("alertmanager"),
        )
