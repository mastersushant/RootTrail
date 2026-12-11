"""`roottrail-worker job onboard` runs only with the local/test profiles (never in pilot)."""

from pathlib import Path

import pytest

from roottrail_app.worker_main import main


def test_onboard_is_refused_outside_local_and_test(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "pilot")
    service = tmp_path / "service.yaml"
    service.write_text("key: demo\n", encoding="utf-8")

    assert main(["job", "onboard", "--file", str(service)]) == 2
    assert "only allowed with ROOTTRAIL_PROFILE local or test" in capsys.readouterr().err


def test_onboard_rejects_a_malformed_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "local")
    service = tmp_path / "service.yaml"
    service.write_text("key: demo\n", encoding="utf-8")

    assert main(["job", "onboard", "--file", str(service)]) == 2
    assert "is not a ServiceWrite document" in capsys.readouterr().err
