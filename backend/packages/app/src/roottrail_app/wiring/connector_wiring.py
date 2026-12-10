"""Connector wiring: implementations wrapped in the safety decorators (T052, research R21 rule 3).

Only this module constructs connector implementations. Every implementation is wrapped exactly as

    PolicyEnforcingConnector → TracingConnector → RedactingConnector → implementation

(the caller talks to the policy decorator, which calls tracing, which calls redaction, which calls
the implementation), and only the outermost decorator is handed out: `roottrail_investigation` and
the MCP tool executor see the decorated `Connector`s of the `ConnectorRegistry`, never an
implementation.

Connections come from Helm values (`roottrail.connectors.connections`, named by
`ServiceDataSource.connection_ref`); credentials are read from the connection's mounted Secret
files, never from the database. Implementation factories are registered per connector type
(`prometheus`, `elasticsearch`, `opensearch`, `kubernetes`, `git` arrive with Phase 3).

The registry, the Mattermost client and the model gateway are built only by `roottrail-worker`;
`roottrail-api` builds none of them (plan P15; checked by
tests/architecture/test_api_has_no_outbound_clients.py).
"""

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import SecretStr

from roottrail_app.config.connector_settings import SECRETS_ROOT, ConnectorsSettings
from roottrail_connectors.spi import ConnectionRef, Connector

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


ImplementationFactory = Callable[[ConnectionDefinition], Connector]


@dataclass(frozen=True, slots=True)
class SafetyDecorators:
    """The three safety decorators, each wrapping a `Connector` (built from `roottrail_safety`)."""

    policy: Decorator
    """`PolicyEnforcingConnector`: scope, read-only, budget and kill-switch checks."""
    tracing: Decorator
    """`TracingConnector`: `TOOL_CALL`/`TOOL_RESULT` steps and `EXTERNAL_CALL` audit events."""
    redacting: Decorator
    """`RedactingConnector`: fail-closed redaction of every result."""

    def wrap(self, implementation: Connector) -> Connector:
        return self.policy(self.tracing(self.redacting(implementation)))


@dataclass(frozen=True, slots=True)
class ConnectorRegistry:
    """Decorated connectors by connection name (`ServiceDataSource.connection_ref`)."""

    _connectors: Mapping[str, Connector]
    _refs: Mapping[str, ConnectionRef] = field(default_factory=lambda: dict[str, ConnectionRef]())

    def get(self, connection_ref: str) -> Connector:
        try:
            return self._connectors[connection_ref]
        except KeyError:
            msg = f"no connection named {connection_ref!r} is configured"
            raise ConnectorWiringError(msg) from None

    def ref(self, connection_ref: str) -> ConnectionRef:
        self.get(connection_ref)
        return self._refs[connection_ref]

    def names(self) -> Iterator[str]:
        return iter(sorted(self._connectors))

    def __contains__(self, connection_ref: object) -> bool:
        return connection_ref in self._connectors

    def __len__(self) -> int:
        return len(self._connectors)


def build_connector_registry(
    settings: ConnectorsSettings,
    factories: Mapping[str, ImplementationFactory],
    decorators: SafetyDecorators,
    *,
    secrets_root: Path = SECRETS_ROOT,
) -> ConnectorRegistry:
    """Construct every configured connection and wrap it in the safety decorators."""
    connectors: dict[str, Connector] = {}
    refs: dict[str, ConnectionRef] = {}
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
        connectors[name] = decorators.wrap(implementation)
        refs[name] = ref
    return ConnectorRegistry(connectors, refs)
