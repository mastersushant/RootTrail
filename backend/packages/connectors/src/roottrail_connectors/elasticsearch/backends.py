"""Flavour adapters: elasticsearch-py 8.x for Elasticsearch, opensearch-py for OpenSearch.

Both vendor clients send their requests through one injected ``httpx.AsyncClient`` whose
transport is the guarded ``ReadOnlyTransport`` (C7): the Elasticsearch client through a custom
``elastic_transport`` node class, the OpenSearch client through a custom ``AsyncConnection``. The
custom wire classes never log request or response bodies (the stock ones do at DEBUG), retries are
off (the caller decides), and every vendor exception is mapped to a secret-free ``ConnectorError``
with ``from None`` (C3, C9). A ``ConnectorError`` raised by the guarded transport
(``ReadOnlyViolation``) passes through unchanged.
"""

import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Protocol, cast

import httpx
from elastic_transport import ApiResponseMeta, BaseAsyncNode, HttpHeaders
from elastic_transport import ConnectionError as EsConnectionError
from elastic_transport import ConnectionTimeout as EsConnectionTimeout
from elastic_transport import TransportError as EsTransportError
from elastic_transport._node import NodeApiResponse
from elasticsearch import ApiError, AsyncElasticsearch, UnsupportedProductError
from opensearchpy import AsyncConnection, AsyncOpenSearch
from opensearchpy import ConnectionError as OsConnectionError
from opensearchpy import ConnectionTimeout as OsConnectionTimeout
from opensearchpy import TransportError as OsTransportError

from roottrail_connectors.spi import (
    ConnectorError,
    QueryInvalid,
    SourceRejected,
    SourceTimeout,
    SourceUnavailable,
)

__all__ = ["ElasticsearchBackend", "OpenSearchBackend", "SearchBackend"]

_JSON = dict[str, object]


class SearchBackend(Protocol):
    """What ``SearchConnector`` needs from a flavour."""

    async def search(self, index: str, body: Mapping[str, object], timeout_s: float) -> _JSON: ...

    async def count_indices(self, timeout_s: float) -> int: ...

    async def close(self) -> None: ...


def _status_error(flavour: str, status: int) -> ConnectorError:
    if status in (401, 403, 407):
        return SourceRejected(f"{flavour}: request rejected (HTTP {status})")
    if status >= 500 or status in (408, 429):
        return SourceUnavailable(f"{flavour}: source error (HTTP {status})")
    if 300 <= status < 400:
        return SourceRejected(f"{flavour}: unexpected redirect (HTTP {status})")
    return QueryInvalid(f"{flavour}: query rejected (HTTP {status})")


def _host_only(base_url: str) -> str:
    """Scheme, host and port: the vendor client's node URL (the path prefix lives in the httpx
    client's ``base_url``)."""
    url = httpx.URL(base_url)
    port = f":{url.port}" if url.port is not None else ""
    return f"{url.scheme}://{url.host}{port}"


async def _mapped[T](
    call: Callable[[], Awaitable[T]], mapper: Callable[[Exception], ConnectorError]
) -> T:
    """Await ``call``; map any vendor exception with ``mapper``. The mapped error is raised outside
    the ``except`` block, so neither ``__cause__`` nor ``__context__`` reaches the vendor exception
    (whose message or ``body`` may echo the response, C9). ``ConnectorError`` (from the guarded
    transport) and ``asyncio.CancelledError`` pass through unchanged."""
    error: ConnectorError
    try:
        return await call()
    except ConnectorError:
        raise
    except Exception as exc:  # noqa: BLE001 - every vendor failure is mapped (C3, C9)
        error = mapper(exc)
    raise error


async def _send(
    http: httpx.AsyncClient,
    method: str,
    target: str,
    *,
    params: Mapping[str, str] | None,
    body: bytes | None,
    headers: Mapping[str, str],
    timeout_s: float | None,
) -> httpx.Response:
    timeout = httpx.USE_CLIENT_DEFAULT if timeout_s is None else timeout_s
    return await http.request(
        method, target, params=params, content=body, headers=dict(headers), timeout=timeout
    )


# -- Elasticsearch -------------------------------------------------------------------------------


def _es_node_class(http: httpx.AsyncClient) -> type[BaseAsyncNode]:
    class GuardedHttpxNode(BaseAsyncNode):
        """``elastic_transport`` node over the injected, guarded httpx client; logs nothing."""

        async def perform_request(
            self,
            method: str,
            target: str,
            body: bytes | None = None,
            headers: HttpHeaders | None = None,
            request_timeout: Any = None,
        ) -> NodeApiResponse:
            merged = self._headers.copy()
            if headers:
                merged.update(headers)
            timeout_s = request_timeout if isinstance(request_timeout, int | float) else None
            started = time.perf_counter()
            try:
                response = await _send(
                    http,
                    method,
                    target,
                    params=None,
                    body=body,
                    headers=cast("Mapping[str, str]", dict(merged)),
                    timeout_s=timeout_s,
                )
            except ConnectorError:
                raise
            except httpx.TimeoutException:
                raise EsConnectionTimeout("timed out") from None
            except httpx.HTTPError as exc:
                raise EsConnectionError(type(exc).__name__) from None
            meta = ApiResponseMeta(
                status=response.status_code,
                http_version=response.http_version.removeprefix("HTTP/"),
                headers=HttpHeaders(response.headers),
                duration=time.perf_counter() - started,
                node=self.config,
            )
            return NodeApiResponse(meta, response.content)

        async def close(self) -> None:
            return None  # the httpx client belongs to the connector

    return GuardedHttpxNode


class ElasticsearchBackend:
    """elasticsearch-py 8.x over the guarded httpx client."""

    flavour = "elasticsearch"

    def __init__(self, base_url: str, http: httpx.AsyncClient) -> None:
        self._client = AsyncElasticsearch(
            hosts=[_host_only(base_url)],
            node_class=_es_node_class(http),
            max_retries=0,
            retry_on_timeout=False,
        )

    async def search(self, index: str, body: Mapping[str, object], timeout_s: float) -> _JSON:
        kwargs = cast("dict[str, Any]", dict(body))
        if "_source" in kwargs:
            kwargs["source"] = kwargs.pop("_source")
        client = self._client.options(request_timeout=timeout_s)
        response = await _mapped(
            lambda: client.search(
                index=index, ignore_unavailable=True, allow_no_indices=True, **kwargs
            ),
            _map_es_error,
        )
        return cast("_JSON", response.body)

    async def count_indices(self, timeout_s: float) -> int:
        client = self._client.options(request_timeout=timeout_s)
        response = await _mapped(
            lambda: client.cat.indices(format="json", h="index"), _map_es_error
        )
        body: object = response.body
        return len(cast("list[object]", body)) if isinstance(body, list) else 0

    async def close(self) -> None:
        await self._client.close()


def _map_es_error(exc: Exception) -> ConnectorError:
    flavour = "elasticsearch"
    if isinstance(exc, UnsupportedProductError):
        return SourceRejected(f"{flavour}: the server is not Elasticsearch")
    if isinstance(exc, ApiError):
        return _status_error(flavour, int(exc.meta.status))
    if isinstance(exc, EsConnectionTimeout):
        return SourceTimeout(f"{flavour}: request timed out")
    if isinstance(exc, EsConnectionError | EsTransportError):
        return SourceUnavailable(f"{flavour}: source unreachable ({type(exc).__name__})")
    return SourceUnavailable(f"{flavour}: unexpected client failure ({type(exc).__name__})")


# -- OpenSearch ----------------------------------------------------------------------------------


class GuardedHttpxConnection(AsyncConnection):
    """opensearch-py async connection over the injected, guarded httpx client; logs nothing."""

    def __init__(self, *, http_client: httpx.AsyncClient, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._http = http_client

    async def perform_request(
        self,
        method: str,
        url: str,
        params: Mapping[str, Any] | None = None,
        body: bytes | None = None,
        timeout: float | None = None,  # noqa: ASYNC109 - opensearch-py's AsyncConnection API
        ignore: Any = (),
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        own_headers = cast("Mapping[str, str]", getattr(self, "headers", {}))
        merged: dict[str, str] = dict(own_headers)
        if headers:
            merged.update(headers)
        query = {str(k): str(v) for k, v in (params or {}).items()}
        try:
            response = await _send(
                self._http,
                method,
                url,
                params=query or None,
                body=body,
                headers=merged,
                timeout_s=timeout,
            )
        except ConnectorError:
            raise
        except httpx.TimeoutException:
            raise OsConnectionTimeout("TIMEOUT", "timed out", None) from None
        except httpx.HTTPError as exc:
            raise OsConnectionError("N/A", type(exc).__name__, None) from None
        ignored = cast("tuple[int, ...]", (ignore,) if isinstance(ignore, int) else tuple(ignore))
        if not 200 <= response.status_code < 300 and response.status_code not in ignored:
            raise OsTransportError(response.status_code, "error response", None)
        return response.status_code, response.headers, response.text

    async def close(self) -> None:
        return None  # the httpx client belongs to the connector


class OpenSearchBackend:
    """opensearch-py over the guarded httpx client."""

    flavour = "opensearch"

    def __init__(self, base_url: str, http: httpx.AsyncClient) -> None:
        self._client = AsyncOpenSearch(
            hosts=[_host_only(base_url)],
            connection_class=GuardedHttpxConnection,
            http_client=http,
            max_retries=0,
            retry_on_timeout=False,
        )

    async def search(self, index: str, body: Mapping[str, object], timeout_s: float) -> _JSON:
        params: dict[str, Any] = {
            "ignore_unavailable": "true",
            "allow_no_indices": "true",
            "request_timeout": timeout_s,
        }
        response: object = await _mapped(
            lambda: self._client.search(index=index, body=dict(body), params=params),
            _map_os_error,
        )
        if not isinstance(response, dict):
            raise SourceUnavailable("opensearch: malformed response")
        return cast("_JSON", response)

    async def count_indices(self, timeout_s: float) -> int:
        params: dict[str, Any] = {"format": "json", "h": "index", "request_timeout": timeout_s}
        response: object = await _mapped(
            lambda: self._client.cat.indices(params=params), _map_os_error
        )
        return len(cast("list[object]", response)) if isinstance(response, list) else 0

    async def close(self) -> None:
        await self._client.close()


def _map_os_error(exc: Exception) -> ConnectorError:
    flavour = "opensearch"
    if isinstance(exc, OsConnectionTimeout):
        return SourceTimeout(f"{flavour}: request timed out")
    if isinstance(exc, OsConnectionError):
        return SourceUnavailable(f"{flavour}: source unreachable")
    if isinstance(exc, OsTransportError):
        status = exc.status_code
        if isinstance(status, int):
            return _status_error(flavour, status)
        return SourceUnavailable(f"{flavour}: source unreachable")
    return SourceUnavailable(f"{flavour}: unexpected client failure ({type(exc).__name__})")
