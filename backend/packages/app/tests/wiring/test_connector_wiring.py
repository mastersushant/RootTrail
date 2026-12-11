"""T052: configured connections become decorated connectors (policy, tracing, redaction, impl)."""

import uuid
from pathlib import Path

import pytest
import yaml

from roottrail_app.config.connector_settings import ConnectionSettings, ConnectorsSettings
from roottrail_app.wiring.connector_wiring import (
    ConnectionDefinition,
    ConnectorWiringError,
    ImplementationFactory,
    RunBinding,
    SafetyDecorators,
    SecretFiles,
    build_connector_registry,
    default_factories,
    git_factory,
    kubernetes_factory,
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
from roottrail_domain.clock import SystemClock
from roottrail_domain.model import BudgetLimits
from roottrail_safety.budget import BudgetLedger, BudgetSettings

BINDING = RunBinding(
    service_id=uuid.uuid4(),
    ledger=BudgetLedger(
        BudgetLimits(wall_clock_s=480, max_tokens=60_000, max_tool_calls=20, max_rounds=3),
        BudgetSettings(),
        SystemClock(),
        started_at=SystemClock().now(),
    ),
)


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
    policy=lambda inner, binding: Layer("policy", inner),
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
    outer = registry.for_run("metrics", BINDING)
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
        registry.for_run("nope", BINDING)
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


# --- dev-only connection settings refused outside local/test (L4) --------------------------------


def definition(tmp_path: Path, connector_type: str, **options: str) -> ConnectionDefinition:
    secrets = tmp_path / "secrets"
    secrets.mkdir(exist_ok=True)
    (secrets / "token").write_text("t0k", encoding="utf-8")
    return ConnectionDefinition(
        ref=ConnectionRef(name="conn", connector_type=connector_type),
        options=options,
        secrets=SecretFiles(secrets),
    )


def kubeconfig(tmp_path: Path, user: dict[str, object], **cluster: object) -> str:
    data = {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": [{"name": "c", "cluster": {"server": "https://10.0.0.1:6443", **cluster}}],
        "users": [{"name": "u", "user": user}],
        "contexts": [{"name": "ctx", "context": {"cluster": "c", "user": "u"}}],
        "current-context": "ctx",
    }
    path = tmp_path / "kubeconfig.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return str(path)


EXEC_USER: dict[str, object] = {
    "exec": {"apiVersion": "client.authentication.k8s.io/v1", "command": "aws", "args": ["eks"]}
}
AUTH_PROVIDER_USER: dict[str, object] = {"auth-provider": {"name": "oidc", "config": {}}}


@pytest.mark.parametrize("user", [EXEC_USER, AUTH_PROVIDER_USER])
def test_kubeconfig_credential_plugin_refused_outside_local(
    tmp_path: Path, user: dict[str, object]
) -> None:
    conn = definition(tmp_path, "kubernetes", cluster="c", kubeconfig=kubeconfig(tmp_path, user))
    with pytest.raises(ConnectorWiringError, match="ROOTTRAIL_PROFILE local or test"):
        kubernetes_factory(conn)
    assert kubernetes_factory(conn, dev_profile=True).type == "kubernetes"


def test_kubeconfig_skipping_tls_verification_refused_outside_local(tmp_path: Path) -> None:
    path = kubeconfig(tmp_path, {"token": "x"}, **{"insecure-skip-tls-verify": True})
    conn = definition(tmp_path, "kubernetes", cluster="c", kubeconfig=path)
    with pytest.raises(ConnectorWiringError, match="insecure-skip-tls-verify"):
        kubernetes_factory(conn)


def test_plain_kubeconfig_accepted(tmp_path: Path) -> None:
    path = kubeconfig(tmp_path, {"token": "x"})
    conn = definition(tmp_path, "kubernetes", cluster="c", kubeconfig=path)
    assert kubernetes_factory(conn).type == "kubernetes"


@pytest.mark.parametrize("content", ["key: [unclosed", "[]", ""])
def test_unreadable_kubeconfig_is_a_startup_error(tmp_path: Path, content: str) -> None:
    path = tmp_path / "kubeconfig.yaml"
    path.write_text(content, encoding="utf-8")
    conn = definition(tmp_path, "kubernetes", cluster="c", kubeconfig=str(path))
    with pytest.raises(ConnectorWiringError, match="kubeconfig"):
        kubernetes_factory(conn)
    missing = definition(tmp_path, "kubernetes", cluster="c", kubeconfig=str(tmp_path / "nope"))
    with pytest.raises(ConnectorWiringError, match="kubeconfig"):
        kubernetes_factory(missing)


def test_verify_tls_false_refused_outside_local(tmp_path: Path) -> None:
    conn = definition(
        tmp_path,
        "kubernetes",
        cluster="c",
        server="https://10.0.0.1:6443",
        **{"verify-tls": "false"},
    )
    with pytest.raises(ConnectorWiringError, match="verify-tls"):
        kubernetes_factory(conn)
    assert kubernetes_factory(conn, dev_profile=True).type == "kubernetes"


@pytest.mark.parametrize("protocols", ["https,http", "https,git", "https,ssh,file"])
def test_git_insecure_protocols_refused_outside_local(tmp_path: Path, protocols: str) -> None:
    conn = definition(
        tmp_path,
        "git",
        **{
            "remote-url": "https://git.example/repo.git",
            "allowed-protocols": protocols,
            "mirror-dir": str(tmp_path / "mirror"),
        },
    )
    with pytest.raises(ConnectorWiringError, match="ROOTTRAIL_PROFILE local or test"):
        git_factory(conn)
    assert git_factory(conn, dev_profile=True).type == "git"


def test_git_https_and_ssh_accepted(tmp_path: Path) -> None:
    conn = definition(
        tmp_path,
        "git",
        **{
            "remote-url": "https://git.example/repo.git",
            "allowed-protocols": "https,ssh",
            "mirror-dir": str(tmp_path / "mirror"),
        },
    )
    assert git_factory(conn).type == "git"


def test_default_factories_pass_the_profile(tmp_path: Path) -> None:
    conn = definition(
        tmp_path, "kubernetes", cluster="c", server="https://10.0.0.1:6443", **{"verify-tls": "0"}
    )
    with pytest.raises(ConnectorWiringError):
        default_factories()["kubernetes"](conn)
    assert default_factories(dev_profile=True)["kubernetes"](conn).type == "kubernetes"
    assert default_factories(allow_file_git=True)["kubernetes"](conn).type == "kubernetes"
