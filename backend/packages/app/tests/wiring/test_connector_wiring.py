"""T052: configured connections become decorated connectors (policy, tracing, redaction, impl)."""

from pathlib import Path

import pytest

from roottrail_app.config.connector_settings import ConnectionSettings, ConnectorsSettings
from roottrail_app.wiring.connector_wiring import (
    ConnectionDefinition,
    ConnectorWiringError,
    ImplementationFactory,
    SafetyDecorators,
    SecretFiles,
    build_connector_registry,
)
from roottrail_connectors.spi import (
    Capability,
    ConnectionRef,
    Connector,
    ConnectorQuery,
    ConnectorResult,
    ExecutionContext,
    HealthStatus,
)
from roottrail_connectors.testing.fixture_connector import FixtureConnector


class Layer:
    """A stand-in decorator that records its position in the chain."""

    def __init__(self, name: str, inner: Connector) -> None:
        self.name = name
        self.inner = inner

    @property
    def type(self) -> str:
        return self.inner.type

    @property
    def capabilities(self) -> frozenset[Capability]:
        return self.inner.capabilities

    async def execute(self, query: ConnectorQuery, ctx: ExecutionContext) -> ConnectorResult:
        return await self.inner.execute(query, ctx)

    async def health_check(self, ref: ConnectionRef) -> HealthStatus:
        return await self.inner.health_check(ref)


DECORATORS = SafetyDecorators(
    policy=lambda inner: Layer("policy", inner),
    tracing=lambda inner: Layer("tracing", inner),
    redacting=lambda inner: Layer("redacting", inner),
)


def fixture_factory(seen: list[ConnectionDefinition]) -> ImplementationFactory:
    def build(definition: ConnectionDefinition) -> Connector:
        seen.append(definition)
        return FixtureConnector([], connector_type=definition.ref.connector_type)

    return build


def settings(**connections: ConnectionSettings) -> ConnectorsSettings:
    return ConnectorsSettings(connections=connections)


def test_each_connection_is_wrapped_policy_tracing_redaction_implementation(
    tmp_path: Path,
) -> None:
    seen: list[ConnectionDefinition] = []
    registry = build_connector_registry(
        settings(
            metrics=ConnectionSettings(type="fixture", options={"url": "http://prom:9090"}),
            logs=ConnectionSettings(type="fixture"),
        ),
        {"fixture": fixture_factory(seen)},
        DECORATORS,
        secrets_root=tmp_path,
    )
    assert list(registry.names()) == ["logs", "metrics"]
    outer = registry.get("metrics")
    chain: list[str] = []
    node: object = outer
    while isinstance(node, Layer):
        chain.append(node.name)
        node = node.inner
    assert chain == ["policy", "tracing", "redacting"]
    assert isinstance(node, FixtureConnector)
    assert registry.ref("metrics") == ConnectionRef(name="metrics", connector_type="fixture")
    by_name = {d.ref.name: d for d in seen}
    assert by_name["metrics"].options == {"url": "http://prom:9090"}
    assert by_name["metrics"].secrets.directory == tmp_path / "connector-metrics"


def test_unknown_connection_ref_is_an_error() -> None:
    registry = build_connector_registry(settings(), {}, DECORATORS)
    with pytest.raises(ConnectorWiringError):
        registry.get("nope")
    assert len(registry) == 0


def test_connection_without_implementation_fails_at_start_up() -> None:
    with pytest.raises(ConnectorWiringError, match="no connector implementation"):
        build_connector_registry(
            settings(metrics=ConnectionSettings(type="prometheus")), {}, DECORATORS
        )


def test_factory_must_build_the_configured_type() -> None:
    def wrong(definition: ConnectionDefinition) -> Connector:
        del definition
        return FixtureConnector([], connector_type="fixture")

    with pytest.raises(ConnectorWiringError, match="expected 'prometheus'"):
        build_connector_registry(
            settings(metrics=ConnectionSettings(type="prometheus")),
            {"prometheus": wrong},
            DECORATORS,
        )


def test_secret_files_are_read_from_the_mounted_secret(tmp_path: Path) -> None:
    (tmp_path / "token").write_text("s3cr3t-value\n", encoding="utf-8")
    secrets = SecretFiles(tmp_path)
    assert secrets.require("token").get_secret_value() == "s3cr3t-value"
    assert "s3cr3t" not in repr(secrets)
    assert "s3cr3t" not in str(secrets.require("token"))
    assert secrets.get("missing") is None
    with pytest.raises(ConnectorWiringError):
        secrets.require("missing")
    for bad in ("../etc/passwd", ".hidden", "a\\b"):
        with pytest.raises(ConnectorWiringError):
            secrets.get(bad)
