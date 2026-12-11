"""The guarded Kubernetes API client: every request is classified and checked before it is sent.

``GuardedApiClient`` subclasses the official asyncio client (``kubernetes.aio``) and overrides
``call_api``, the single method every generated API call and every raw request goes through. It
maps the request to a Kubernetes ``(verb, resource)`` pair (``GET`` on a collection is ``list``, on
a named object ``get``; ``watch=true`` is ``watch``; ``POST``/``PUT``/``PATCH``/``DELETE`` are
``create``/``update``/``patch``/``delete``; subresources such as ``pods/exec``, ``pods/log`` or
``services/proxy`` keep their ``/<sub>`` suffix) and calls the injected ``CallGuard``
(``roottrail_safety.policy.KubernetesCallGuard``) first, so a refused request never reaches the
wire. Requests to any host other than the configured API server are refused too.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Final, override
from urllib.parse import parse_qs, urlsplit

from kubernetes.aio.client import ApiClient, Configuration

from roottrail_connectors.spi import ReadOnlyViolation

if TYPE_CHECKING:
    from kubernetes.aio.client import rest

    from roottrail_connectors.spi import CallGuard

__all__ = ["GuardedApiClient", "classify_request"]

_METHOD_VERBS: Final = {
    "POST": "create",
    "PUT": "update",
    "PATCH": "patch",
    "DELETE": "delete",
    "HEAD": "get",
    "OPTIONS": "options",
}
_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,252}$")


def classify_request(method: str, url: str) -> tuple[str, str]:
    """``(verb, resource)`` of a Kubernetes API request; unknown shapes map to ``unknown``."""
    parts = urlsplit(url)
    segments = [s for s in parts.path.split("/") if s]
    query = parse_qs(parts.query)
    method = method.upper()

    rest_segments: list[str]
    if len(segments) >= 2 and segments[0] == "api":  # /api/v1/...
        rest_segments = segments[2:]
    elif len(segments) >= 3 and segments[0] == "apis":  # /apis/<group>/<version>/...
        rest_segments = segments[3:]
    else:
        return method.lower(), "unknown"
    if len(rest_segments) >= 2 and rest_segments[0] == "namespaces" and len(rest_segments) != 2:
        rest_segments = rest_segments[2:]  # /namespaces/<ns>/<resource>/...
    if not rest_segments or not all(_SEGMENT.fullmatch(s) for s in rest_segments):
        return method.lower(), "unknown"
    resource = rest_segments[0]
    named = len(rest_segments) >= 2
    if len(rest_segments) >= 3:
        resource = f"{resource}/{'/'.join(rest_segments[2:])}"  # subresource: always refused

    if method == "GET":
        if any(v.lower() in {"true", "1"} for v in query.get("watch", [])):
            verb = "watch"
        else:
            verb = "get" if named else "list"
    else:
        verb = _METHOD_VERBS.get(method, method.lower())
        if verb == "delete" and not named:
            verb = "deletecollection"
    return verb, resource


class GuardedApiClient(ApiClient):
    """``kubernetes.aio`` API client that checks every request with a ``CallGuard`` first."""

    def __init__(self, configuration: Configuration, guard: CallGuard) -> None:
        super().__init__(configuration)  # pyright: ignore[reportUnknownMemberType]
        self._guard = guard
        host = urlsplit(str(configuration.host))
        self._origin = (host.scheme.lower(), host.netloc.lower())
        self._base_path = host.path.rstrip("/")
        self.requests: list[str] = []
        """Method + path + query of every request sent (no headers, no bodies)."""

    @override
    async def call_api(
        self,
        method: str,
        url: str,
        header_params: Any = None,
        body: Any = None,
        post_params: Any = None,
        _request_timeout: Any = None,
        _preload_content: bool = True,
    ) -> rest.RESTResponse:
        parts = urlsplit(url)
        if (parts.scheme.lower(), parts.netloc.lower()) != self._origin:
            raise ReadOnlyViolation(
                "kubernetes: request to a host other than the API server", operation="host"
            )
        path = parts.path.removeprefix(self._base_path)
        relative = path + (f"?{parts.query}" if parts.query else "")
        verb, resource = classify_request(method, relative)
        if body is not None or post_params:
            verb = _METHOD_VERBS.get(method.upper(), "write") if verb in {"get", "list"} else verb
        self._guard.check(verb, resource)
        self.requests.append(f"{method.upper()} {relative}")
        return await super().call_api(  # pyright: ignore[reportUnknownMemberType]
            method,
            url,
            header_params=header_params,
            body=body,
            post_params=post_params,
            _request_timeout=_request_timeout,
            _preload_content=_preload_content,
        )
