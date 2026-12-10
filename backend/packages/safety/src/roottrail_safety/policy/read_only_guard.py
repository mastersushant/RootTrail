"""Read-only wire guards (connector-spi C7, research R15). Deny by default.

* ``ReadOnlyGuard``: (method, path) allow-lists for HTTP connectors, pinned to a non-empty host
  allow-list, usable as an httpx ``AsyncBaseTransport`` wrapper (``ReadOnlyTransport``) or as
  request + response event hooks. Redirects are refused, never followed: each hop would be a new
  request the connector did not choose.
* ``KubernetesCallGuard``: implements ``roottrail_connectors.spi.CallGuard``.
* ``GitArgvGuard``: implements ``roottrail_connectors.spi.ArgvGuard``.

The allow-lists are data; anything not on them raises ``ReadOnlyViolation`` before the request or
subprocess exists. The policy layer (``PolicyEnforcingConnector``) records the refusal as a
``POLICY_DECISION(deny)`` step and an ``EXTERNAL_CALL_BLOCKED`` audit event.
"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final
from urllib.parse import unquote

import httpx

from roottrail_connectors.spi import ReadOnlyViolation

__all__ = [
    "ALERTSOURCE_RULES",
    "ELASTICSEARCH_RULES",
    "GIT_SUBCOMMANDS",
    "KUBERNETES_RESOURCES",
    "KUBERNETES_VERBS",
    "PROMETHEUS_RULES",
    "GitArgvGuard",
    "HttpRule",
    "KubernetesCallGuard",
    "ReadOnlyGuard",
    "ReadOnlyTransport",
]


@dataclass(frozen=True, slots=True)
class HttpRule:
    methods: frozenset[str]
    path: re.Pattern[str]
    template: str
    """Path template recorded in audit events, e.g. ``/{index}/_search``."""


def _rule(methods: Iterable[str], pattern: str, template: str) -> HttpRule:
    return HttpRule(frozenset(methods), re.compile(pattern), template)


PROMETHEUS_RULES: Final = (
    _rule(("GET", "POST"), r"^/api/v1/query$", "/api/v1/query"),
    _rule(("GET", "POST"), r"^/api/v1/query_range$", "/api/v1/query_range"),
    _rule(("GET",), r"^/api/v1/series$", "/api/v1/series"),
    _rule(("GET",), r"^/api/v1/labels$", "/api/v1/labels"),
    _rule(
        ("GET",), r"^/api/v1/label/[A-Za-z_][A-Za-z0-9_]*/values$", "/api/v1/label/{name}/values"
    ),
)
ELASTICSEARCH_RULES: Final = (
    # Index patterns: one path segment of [A-Za-z0-9._*-] starting with [A-Za-z0-9], so no API
    # endpoint ("_..."), no hidden/system index (".security-7"), no all-wildcard ("*", "*foo").
    _rule(("GET", "POST"), r"^/[A-Za-z0-9][A-Za-z0-9*._-]{0,254}/_search$", "/{index}/_search"),
    _rule(("GET",), r"^/_cat/indices$", "/_cat/indices"),
)
ALERTSOURCE_RULES: Final = (
    _rule(("GET",), r"^/api/v2/silences$", "/api/v2/silences"),
    _rule(
        ("GET",),
        r"^/api/alertmanager/grafana/api/v2/silences$",
        "/api/alertmanager/grafana/api/v2/silences",
    ),
)

_SEGMENT_SAFE = re.compile(r"^(?:_[a-z_]+|api|v[0-9]+|[a-z_]{1,32})$")


def _sanitised(method: str, path: str) -> str:
    """Method + path with non-literal segments replaced, for the audit record of a refusal."""
    segments = ["{}" if not _SEGMENT_SAFE.fullmatch(s) else s for s in path.split("/") if s]
    return f"{method} /{'/'.join(segments)}"[:200]


class ReadOnlyGuard:
    """Method/path allow-list for one HTTP connector."""

    def __init__(
        self,
        connector: str,
        rules: Sequence[HttpRule],
        *,
        base_path: str = "",
        allowed_hosts: Iterable[str] = (),
    ) -> None:
        self._connector = connector
        self._rules = tuple(rules)
        self._base = "/" + base_path.strip("/") if base_path.strip("/") else ""
        self._hosts = frozenset(h.strip().lower() for h in allowed_hosts if h.strip())
        if not self._hosts:
            # An empty allow-list would disable host pinning (SSRF to metadata/internal hosts).
            msg = f"{connector}: allowed_hosts must name at least one host"
            raise ValueError(msg)

    @property
    def connector(self) -> str:
        return self._connector

    def check(self, method: str, url: httpx.URL | str) -> str:
        """Return the matched path template; raise ``ReadOnlyViolation`` otherwise."""
        parsed = httpx.URL(url) if isinstance(url, str) else url
        method = method.upper()
        raw_path = parsed.raw_path.decode("ascii", errors="replace").split("?", 1)[0]
        decoded = unquote(raw_path)
        if parsed.host.lower() not in self._hosts:
            raise self._deny(method, decoded, "host not allowed")
        canonical = raw_path.replace("%2A", "*").replace("%2a", "*")
        if ".." in decoded or "//" in decoded or "\\" in decoded or decoded != canonical:
            raise self._deny(method, decoded, "path not canonical")
        if self._base:
            if not decoded.startswith(self._base + "/"):
                raise self._deny(method, decoded, "path outside the base path")
            decoded = decoded[len(self._base) :]
        for rule in self._rules:
            if method in rule.methods and rule.path.fullmatch(decoded):
                return rule.template
        raise self._deny(method, decoded, "operation not allow-listed")

    def _deny(self, method: str, path: str, reason: str) -> ReadOnlyViolation:
        return ReadOnlyViolation(f"{self._connector}: {reason}", operation=_sanitised(method, path))

    def check_response(self, response: httpx.Response) -> None:
        """Refuse a redirect: it is never followed (``ReadOnlyViolation``)."""
        if response.has_redirect_location:
            request = response.request
            raise self._deny(request.method.upper(), unquote(request.url.path), "redirect refused")

    async def event_hook(self, request: httpx.Request) -> None:
        """httpx ``event_hooks={"request": [guard.event_hook]}``: raises before sending.
        Register ``response_event_hook`` too, so redirects are refused."""
        self.check(request.method, request.url)

    async def response_event_hook(self, response: httpx.Response) -> None:
        """httpx ``event_hooks={"response": [guard.response_event_hook]}``: refuses a redirect
        before the client could follow it."""
        self.check_response(response)


class ReadOnlyTransport(httpx.AsyncBaseTransport):
    """Wraps the real transport: a refused request never reaches the network, and a redirect
    response is refused (closed, ``ReadOnlyViolation``) so the client never follows it."""

    def __init__(self, guard: ReadOnlyGuard, inner: httpx.AsyncBaseTransport | None = None) -> None:
        self._guard = guard
        self._inner = inner or httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self._guard.check(request.method, request.url)
        response = await self._inner.handle_async_request(request)
        if response.has_redirect_location:
            await response.aclose()
            response.request = request
            self._guard.check_response(response)
        return response

    async def aclose(self) -> None:
        await self._inner.aclose()


# --- Kubernetes ---------------------------------------------------------------------------------

KUBERNETES_VERBS: Final = frozenset({"get", "list"})
KUBERNETES_RESOURCES: Final = frozenset(
    {
        "pods",
        "events",
        "deployments",
        "replicasets",
        "statefulsets",
        "daemonsets",
        "nodes",
        "namespaces",
    }
)


class KubernetesCallGuard:
    """``get``/``list`` on the allow-listed resources only; never ``secrets``, ``watch``,
    ``create``, ``patch``, ``delete``, ``exec`` or log streaming (subresources are refused)."""

    def check(self, verb: str, resource: str) -> None:
        v = verb.strip().lower()
        r = resource.strip().lower()
        if v not in KUBERNETES_VERBS or r not in KUBERNETES_RESOURCES:
            raise ReadOnlyViolation(
                "kubernetes: operation not allow-listed",
                operation=f"{v[:20]} {r[:60]}",
            )


# --- git ---------------------------------------------------------------------------------------

GIT_SUBCOMMANDS: Final = frozenset({"fetch", "log", "show", "diff", "rev-parse", "cat-file"})

# No "-C", "--git-dir" or "--work-tree": the repository is the executor's working directory
# (``cwd``), so a query can never point git at another repository or directory.
_GLOBAL_FLAGS: Final = frozenset({"--no-pager", "--no-replace-objects", "--literal-pathspecs"})

_HISTORY_FLAGS: Final = frozenset(
    {
        "--numstat",
        "--shortstat",
        "--stat",
        "--no-merges",
        "--first-parent",
        "--no-color",
        "--no-decorate",
        "--name-status",
        "--name-only",
        "--no-renames",
        "--find-renames",
        "-M",
        "-z",
        "--reverse",
        "--no-ext-diff",
        "--no-textconv",
        "--no-patch",
        "-s",
        "--patch",
        "-p",
        "--root",
        "--end-of-options",
    }
)
_HISTORY_PREFIXES: Final = (
    "--format=",
    "--pretty=",
    "--since=",
    "--until=",
    "--after=",
    "--before=",
    "--max-count=",
    "--skip=",
    "--date=",
    "--stat=",
    "--unified=",
    "--abbrev=",
)
_FLAGS: Final[dict[str, frozenset[str]]] = {
    "fetch": frozenset(
        {"--prune", "--quiet", "-q", "--no-tags", "--tags", "--no-write-fetch-head"}
    ),
    "log": _HISTORY_FLAGS,
    "show": _HISTORY_FLAGS,
    "diff": _HISTORY_FLAGS,
    "rev-parse": frozenset(
        {"--verify", "--quiet", "-q", "--abbrev-ref", "--short", "--end-of-options"}
    ),
    "cat-file": frozenset({"-t", "-s", "-p", "-e"}),
}
_PREFIXES: Final[dict[str, tuple[str, ...]]] = {
    "fetch": ("--depth=", "--shallow-since="),
    "log": _HISTORY_PREFIXES,
    "show": _HISTORY_PREFIXES,
    "diff": _HISTORY_PREFIXES,
    "rev-parse": ("--short=",),
    "cat-file": (),
}
_SHORT_WITH_NUMBER = re.compile(r"^-(?:n|U)[0-9]{1,6}$")
# No ":": "rev:path", ":/text" and ":0:path" would read blobs outside GitScope.paths.
_REVISION = re.compile(r"^[A-Za-z0-9._/@^~{}+-]{1,255}$")
_REFSPEC = re.compile(r"^\+?refs/[A-Za-z0-9._/*-]{1,200}:refs/[A-Za-z0-9._/*-]{1,200}$")
_PATH = re.compile(r"^[^\x00-\x1f:\\][^\x00-\x1f\\]{0,1023}$")


class GitArgvGuard:
    """Allow-listed git subcommands and flags; revisions before ``--``, plain paths after it.

    The caller runs git with ``cwd`` set to the service's repository cache: ``-C``, ``--git-dir``
    and ``--work-tree`` are refused, and so are revisions containing ``:`` (``HEAD:path``), so
    reads stay inside the repository and ``GitScope.paths``."""

    def check(self, argv: Sequence[str]) -> None:
        args = list(argv)
        if args and args[0] == "git":
            args = args[1:]
        i = 0
        while i < len(args) and args[i].startswith("-"):
            flag = args[i]
            if flag in _GLOBAL_FLAGS:
                i += 1
            else:
                raise self._deny("global option not allowed", "global-option")
        if i >= len(args) or args[i] not in GIT_SUBCOMMANDS:
            raise self._deny("subcommand not allow-listed", "subcommand")
        sub = args[i]
        rest = args[i + 1 :]
        after_separator = False
        for arg in rest:
            if after_separator:
                if not _PATH.fullmatch(arg) or arg.startswith(("/", "-")) or _has_dotdot(arg):
                    raise self._deny("path not allowed", sub)
                continue
            if arg == "--":
                if sub in {"fetch", "cat-file", "rev-parse"}:
                    raise self._deny("no paths for this subcommand", sub)
                after_separator = True
            elif arg.startswith("-"):
                if not (
                    arg in _FLAGS[sub]
                    or (arg.startswith(_PREFIXES[sub]) and "\n" not in arg)
                    or (sub in {"log", "show", "diff"} and _SHORT_WITH_NUMBER.fullmatch(arg))
                ):
                    raise self._deny("option not allow-listed", sub)
            elif sub == "fetch":
                if arg != "origin" and not _REFSPEC.fullmatch(arg):
                    raise self._deny("fetch target not allowed", sub)
            elif not _REVISION.fullmatch(arg):
                raise self._deny("revision not allowed", sub)

    @staticmethod
    def _deny(reason: str, sub: str) -> ReadOnlyViolation:
        return ReadOnlyViolation(f"git: {reason}", operation=f"git {sub}"[:60])


def _has_dotdot(path: str) -> bool:
    return any(part == ".." for part in path.split("/"))
