"""Kubernetes connector: events, workload state and rollout history, read-only (research R15).

Built on the official client's asyncio flavour (``kubernetes.aio``), so ``ctx.timeout`` and
task cancellation (kill switch) interrupt the request itself. Every request goes through
``GuardedApiClient``, which classifies it as a Kubernetes ``(verb, resource)`` and calls the
injected ``CallGuard`` before anything is sent: ``get``/``list`` on the allow-listed resources
only; never ``secrets``, ``watch``, writes, ``exec``, ``log`` or ``proxy``.

Only the fields a record needs are read from the API objects. Pod and template ``env`` values (and
``envFrom``) are never read, so they never leave the connector; ``RedactingConnector`` still scrubs
every record afterwards.

The scope's ``label_selector`` (``KubernetesScope``) bounds every query, not only list calls:

* lists send it as ``labelSelector``;
* a GET by name (workload state, the deployment of a rollout history) checks the object's
  ``metadata.labels`` against it after the read. A mismatch is reported as *not found*
  (``EMPTY``), exactly like a 404: C6 promises ``ScopeViolation`` before any network call, which a
  label check on a fetched object cannot give, and answering "exists but out of scope" would let a
  query probe for objects outside the service;
* events are kept only when their involved object is one of the objects the selector lists (one
  extra list call per involved kind; kinds the connector cannot list, e.g. ``Node`` or
  ``Service``, are dropped, fail closed).

Node queries are cluster-scoped and ignore the selector (nodes do not carry service labels).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, cast
from urllib.parse import urlencode

import aiohttp
from kubernetes.aio.client import Configuration
from kubernetes.aio.client.exceptions import ApiException
from kubernetes.aio.config import incluster_config, kube_config
from pydantic import AnyUrl, BaseModel, SecretStr

from roottrail_connectors.kubernetes.guarded_client import GuardedApiClient
from roottrail_connectors.spi import (
    Capability,
    ConnectionRef,
    ConnectorError,
    ConnectorQuery,
    ConnectorResult,
    ExecutionContext,
    HealthStatus,
    K8sEvent,
    K8sEventsQuery,
    K8sRolloutHistoryQuery,
    K8sWorkloadStateQuery,
    QueryInvalid,
    ReadOnlyViolation,
    ResultRecord,
    ResultStatus,
    Rollout,
    ScopeViolation,
    SourceRejected,
    SourceTimeout,
    SourceUnavailable,
    WorkloadCondition,
    WorkloadKind,
    WorkloadState,
    check_query_scope,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from roottrail_connectors.spi import CallGuard

__all__ = [
    "K8S_RECORD_BYTE_CAP",
    "MAX_LIST_ITEMS",
    "KubernetesConnection",
    "KubernetesConnector",
    "matches_label_selector",
]

K8S_RECORD_BYTE_CAP: Final = 4096
"""Default per-record cap on the serialised record size in bytes (C8)."""
MAX_LIST_ITEMS: Final = 2000
"""Hard cap on objects read from the API per query (server pages of ``_SERVER_PAGE``)."""
_SERVER_PAGE: Final = 500
_CURSOR_PREFIX: Final = "k8s1."
_REVISION_ANNOTATION: Final = "deployment.kubernetes.io/revision"
_CHANGE_CAUSE_ANNOTATION: Final = "kubernetes.io/change-cause"
_K8S_NAME = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")
_K8S_KIND = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,62}$")
_LABEL_SELECTOR = re.compile(r"^[A-Za-z0-9._/=!,() -]{1,1000}$")
_LABEL_KEY = re.compile(
    r"^([a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?/)?[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$"
)
_LABEL_VALUE = re.compile(r"^([A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?)?$")
_SET_REQUIREMENT = re.compile(r"^(?P<key>\S+)\s+(?P<op>in|notin)\s*\((?P<values>[^()]*)\)$")
_EQUALITY_REQUIREMENT = re.compile(r"^(?P<key>[^=!\s]+)\s*(?P<op>==|!=|=)\s*(?P<value>\S*)$")
_EVENT_KINDS: Final[dict[str, WorkloadKind]] = {
    "Pod": WorkloadKind.POD,
    "Deployment": WorkloadKind.DEPLOYMENT,
    "ReplicaSet": WorkloadKind.REPLICASET,
    "StatefulSet": WorkloadKind.STATEFULSET,
    "DaemonSet": WorkloadKind.DAEMONSET,
}
"""Involved-object kinds whose labels can be resolved (by listing them with the scope selector)."""
_PROTECTED_KEYS: Final = frozenset(
    {"kind", "workload_kind", "namespace", "name", "deployment", "created_at", "truncated"}
)

type Json = dict[str, object]

_WORKLOAD_PATHS: Final[dict[WorkloadKind, str]] = {
    WorkloadKind.POD: "/api/v1/namespaces/{ns}/pods",
    WorkloadKind.DEPLOYMENT: "/apis/apps/v1/namespaces/{ns}/deployments",
    WorkloadKind.REPLICASET: "/apis/apps/v1/namespaces/{ns}/replicasets",
    WorkloadKind.STATEFULSET: "/apis/apps/v1/namespaces/{ns}/statefulsets",
    WorkloadKind.DAEMONSET: "/apis/apps/v1/namespaces/{ns}/daemonsets",
    WorkloadKind.NODE: "/api/v1/nodes",
}


@dataclass(frozen=True, slots=True)
class KubernetesConnection:
    """One configured cluster connection. Exactly one credential source is set:

    * ``in_cluster``: the worker's mounted ServiceAccount token (``roottrail-reader``, R14a);
    * ``kubeconfig`` (+ optional ``context``): a read-only kubeconfig file (local stack);
    * ``server`` + ``token`` (+ ``ca_file``/``verify_tls``): an explicit API server and token.
    """

    ref: ConnectionRef
    cluster: str
    in_cluster: bool = False
    kubeconfig: Path | None = None
    context: str | None = None
    server: str | None = None
    token: SecretStr | None = field(default=None, repr=False)
    ca_file: Path | None = None
    verify_tls: bool = True
    web_url: str | None = None
    """Link for ``ConnectorResult.source_link`` (e.g. a dashboard); the API URL when unset."""
    record_byte_cap: int = K8S_RECORD_BYTE_CAP
    max_list_items: int = MAX_LIST_ITEMS

    def __post_init__(self) -> None:
        sources = [self.in_cluster, self.kubeconfig is not None, self.server is not None]
        if sum(sources) != 1:
            msg = "set exactly one of in_cluster, kubeconfig or server"
            raise ValueError(msg)
        if self.server is not None and not self.server.startswith(("https://", "http://")):
            msg = "server must be an http(s) URL"
            raise ValueError(msg)
        if self.record_byte_cap < 512 or self.max_list_items < 1:
            msg = "record_byte_cap must be >= 512 and max_list_items >= 1"
            raise ValueError(msg)


@dataclass(slots=True)
class _Call:
    """Requests made for one ``execute`` (the ``executed_query``)."""

    requests: list[str] = field(default_factory=list[str])
    partial: bool = False


class KubernetesConnector:
    """``Connector`` for ``kubernetes`` (``K8S_EVENTS``, ``K8S_WORKLOAD_STATE``,
    ``K8S_ROLLOUT_HISTORY``)."""

    def __init__(
        self,
        connection: KubernetesConnection,
        guard: CallGuard,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._connection = connection
        self._guard = guard
        self._clock = clock or (lambda: datetime.now(UTC))
        self._api: GuardedApiClient | None = None
        self._api_lock = asyncio.Lock()

    @property
    def type(self) -> str:
        return "kubernetes"

    @property
    def capabilities(self) -> frozenset[Capability]:
        return frozenset(
            {Capability.K8S_EVENTS, Capability.K8S_WORKLOAD_STATE, Capability.K8S_ROLLOUT_HISTORY}
        )

    async def aclose(self) -> None:
        """Close the HTTP session (worker shutdown)."""
        if self._api is not None:
            api, self._api = self._api, None
            await api.close()

    async def api_client(self) -> GuardedApiClient:
        """The guarded client (built on first use); every request through it is guard-checked."""
        async with self._api_lock:
            if self._api is None:
                self._api = GuardedApiClient(await self._configuration(), self._guard)
            return self._api

    # -- Connector ------------------------------------------------------------------------------

    async def execute(self, query: ConnectorQuery, ctx: ExecutionContext) -> ConnectorResult:
        if not isinstance(query, K8sEventsQuery | K8sWorkloadStateQuery | K8sRolloutHistoryQuery):
            raise QueryInvalid(f"kubernetes: capability {query.capability.value} is not served")
        check_query_scope(query, ctx, self._clock())
        if query.cluster != self._connection.cluster:
            raise ScopeViolation("query outside the service scope: cluster not served here")
        offset = self._decode_token(ctx.page_token, query)
        seconds = ctx.timeout.total_seconds()
        call = _Call()
        records: Sequence[ResultRecord]
        match query:
            case K8sEventsQuery():
                records = await self._events(query, ctx, call, seconds)
            case K8sWorkloadStateQuery():
                records = await self._workloads(query, ctx, call, seconds)
            case K8sRolloutHistoryQuery():
                records = await self._rollouts(query, ctx, call, seconds)
        cap = self._connection.record_byte_cap
        page = [_cap_record(r, cap) for r in records[offset : offset + ctx.max_results]]
        more = offset + ctx.max_results < len(records)
        next_token = self._encode_token(offset + ctx.max_results, query) if more else None
        if not page:
            status, next_token = ResultStatus.EMPTY, None
        else:
            status = ResultStatus.PARTIAL if call.partial else ResultStatus.OK
        metadata = {"cluster": self._connection.cluster, "connection": self._connection.ref.name}
        if call.partial:
            metadata["truncated_reason"] = "object cap reached"
        return ConnectorResult(
            status=status,
            executed_query="; ".join(call.requests) or "(no request)",
            range=query.range,
            records=tuple(page),
            next_page_token=next_token,
            source_link=self._source_link(call),
            metadata=metadata,
        )

    async def health_check(self, ref: ConnectionRef) -> HealthStatus:
        now = self._clock()
        if ref.name != self._connection.ref.name:
            return HealthStatus(healthy=False, detail="unknown connection", checked_at=now)
        call = _Call()
        try:
            await self._list("/api/v1/namespaces", {}, call, seconds=10.0, limit=1)
        except SourceRejected as exc:
            if "forbidden" in exc.message:
                return HealthStatus(
                    healthy=True,
                    detail="API server reachable; namespace list forbidden (namespaced RBAC)",
                    checked_at=now,
                )
            return HealthStatus(healthy=False, detail=exc.message, checked_at=now)
        except ConnectorError as exc:
            return HealthStatus(healthy=False, detail=exc.message, checked_at=now)
        return HealthStatus(healthy=True, detail="API server reachable", checked_at=now)

    # -- queries --------------------------------------------------------------------------------

    async def _events(
        self, query: K8sEventsQuery, ctx: ExecutionContext, call: _Call, seconds: float
    ) -> list[ResultRecord]:
        scope_selector = self._scope_selector(query.cluster, ctx)
        params: dict[str, str] = {}
        if query.involved_object:
            params["fieldSelector"] = _involved_object_selector(query.involved_object)
        items = await self._list(
            f"/api/v1/namespaces/{query.namespace}/events", params, call, seconds=seconds
        )
        events: list[K8sEvent] = []
        for item in items:
            event = _to_event(item, query.namespace)
            if event is None:
                continue
            last = event.last_timestamp or event.first_timestamp
            first = event.first_timestamp or last
            if last is None or first is None:
                continue
            if last >= query.range.start and first <= query.range.end:
                events.append(event)
        if scope_selector is not None:
            events = await self._events_in_scope(
                events, query.namespace, scope_selector, call, seconds
            )
        epoch = datetime.min.replace(tzinfo=UTC)
        events.sort(key=lambda e: e.last_timestamp or e.first_timestamp or epoch, reverse=True)
        return list(events)

    async def _workloads(
        self, query: K8sWorkloadStateQuery, ctx: ExecutionContext, call: _Call, seconds: float
    ) -> list[ResultRecord]:
        base = _WORKLOAD_PATHS[query.kind].format(ns=query.namespace)
        if query.name is not None:
            scope_selector = (
                None
                if query.kind is WorkloadKind.NODE
                else self._scope_selector(query.cluster, ctx)
            )
            item = await self._get(f"{base}/{query.name}", call, seconds=seconds)
            if item is not None and not _in_scope(item, scope_selector):
                item = None  # out of the scope's selector: reported as not found
            items = [] if item is None else [item]
        else:
            params: dict[str, str] = {}
            selector = self._label_selector(query, ctx)
            if selector:
                params["labelSelector"] = selector
            items = await self._list(base, params, call, seconds=seconds)
        states = [_to_workload(item, query.kind) for item in items]
        states.sort(key=lambda s: (s.namespace, s.name))
        return list(states)

    async def _rollouts(
        self, query: K8sRolloutHistoryQuery, ctx: ExecutionContext, call: _Call, seconds: float
    ) -> list[ResultRecord]:
        scope_selector = self._scope_selector(query.cluster, ctx)
        path = f"/apis/apps/v1/namespaces/{query.namespace}/deployments/{query.deployment}"
        deployment = await self._get(path, call, seconds=seconds)
        if deployment is None or not _in_scope(deployment, scope_selector):
            return []  # missing, or outside the scope's selector (reported as not found)
        uid = _str(_obj(deployment, "metadata"), "uid")
        match_labels = _obj(deployment, "spec", "selector", "matchLabels")
        params: dict[str, str] = {}
        if match_labels:
            params["labelSelector"] = ",".join(
                f"{k}={v}" for k, v in sorted(match_labels.items()) if isinstance(v, str)
            )
        items = await self._list(
            f"/apis/apps/v1/namespaces/{query.namespace}/replicasets",
            params,
            call,
            seconds=seconds,
        )
        rollouts: list[Rollout] = []
        for item in items:
            meta = _obj(item, "metadata")
            owners = _list(meta, "ownerReferences")
            if uid and not any(_str(o, "uid") == uid for o in owners):
                continue
            annotations = _obj(meta, "annotations")
            revision = _str(annotations, _REVISION_ANNOTATION)
            created = _time(meta, "creationTimestamp")
            if revision is None or not revision.isdigit() or created is None:
                continue
            if not query.range.start <= created <= query.range.end:
                continue
            rollouts.append(
                Rollout(
                    namespace=query.namespace,
                    deployment=query.deployment,
                    revision=int(revision),
                    images=_images(_obj(item, "spec", "template", "spec")),
                    change_cause=_str(annotations, _CHANGE_CAUSE_ANNOTATION),
                    created_at=created,
                )
            )
        rollouts.sort(key=lambda r: r.revision, reverse=True)
        return list(rollouts)

    async def _events_in_scope(
        self,
        events: list[K8sEvent],
        namespace: str,
        selector: str,
        call: _Call,
        seconds: float,
    ) -> list[K8sEvent]:
        """The events whose involved object is listed by the scope selector (fail closed)."""
        kinds = sorted({e.involved_object.partition("/")[0] for e in events} & _EVENT_KINDS.keys())
        allowed: set[str] = set()
        for kind in kinds:
            base = _WORKLOAD_PATHS[_EVENT_KINDS[kind]].format(ns=namespace)
            items = await self._list(base, {"labelSelector": selector}, call, seconds=seconds)
            for item in items:
                name = _str(_obj(item, "metadata"), "name")
                if name is not None:
                    allowed.add(f"{kind}/{name}")
        return [e for e in events if e.involved_object in allowed]

    def _scope_selector(self, cluster: str, ctx: ExecutionContext) -> str | None:
        """The scope's label selector for this cluster connection, validated (or ``None``)."""
        entry = next(
            (
                k
                for k in ctx.scope.kubernetes
                if k.cluster == cluster and k.data_source == ctx.connection.name
            ),
            None,
        )
        if entry is None or not entry.label_selector:
            return None
        _check_selector(entry.label_selector)
        return entry.label_selector

    def _label_selector(self, query: K8sWorkloadStateQuery, ctx: ExecutionContext) -> str | None:
        parts: list[str] = []
        if query.kind is not WorkloadKind.NODE:
            scope_selector = self._scope_selector(query.cluster, ctx)
            if scope_selector:
                parts.append(scope_selector)
        if query.label_selector:
            _check_selector(query.label_selector)
            parts.append(query.label_selector)
        return ",".join(parts) or None

    # -- wire -----------------------------------------------------------------------------------

    async def _configuration(self) -> Configuration:
        conn = self._connection
        config = Configuration()
        try:
            if conn.in_cluster:
                incluster_config.load_incluster_config(client_configuration=config)  # pyright: ignore[reportUnknownMemberType]
            elif conn.kubeconfig is not None:
                await kube_config.load_kube_config(  # pyright: ignore[reportUnknownMemberType]
                    config_file=str(conn.kubeconfig),
                    context=conn.context,
                    client_configuration=config,
                    persist_config=False,
                )
            else:
                config.host = conn.server or ""
                if conn.token is not None:
                    config.api_key = {"authorization": conn.token.get_secret_value()}
                    config.api_key_prefix = {"authorization": "Bearer"}
                config.verify_ssl = conn.verify_tls
                if conn.ca_file is not None:
                    config.ssl_ca_cert = str(conn.ca_file)
        except Exception:  # noqa: BLE001 - any loader failure; its text may hold credentials
            raise SourceRejected(
                "kubernetes: the connection configuration could not be loaded"
            ) from None
        config.retries = None  # no client-side retries: the investigation decides
        return config

    async def _get(self, path: str, call: _Call, *, seconds: float) -> Json | None:
        status, payload = await self._request(path, {}, call, seconds=seconds)
        if status == 404:
            return None
        return payload

    async def _list(
        self,
        path: str,
        params: dict[str, str],
        call: _Call,
        *,
        seconds: float,
        limit: int | None = None,
    ) -> list[Json]:
        cap = limit or self._connection.max_list_items
        items: list[Json] = []
        continue_token: str | None = None
        while True:
            page_params = {**params, "limit": str(min(_SERVER_PAGE, cap))}
            if continue_token:
                page_params["continue"] = continue_token
            status, payload = await self._request(path, page_params, call, seconds=seconds)
            if status == 404:
                raise QueryInvalid("kubernetes: the requested collection does not exist")
            items.extend(_list(payload, "items"))
            continue_token = _str(_obj(payload, "metadata"), "continue")
            if len(items) >= cap:
                if continue_token or len(items) > cap:
                    call.partial = limit is None
                return items[:cap]
            if not continue_token:
                return items

    async def _request(
        self, path: str, params: dict[str, str], call: _Call, *, seconds: float
    ) -> tuple[int, Json]:
        api = await self.api_client()
        query = list(params.items())
        call.requests.append(f"GET {path}" + (f"?{urlencode(query)}" if query else ""))
        try:
            method, url, headers, _, _ = await api.param_serialize(  # pyright: ignore[reportUnknownMemberType]
                method="GET",
                resource_path=path,
                query_params=query,
                header_params={"Accept": "application/json"},
                auth_settings=["BearerToken"],
            )
            response = await api.call_api(
                method, url, header_params=headers, _request_timeout=seconds
            )
            status = cast("int", response.status)  # pyright: ignore[reportUnknownMemberType]
            data = cast("bytes", await response.read())
        except ReadOnlyViolation:
            raise
        except TimeoutError:
            raise SourceTimeout("kubernetes: the API server did not answer in time") from None
        except ApiException as exc:
            raise _status_error(int(exc.status or 0)) from None  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        except (aiohttp.ClientError, OSError):
            raise SourceUnavailable("kubernetes: the API server could not be reached") from None
        if status == 404:
            return 404, {}
        if not 200 <= status < 300:
            raise _status_error(status)
        try:
            payload: object = json.loads(data)
        except ValueError:
            raise SourceUnavailable(
                "kubernetes: the API server sent an unreadable answer"
            ) from None
        if not isinstance(payload, dict):
            raise SourceUnavailable("kubernetes: the API server sent an unexpected answer")
        return status, cast("Json", payload)

    def _source_link(self, call: _Call) -> AnyUrl:
        if self._connection.web_url:
            return AnyUrl(self._connection.web_url)
        first = call.requests[0].removeprefix("GET ") if call.requests else "/"
        path = first.split("?", 1)[0]
        server = self._connection.server
        if server is None and self._api is not None:
            server = str(self._api.configuration.host)  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        return AnyUrl((server or "https://kubernetes.default.svc").rstrip("/") + path)

    # -- pagination -----------------------------------------------------------------------------

    def _digest(self, query: BaseModel) -> str:
        material = f"{self._connection.ref.name}\n{query.model_dump_json()}".encode()
        return hashlib.sha256(material).hexdigest()[:16]

    def _encode_token(self, offset: int, query: BaseModel) -> str:
        payload = json.dumps({"o": offset, "d": self._digest(query)}, separators=(",", ":"))
        return _CURSOR_PREFIX + base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")

    def _decode_token(self, token: str | None, query: BaseModel) -> int:
        if token is None:
            return 0
        invalid = QueryInvalid("kubernetes: invalid page token")
        if not token.startswith(_CURSOR_PREFIX):
            raise invalid
        body = token.removeprefix(_CURSOR_PREFIX)
        try:
            raw: object = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        except (ValueError, binascii.Error):
            raise invalid from None
        if not isinstance(raw, dict):
            raise invalid
        decoded = cast("Json", raw)
        offset = decoded.get("o")
        if not isinstance(offset, int) or offset < 0 or decoded.get("d") != self._digest(query):
            raise invalid
        return offset


def _status_error(status: int) -> ConnectorError:
    """Map an HTTP status to an SPI error; the response body never reaches the message (C9)."""
    if status in {401, 403}:
        reason = "unauthorised" if status == 401 else "forbidden"
        return SourceRejected(f"kubernetes: the API server refused the request ({reason})")
    if status in {400, 404, 410, 422}:
        return QueryInvalid(f"kubernetes: the API server rejected the query (HTTP {status})")
    return SourceUnavailable(f"kubernetes: the API server failed (HTTP {status})")


type _Requirement = tuple[str, str, frozenset[str]]
"""(key, operator, values): operator is one of ``=``, ``!=``, ``in``, ``notin``, ``exists``,
``!exists``."""


def _split_requirements(selector: str) -> list[str]:
    parts: list[str] = []
    depth, start = 0, 0
    for i, char in enumerate(selector):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                raise QueryInvalid("kubernetes: malformed label selector")
        elif char == "," and depth == 0:
            parts.append(selector[start:i])
            start = i + 1
    if depth != 0:
        raise QueryInvalid("kubernetes: malformed label selector")
    parts.append(selector[start:])
    return [p.strip() for p in parts]


def _requirement(text: str) -> _Requirement:
    invalid = QueryInvalid("kubernetes: malformed label selector")
    if match := _SET_REQUIREMENT.fullmatch(text):
        values = frozenset(v.strip() for v in match["values"].split(","))
        if not values or not all(v and _LABEL_VALUE.fullmatch(v) for v in values):
            raise invalid
        key, op = match["key"], match["op"]
    elif match := _EQUALITY_REQUIREMENT.fullmatch(text):
        if not _LABEL_VALUE.fullmatch(match["value"]):
            raise invalid
        key, values = match["key"], frozenset({match["value"]})
        op = "!=" if match["op"] == "!=" else "="
    elif text.startswith("!"):
        key, op, values = text[1:].strip(), "!exists", frozenset[str]()
    else:
        key, op, values = text, "exists", frozenset[str]()
    if not _LABEL_KEY.fullmatch(key):
        raise invalid
    return key, op, values


def _parse_selector(selector: str) -> list[_Requirement]:
    if not _LABEL_SELECTOR.fullmatch(selector):
        raise QueryInvalid("kubernetes: label selector contains forbidden characters")
    return [_requirement(part) for part in _split_requirements(selector)]


def _check_selector(selector: str) -> None:
    _parse_selector(selector)


def matches_label_selector(selector: str, labels: dict[str, str]) -> bool:
    """True when ``labels`` satisfy the Kubernetes label ``selector`` (equality- and set-based).

    Raises :class:`QueryInvalid` for a malformed selector.
    """
    for key, op, values in _parse_selector(selector):
        value = labels.get(key)
        satisfied = {
            "=": value is not None and value in values,
            "in": value is not None and value in values,
            "!=": value is None or value not in values,
            "notin": value is None or value not in values,
            "exists": value is not None,
            "!exists": value is None,
        }[op]
        if not satisfied:
            return False
    return True


def _in_scope(item: Json, selector: str | None) -> bool:
    """True when the fetched object's ``metadata.labels`` satisfy the scope selector."""
    if selector is None:
        return True
    raw = _obj(item, "metadata", "labels")
    labels = {k: v for k, v in raw.items() if isinstance(v, str)}
    return matches_label_selector(selector, labels)


def _involved_object_selector(value: str) -> str:
    kind, _, name = value.rpartition("/")
    if not _K8S_NAME.fullmatch(name) or (kind and not _K8S_KIND.fullmatch(kind)):
        raise QueryInvalid("kubernetes: involved_object must be '<name>' or '<Kind>/<name>'")
    selector = f"involvedObject.name={name}"
    return f"involvedObject.kind={kind},{selector}" if kind else selector


# -- JSON helpers (API objects are read as plain JSON; only the needed fields are kept) ----------


def _obj(value: object, *keys: str) -> Json:
    current: object = value
    for key in keys:
        if not isinstance(current, dict):
            return {}
        current = cast("Json", current).get(key)
    return cast("Json", current) if isinstance(current, dict) else {}


def _list(value: Json, key: str) -> list[Json]:
    items = value.get(key)
    if not isinstance(items, list):
        return []
    return [cast("Json", i) for i in cast("list[object]", items) if isinstance(i, dict)]


def _str(value: Json, key: str) -> str | None:
    item = value.get(key)
    return item if isinstance(item, str) else None


def _int(value: Json, key: str) -> int | None:
    item = value.get(key)
    return item if isinstance(item, int) and not isinstance(item, bool) else None


def _time(value: Json, key: str) -> datetime | None:
    text = _str(value, key)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _to_event(item: Json, namespace: str) -> K8sEvent | None:
    meta = _obj(item, "metadata")
    involved = _obj(item, "involvedObject")
    last = (
        _time(item, "lastTimestamp")
        or _time(_obj(item, "series"), "lastObservedTime")
        or _time(item, "eventTime")
        or _time(meta, "creationTimestamp")
    )
    first = _time(item, "firstTimestamp") or _time(item, "eventTime") or last
    if last is None:
        return None
    kind = _str(involved, "kind") or "Object"
    name = _str(involved, "name") or "?"
    count = _int(item, "count") or _int(_obj(item, "series"), "count") or 1
    return K8sEvent(
        namespace=_str(meta, "namespace") or namespace,
        type=_str(item, "type") or "Normal",
        reason=_str(item, "reason") or "",
        message=_str(item, "message") or "",
        involved_object=f"{kind}/{name}",
        count=max(1, count),
        first_timestamp=first,
        last_timestamp=last,
    )


def _images(pod_spec: Json) -> tuple[str, ...]:
    images = [_str(c, "image") for c in _list(pod_spec, "containers")]
    return tuple(i for i in images if i)


def _resources(pod_spec: Json) -> dict[str, str]:
    out: dict[str, str] = {}
    for container in _list(pod_spec, "containers"):
        name = _str(container, "name") or "?"
        for bound in ("requests", "limits"):
            for resource, quantity in _obj(container, "resources", bound).items():
                if isinstance(quantity, str | int | float):
                    out[f"{name}.{bound}.{resource}"] = str(quantity)
    return out


def _conditions(status: Json) -> list[WorkloadCondition]:
    return [
        WorkloadCondition(
            type=_str(c, "type") or "?",
            status=_str(c, "status") or "Unknown",
            reason=_str(c, "reason"),
            message=_str(c, "message"),
        )
        for c in _list(status, "conditions")
    ]


def _container_conditions(status: Json) -> tuple[list[WorkloadCondition], int]:
    conditions: list[WorkloadCondition] = []
    restarts = 0
    for cs in [*_list(status, "initContainerStatuses"), *_list(status, "containerStatuses")]:
        name = _str(cs, "name") or "?"
        restarts += _int(cs, "restartCount") or 0
        for state_key, label in (("state", "container"), ("lastState", "container-last")):
            for phase, detail in _obj(cs, state_key).items():
                if not isinstance(detail, dict):
                    continue
                info = cast("Json", detail)
                conditions.append(
                    WorkloadCondition(
                        type=f"{label}/{name}",
                        status=phase,
                        reason=_str(info, "reason"),
                        message=_str(info, "message"),
                    )
                )
    return conditions, restarts


def _to_workload(item: Json, kind: WorkloadKind) -> WorkloadState:
    meta = _obj(item, "metadata")
    spec = _obj(item, "spec")
    status = _obj(item, "status")
    name = _str(meta, "name") or "?"
    namespace = _str(meta, "namespace") or ""
    conditions = _conditions(status)
    match kind:
        case WorkloadKind.POD:
            extra, restarts = _container_conditions(status)
            phase = _str(status, "phase")
            if phase:
                conditions.insert(0, WorkloadCondition(type="Phase", status=phase))
            return WorkloadState(
                workload_kind=kind.value,
                namespace=namespace,
                name=name,
                restarts=restarts,
                images=_images(spec),
                node=_str(spec, "nodeName"),
                conditions=(*conditions, *extra),
                resources=_resources(spec),
            )
        case WorkloadKind.NODE:
            allocatable = {
                f"allocatable.{k}": str(v)
                for k, v in _obj(status, "allocatable").items()
                if isinstance(v, str | int | float)
            }
            return WorkloadState(
                workload_kind=kind.value,
                namespace="",
                name=name,
                node=name,
                conditions=tuple(conditions),
                resources=allocatable,
            )
        case WorkloadKind.DAEMONSET:
            desired = _int(status, "desiredNumberScheduled")
            ready = _int(status, "numberReady") or 0
        case WorkloadKind.DEPLOYMENT | WorkloadKind.REPLICASET | WorkloadKind.STATEFULSET:
            desired = _int(spec, "replicas")
            ready = _int(status, "readyReplicas") or 0
    template = _obj(spec, "template", "spec")
    return WorkloadState(
        workload_kind=kind.value,
        namespace=namespace,
        name=name,
        replicas_desired=desired,
        replicas_ready=ready,
        images=_images(template),
        conditions=tuple(conditions),
        resources=_resources(template),
    )


# -- per-record byte cap (C8) ---------------------------------------------------------------------


def _json_size(data: object) -> int:
    return len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode())


def _longest_string(data: object) -> tuple[object, str | int, str] | None:
    """(container, key, value) of the longest truncatable string."""
    best: tuple[object, str | int, str] | None = None
    stack: list[object] = [data]
    while stack:
        node = stack.pop()
        entries: list[tuple[str | int, object]]
        if isinstance(node, dict):
            entries = [(k, v) for k, v in cast("Json", node).items() if k not in _PROTECTED_KEYS]
        elif isinstance(node, list):
            entries = list(enumerate(cast("list[object]", node)))
        else:
            continue
        for key, value in entries:
            if isinstance(value, str):
                if best is None or len(value) > len(best[2]):
                    best = (cast("object", node), key, value)
            else:
                stack.append(value)
    return best


def _drop_one_item(data: Json) -> bool:
    """Remove the last element of the largest list/dict value (images, conditions, resources)."""
    candidates = [k for k, v in data.items() if isinstance(v, list | dict) and v]
    if not candidates:
        return False
    key = max(candidates, key=lambda k: _json_size(data[k]))
    value = data[key]
    if isinstance(value, list):
        cast("list[object]", value).pop()
    else:
        mapping = cast("Json", value)
        mapping.pop(next(reversed(mapping)))
    return True


def _cap_record[R: ResultRecord](record: R, cap: int) -> R:
    if len(record.model_dump_json().encode()) <= cap:
        return record
    data = cast("Json", record.model_dump(mode="json"))
    data["truncated"] = True
    for _ in range(256):
        overflow = _json_size(data) - cap
        if overflow <= 0:
            break
        found = _longest_string(data)
        if found is not None and len(found[2]) > 32:
            container, key, text = found
            keep = max(16, len(text.encode()) - overflow - 8)
            shortened = text.encode()[:keep].decode("utf-8", errors="ignore") + "..."
            if isinstance(container, dict):
                cast("Json", container)[cast("str", key)] = shortened
            else:
                cast("list[object]", container)[cast("int", key)] = shortened
        elif not _drop_one_item(data):
            break
    return type(record).model_validate(data)
