"""Connector wiring: implementations wrapped in the safety decorators (T052, research R21 rule 3).

Only this module constructs connector implementations. Every implementation is wrapped exactly as

    PolicyEnforcingConnector → TracingConnector → RedactingConnector → implementation

(the caller talks to the policy decorator, which calls tracing, which calls redaction, which calls
the implementation), and only the outermost decorator is handed out: `roottrail_investigation` and
the MCP tool executor see decorated `Connector`s from the `ConnectorRegistry`, never an
implementation. Tracing and redaction are built once per connection; the policy decorator is bound
per run (`ConnectorRegistry.for_run`) because it spends that run's `BudgetLedger` and checks that
service's kill switch.

Connections come from Helm values (`roottrail.connectors.connections`, named by
`ServiceDataSource.connection_ref`); credentials are read from the connection's mounted Secret
files, never from the database. Implementation factories are registered per connector type
(`prometheus`, `elasticsearch`, `opensearch`, `kubernetes`, `git`: `default_factories`).

Options (all strings) per type:

- `prometheus`: `base-url` (required), `public-url`, `link-template`; Secret keys `token` (Bearer)
  or `username` + `password` (Basic).
- `elasticsearch` / `opensearch`: `base-url` (required), `public-url`, `link-template`,
  `timestamp-field` (default `@timestamp`), `message-fields` (comma separated); Secret keys
  `api-key` (`ApiKey`), `token` (Bearer) or `username` + `password` (Basic).
- `kubernetes`: `cluster` (required) and one of `in-cluster: "true"`, `kubeconfig` (+ `context`)
  or `server` (+ Secret key `token`, `ca-file`, `verify-tls`); `web-url`.
- `git`: `remote-url` (required), `repo`, `mirror-dir` (default: a per-connection directory under
  the temp directory), `allowed-protocols` (comma separated, default `https,ssh`),
  `commit-link-template`, `web-url`, `ssh-command`; Secret key `token` (HTTP token).

HTTP connectors get a `ReadOnlyTransport(ReadOnlyGuard(...))` pinned to the host of `base-url`.

Development-only connection settings are refused at start-up unless `ROOTTRAIL_PROFILE` is `local`
or `test` (`dev_profile`): a kubeconfig whose users run a credential plugin (`exec` or
`auth-provider`: a command run inside the worker) or that sets `insecure-skip-tls-verify`;
`verify-tls: "false"`; and git protocols other than `https` and `ssh` (`file`, `http`, `git`).

The registry, the Mattermost client and the model gateway are built only by `roottrail-worker`;
`roottrail-api` builds none of them (plan P15; checked by
tests/architecture/test_api_has_no_outbound_clients.py).
"""

import base64
import tempfile
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, cast
from urllib.parse import urlsplit

import yaml
from pydantic import SecretStr

from roottrail_app.config.connector_settings import SECRETS_ROOT, ConnectorsSettings
from roottrail_connectors.elasticsearch import (
    DEFAULT_MESSAGE_FIELDS,
    SearchConnector,
    SearchFlavour,
)
from roottrail_connectors.git import DEFAULT_ALLOWED_PROTOCOLS, GitConnection, GitConnector
from roottrail_connectors.kubernetes import KubernetesConnection, KubernetesConnector
from roottrail_connectors.prometheus import PrometheusConnector
from roottrail_connectors.spi import ConnectionRef, Connector
from roottrail_safety.budget import BudgetLedger
from roottrail_safety.policy import (
    ELASTICSEARCH_RULES,
    PROMETHEUS_RULES,
    GitArgvGuard,
    HttpRule,
    KubernetesCallGuard,
    ReadOnlyGuard,
    ReadOnlyTransport,
)

Decorator = Callable[[Connector], Connector]


class ConnectorWiringError(Exception):
    """A configured connection cannot be built (unknown type, missing credentials, ...)."""


@dataclass(frozen=True, slots=True)
class SecretFiles:
    """The mounted Secret of one connection; values are read on demand and never logged."""

    directory: Path

    def get(self, key: str) -> SecretStr | None:
        if "/" in key or "\\" in key or key.startswith("."):
            msg = f"invalid secret key {key!r}"
            raise ConnectorWiringError(msg)
        path = self.directory / key
        if not path.is_file():
            return None
        return SecretStr(path.read_text(encoding="utf-8").strip())

    def require(self, key: str) -> SecretStr:
        value = self.get(key)
        if value is None or not value.get_secret_value():
            msg = f"secret {key!r} of connection {self.directory.name!r} is missing"
            raise ConnectorWiringError(msg)
        return value

    def __repr__(self) -> str:
        return f"SecretFiles({self.directory.name!r})"


@dataclass(frozen=True, slots=True)
class ConnectionDefinition:
    """What an implementation factory receives for one connection."""

    ref: ConnectionRef
    options: Mapping[str, str]
    secrets: SecretFiles

    def option(self, name: str) -> str | None:
        """An option by its kebab-case name (snake_case accepted); blank counts as unset."""
        value = self.options.get(name, self.options.get(name.replace("-", "_")))
        return value.strip() if value is not None and value.strip() else None

    def require_option(self, name: str) -> str:
        value = self.option(name)
        if value is None:
            msg = f"connection {self.ref.name!r}: option {name!r} is required"
            raise ConnectorWiringError(msg)
        return value


ImplementationFactory = Callable[[ConnectionDefinition], Connector]


@dataclass(frozen=True, slots=True)
class RunBinding:
    """What the per-run policy decorator is bound to: the service and the run's budget."""

    service_id: uuid.UUID
    ledger: BudgetLedger


PolicyDecorator = Callable[[Connector, RunBinding], Connector]


@dataclass(frozen=True, slots=True)
class SafetyDecorators:
    """The three safety decorators (built from `roottrail_safety`)."""

    policy: PolicyDecorator
    """`PolicyEnforcingConnector` (per run): scope, read-only, budget and kill-switch checks."""
    tracing: Decorator
    """`TracingConnector`: `TOOL_CALL`/`TOOL_RESULT` steps and `EXTERNAL_CALL` audit events."""
    redacting: Decorator
    """`RedactingConnector`: fail-closed redaction of every result."""

    def guard(self, implementation: Connector) -> Connector:
        """Tracing and redaction, shared by every run."""
        return self.tracing(self.redacting(implementation))


class Closeable(Protocol):
    async def aclose(self) -> None: ...


@dataclass(frozen=True, slots=True)
class ConnectorRegistry:
    """Guarded connectors by connection name (`ServiceDataSource.connection_ref`)."""

    _guarded: Mapping[str, Connector]
    _policy: PolicyDecorator
    _refs: Mapping[str, ConnectionRef] = field(default_factory=lambda: dict[str, ConnectionRef]())
    _closeables: Sequence[Closeable] = ()

    def for_run(self, connection_ref: str, binding: RunBinding) -> Connector:
        """The fully decorated connector of `connection_ref` for one run."""
        try:
            guarded = self._guarded[connection_ref]
        except KeyError:
            msg = f"no connection named {connection_ref!r} is configured"
            raise ConnectorWiringError(msg) from None
        return self._policy(guarded, binding)

    def ref(self, connection_ref: str) -> ConnectionRef:
        if connection_ref not in self._refs:
            msg = f"no connection named {connection_ref!r} is configured"
            raise ConnectorWiringError(msg)
        return self._refs[connection_ref]

    def names(self) -> Iterator[str]:
        return iter(sorted(self._guarded))

    def __contains__(self, connection_ref: object) -> bool:
        return connection_ref in self._guarded

    def __len__(self) -> int:
        return len(self._guarded)

    async def aclose(self) -> None:
        """Close the implementations' HTTP sessions (worker shutdown)."""
        for closeable in self._closeables:
            await closeable.aclose()


def build_connector_registry(
    settings: ConnectorsSettings,
    factories: Mapping[str, ImplementationFactory],
    decorators: SafetyDecorators,
    *,
    secrets_root: Path = SECRETS_ROOT,
) -> ConnectorRegistry:
    """Construct every configured connection and wrap it in the safety decorators."""
    guarded: dict[str, Connector] = {}
    refs: dict[str, ConnectionRef] = {}
    closeables: list[Closeable] = []
    for name, connection in sorted(settings.connections.items()):
        factory = factories.get(connection.type)
        if factory is None:
            msg = f"connection {name!r}: no connector implementation for type {connection.type!r}"
            raise ConnectorWiringError(msg)
        ref = ConnectionRef(name=name, connector_type=connection.type)
        definition = ConnectionDefinition(
            ref=ref,
            options=dict(connection.options),
            secrets=SecretFiles(connection.secret_dir or secrets_root / f"connector-{name}"),
        )
        implementation = factory(definition)
        if implementation.type != connection.type:
            msg = (
                f"connection {name!r}: factory built a {implementation.type!r} connector,"
                f" expected {connection.type!r}"
            )
            raise ConnectorWiringError(msg)
        close = getattr(implementation, "aclose", None)
        if callable(close):
            closeables.append(implementation)  # pyright: ignore[reportArgumentType]
        guarded[name] = decorators.guard(implementation)
        refs[name] = ref
    return ConnectorRegistry(guarded, decorators.policy, refs, tuple(closeables))


# --- implementation factories ----------------------------------------------------------------


def _http_headers(definition: ConnectionDefinition, *, api_key: bool = False) -> dict[str, str]:
    """Authorization from the connection's Secret: `api-key`, `token` or `username`/`password`."""
    secrets = definition.secrets
    if api_key and (key := secrets.get("api-key")) is not None and key.get_secret_value():
        return {"Authorization": f"ApiKey {key.get_secret_value()}"}
    token = secrets.get("token")
    if token is not None and token.get_secret_value():
        return {"Authorization": f"Bearer {token.get_secret_value()}"}
    username = secrets.get("username")
    if username is not None and username.get_secret_value():
        password = secrets.require("password").get_secret_value()
        raw = f"{username.get_secret_value()}:{password}".encode()
        return {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii")}
    return {}


def _guarded_transport(
    definition: ConnectionDefinition, base_url: str, rules: Sequence[HttpRule]
) -> ReadOnlyTransport:
    parts = urlsplit(base_url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        msg = f"connection {definition.ref.name!r}: base-url must be an http(s) URL"
        raise ConnectorWiringError(msg)
    guard = ReadOnlyGuard(
        definition.ref.connector_type,
        rules,
        base_path=parts.path,
        allowed_hosts=[parts.hostname],
    )
    return ReadOnlyTransport(guard)


def prometheus_factory(definition: ConnectionDefinition) -> Connector:
    base_url = definition.require_option("base-url")
    return PrometheusConnector(
        base_url=base_url,
        transport=_guarded_transport(definition, base_url, PROMETHEUS_RULES),
        headers=_http_headers(definition),
        link_template=definition.option("link-template"),
        public_url=definition.option("public-url"),
    )


def _search_factory(flavour: SearchFlavour) -> ImplementationFactory:
    def build(definition: ConnectionDefinition) -> Connector:
        base_url = definition.require_option("base-url")
        fields = definition.option("message-fields")
        return SearchConnector(
            flavour=flavour,
            base_url=base_url,
            transport=_guarded_transport(definition, base_url, ELASTICSEARCH_RULES),
            headers=_http_headers(definition, api_key=True),
            timestamp_field=definition.option("timestamp-field") or "@timestamp",
            message_fields=(
                tuple(f.strip() for f in fields.split(",") if f.strip())
                if fields
                else DEFAULT_MESSAGE_FIELDS
            ),
            link_template=definition.option("link-template"),
            public_url=definition.option("public-url"),
        )

    return build


def _flag(value: str | None, *, default: bool) -> bool:
    if value is None:
        return default
    return value.lower() in {"1", "true", "yes", "on"}


_DEV_ONLY_HINT = "is allowed only with ROOTTRAIL_PROFILE local or test"
_PRODUCTION_GIT_PROTOCOLS = frozenset({"https", "ssh"})


def _yaml_mappings(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    return [
        cast("dict[str, object]", i) for i in cast("list[object]", value) if isinstance(i, dict)
    ]


def check_kubeconfig(definition: ConnectionDefinition, path: Path, *, dev_profile: bool) -> None:
    """Refuse a kubeconfig that runs a credential plugin or skips TLS verification (non-dev)."""
    name = definition.ref.name
    try:
        raw: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        msg = f"connection {name!r}: the kubeconfig file cannot be read as YAML"
        raise ConnectorWiringError(msg) from None
    if not isinstance(raw, dict):
        msg = f"connection {name!r}: the kubeconfig file is not a kubeconfig mapping"
        raise ConnectorWiringError(msg)
    if dev_profile:
        return
    config = cast("dict[str, object]", raw)
    for entry in _yaml_mappings(config.get("users")):
        user = entry.get("user")
        if isinstance(user, dict) and (
            {"exec", "auth-provider"} & cast("dict[str, object]", user).keys()
        ):
            msg = (
                f"connection {name!r}: kubeconfig user {str(entry.get('name'))[:64]!r} uses an"
                f" exec/auth-provider credential plugin, which {_DEV_ONLY_HINT}; use a"
                " ServiceAccount token (in-cluster or server + token)"
            )
            raise ConnectorWiringError(msg)
    for entry in _yaml_mappings(config.get("clusters")):
        cluster = entry.get("cluster")
        if isinstance(cluster, dict) and cast("dict[str, object]", cluster).get(
            "insecure-skip-tls-verify"
        ):
            msg = f"connection {name!r}: kubeconfig insecure-skip-tls-verify {_DEV_ONLY_HINT}"
            raise ConnectorWiringError(msg)


def kubernetes_factory(definition: ConnectionDefinition, *, dev_profile: bool = False) -> Connector:
    """`dev_profile`: accept the local/test-only settings (kubeconfig plugins, no TLS check)."""
    kubeconfig = definition.option("kubeconfig")
    server = definition.option("server")
    ca_file = definition.option("ca-file")
    verify_tls = _flag(definition.option("verify-tls"), default=True)
    if not verify_tls and not dev_profile:
        msg = f"connection {definition.ref.name!r}: verify-tls false {_DEV_ONLY_HINT}"
        raise ConnectorWiringError(msg)
    if kubeconfig:
        check_kubeconfig(definition, Path(kubeconfig), dev_profile=dev_profile)
    connection = KubernetesConnection(
        ref=definition.ref,
        cluster=definition.require_option("cluster"),
        in_cluster=_flag(definition.option("in-cluster"), default=False),
        kubeconfig=Path(kubeconfig) if kubeconfig else None,
        context=definition.option("context"),
        server=server,
        token=definition.secrets.require("token") if server else None,
        ca_file=Path(ca_file) if ca_file else None,
        verify_tls=verify_tls,
        web_url=definition.option("web-url"),
    )
    return KubernetesConnector(connection, KubernetesCallGuard())


def git_mirror_root() -> Path:
    """Default parent of the per-connection bare mirrors (`/tmp` is writable in the pod)."""
    return Path(tempfile.gettempdir()) / "roottrail-git"


def git_factory(definition: ConnectionDefinition, *, dev_profile: bool = False) -> Connector:
    """`dev_profile`: accept `file`, `http` and `git` in `allowed-protocols` (local/test only)."""
    mirror = definition.option("mirror-dir")
    protocols = definition.option("allowed-protocols")
    token = definition.secrets.get("token")
    allowed = (
        tuple(p.strip().lower() for p in protocols.split(",") if p.strip())
        if protocols
        else DEFAULT_ALLOWED_PROTOCOLS
    )
    insecure = sorted(set(allowed) - _PRODUCTION_GIT_PROTOCOLS)
    if insecure and not dev_profile:
        msg = (
            f"connection {definition.ref.name!r}: git protocol(s) {', '.join(insecure)}"
            f" {_DEV_ONLY_HINT} (use https or ssh)"
        )
        raise ConnectorWiringError(msg)
    connection = GitConnection(
        ref=definition.ref,
        remote_url=definition.require_option("remote-url"),
        mirror_dir=Path(mirror) if mirror else git_mirror_root() / definition.ref.name,
        repo=definition.option("repo"),
        allowed_protocols=allowed,
        commit_link_template=definition.option("commit-link-template"),
        web_url=definition.option("web-url"),
        http_token=token if token is not None and token.get_secret_value() else None,
        ssh_command=definition.option("ssh-command"),
    )
    return GitConnector(connection, GitArgvGuard())


def default_factories(
    *, dev_profile: bool = False, allow_file_git: bool = False
) -> dict[str, ImplementationFactory]:
    """The production implementation factory of every connector type.

    `dev_profile` (`ROOTTRAIL_PROFILE` local/test) accepts the development-only connection
    settings; `allow_file_git` is its older name and has the same effect.
    """
    dev = dev_profile or allow_file_git

    def git(definition: ConnectionDefinition) -> Connector:
        return git_factory(definition, dev_profile=dev)

    def kubernetes(definition: ConnectionDefinition) -> Connector:
        return kubernetes_factory(definition, dev_profile=dev)

    return {
        "prometheus": prometheus_factory,
        "elasticsearch": _search_factory(SearchFlavour.ELASTICSEARCH),
        "opensearch": _search_factory(SearchFlavour.OPENSEARCH),
        "kubernetes": kubernetes,
        "git": git,
    }
