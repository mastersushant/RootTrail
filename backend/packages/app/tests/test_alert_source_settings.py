"""T078: `roottrail.alert-sources.<name>` settings and the intake wiring rules (R14a)."""

from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from roottrail_app.api.intake import api_redactor, build_intake_endpoints
from roottrail_app.config import Profile, Settings
from roottrail_app.config.alert_sources import WEBHOOK_TOKENS_DIR, AlertSourceSettings
from roottrail_app.config.redaction_settings import RedactionSettings
from roottrail_domain.model import AlertSourceType
from roottrail_investigation.intake import SourcePolicy
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor


def test_json_form_keeps_the_dashed_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "local")
    monkeypatch.setenv(
        "ROOTTRAIL__ALERT_SOURCES", '{"local-alertmanager": {"type": "alertmanager"}}'
    )
    sources = Settings().alert_sources  # pyright: ignore[reportCallIssue]
    assert list(sources) == ["local-alertmanager"]
    assert sources["local-alertmanager"].type is AlertSourceType.ALERTMANAGER


def test_nested_env_form_names_the_same_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "local")
    monkeypatch.setenv("ROOTTRAIL__ALERT_SOURCES__LOCAL_ALERTMANAGER__TYPE", "ALERTMANAGER")
    sources = Settings().alert_sources  # pyright: ignore[reportCallIssue]
    assert list(sources) == ["local-alertmanager"]


def test_unknown_keys_and_bad_names_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "local")
    monkeypatch.setenv(
        "ROOTTRAIL__ALERT_SOURCES",
        '{"am": {"type": "ALERTMANAGER", "allowed-networks": ["10.0.0.0/8"]}}',
    )
    with pytest.raises(ValidationError):
        Settings()  # pyright: ignore[reportCallIssue]
    monkeypatch.setenv("ROOTTRAIL__ALERT_SOURCES", '{"bad name!": {"type": "GRAFANA"}}')
    with pytest.raises(ValidationError):
        Settings()  # pyright: ignore[reportCallIssue]


def test_token_file_default_and_fail_closed(tmp_path: Path) -> None:
    source = AlertSourceSettings(type=AlertSourceType.GRAFANA)
    assert source.token_path("grafana-main") == WEBHOOK_TOKENS_DIR / "grafana-main"
    assert WEBHOOK_TOKENS_DIR.as_posix() == "/var/run/secrets/roottrail/webhook-tokens"

    token_file = tmp_path / "token"
    from_file = AlertSourceSettings(type=AlertSourceType.GRAFANA, token_file=token_file)
    assert from_file.read_token("g") is None, "missing file: no token, every call is 401"
    token_file.write_text("  \n", encoding="utf-8")
    assert from_file.read_token("g") is None, "empty file: no token"
    token_file.write_text("s3cret\n", encoding="utf-8")
    token = from_file.read_token("g")
    assert token is not None
    assert token.get_secret_value() == "s3cret"


def test_inline_tokens_only_in_local_and_test() -> None:
    inline = {"am": AlertSourceSettings(type=AlertSourceType.ALERTMANAGER, token=SecretStr("t"))}
    redactor = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
    sessions = async_sessionmaker[AsyncSession]()
    pilot = Settings.model_validate({"ROOTTRAIL_PROFILE": "pilot"}).model_copy(
        update={"alert_sources": inline}
    )
    with pytest.raises(ValueError, match="inline token"):
        build_intake_endpoints(pilot, sessions, redactor)
    local = pilot.model_copy(update={"profile": Profile.LOCAL})
    assert build_intake_endpoints(local, sessions, redactor).sources["am"].token is not None


def test_allowed_cidrs_are_required_outside_local_and_test() -> None:
    """FR-041: a pilot source without `allowed-cidrs` refuses to start; local/test accept any."""
    open_source = {"am": AlertSourceSettings(type=AlertSourceType.ALERTMANAGER)}
    redactor = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
    sessions = async_sessionmaker[AsyncSession]()
    pilot = Settings.model_validate({"ROOTTRAIL_PROFILE": "pilot"}).model_copy(
        update={"alert_sources": open_source}
    )
    with pytest.raises(ValueError, match="allowed-cidrs"):
        build_intake_endpoints(pilot, sessions, redactor)
    local = build_intake_endpoints(
        pilot.model_copy(update={"profile": Profile.LOCAL}), sessions, redactor
    )
    assert local.guard is not None
    assert local.rate_limiter is not None


def test_trusted_proxy_hops(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "local")
    assert Settings().intake.trusted_proxy_hops == 1  # pyright: ignore[reportCallIssue]
    monkeypatch.setenv("ROOTTRAIL__INTAKE__TRUSTED_PROXY_HOPS", "0")
    assert Settings().intake.trusted_proxy_hops == 0  # pyright: ignore[reportCallIssue]
    monkeypatch.setenv("ROOTTRAIL__INTAKE__TRUSTED_PROXY_HOPS", "-1")
    with pytest.raises(ValidationError):
        Settings()  # pyright: ignore[reportCallIssue]


def test_redaction_key_is_required_with_alert_sources(tmp_path: Path) -> None:
    missing = RedactionSettings(hmac_key_file=tmp_path / "missing")
    base = Settings.model_validate({"ROOTTRAIL_PROFILE": "test"}).model_copy(
        update={"redaction": missing}
    )
    assert api_redactor(base) is None, "local/test without sources: services and intake off"
    sources = {"am": AlertSourceSettings(type=AlertSourceType.ALERTMANAGER)}
    with pytest.raises(ValueError, match="missing"):
        api_redactor(base.model_copy(update={"alert_sources": sources}))
    with pytest.raises(ValueError, match="missing"):
        api_redactor(base.model_copy(update={"profile": Profile.PILOT}))
    key = tmp_path / "key"
    key.write_bytes(b"k" * 32)
    present = base.model_copy(update={"redaction": RedactionSettings(hmac_key_file=key)})
    assert api_redactor(present) is not None


def test_flood_guard_defaults_and_service_allow_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """Security review M3: new investigations per source per rolling hour, `services` list."""
    plain = AlertSourceSettings.model_validate(
        {"type": "ALERTMANAGER", "allowed_cidrs": ["10.0.0.0/8"]}
    )
    assert plain.services == ()
    redactor = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
    sessions = async_sessionmaker[AsyncSession]()
    pilot = Settings.model_validate({"ROOTTRAIL_PROFILE": "pilot"}).model_copy(
        update={"alert_sources": {"am": plain}}
    )
    assert build_intake_endpoints(pilot, sessions, redactor).policies["am"] == SourcePolicy(30)
    local = pilot.model_copy(update={"profile": Profile.LOCAL})
    assert build_intake_endpoints(local, sessions, redactor).policies["am"] == SourcePolicy(100)

    monkeypatch.setenv("ROOTTRAIL_PROFILE", "local")
    monkeypatch.setenv(
        "ROOTTRAIL__ALERT_SOURCES",
        '{"am": {"type": "ALERTMANAGER", "max_new_investigations_per_hour": 7,'
        ' "services": ["podinfo", "checkout"]}}',
    )
    settings = Settings()  # pyright: ignore[reportCallIssue]
    policy = build_intake_endpoints(settings, sessions, redactor).policies["am"]
    assert policy == SourcePolicy(7, frozenset({"podinfo", "checkout"}))

    for bad in ('"max_new_investigations_per_hour": 0', '"services": ["Not_A_Key"]'):
        monkeypatch.setenv("ROOTTRAIL__ALERT_SOURCES", f'{{"am": {{"type": "GRAFANA", {bad}}}}}')
        with pytest.raises(ValidationError):
            Settings()  # pyright: ignore[reportCallIssue]
