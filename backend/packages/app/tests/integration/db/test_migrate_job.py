"""T019/T025: the migrate job's Alembic configuration (no Docker needed)."""

import argparse
import ast
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory

from roottrail_app.config import Settings
from roottrail_app.jobs.migrate import (
    MIGRATE_JOB,
    MIGRATOR_URL_ENV,
    alembic_config,
    head_revision,
    migrations_dir,
    migrator_url,
)

ALLOWED_TOP_LEVEL_IMPORTS = {"alembic", "sqlalchemy", "asyncio", "sys", "collections"}


def test_script_location_is_the_packaged_or_source_tree() -> None:
    directory = migrations_dir()
    assert (directory / "env.py").is_file()
    assert (directory / "versions").is_dir()
    assert alembic_config().get_main_option("script_location") == str(directory)


def test_url_percent_signs_survive_config_interpolation() -> None:
    url = "postgresql+psycopg://roottrail_migrator:p%40ss@db:5432/roottrail"
    assert alembic_config(url).get_main_option("sqlalchemy.url") == url


def test_single_linear_head() -> None:
    script = ScriptDirectory.from_config(alembic_config())
    assert script.get_heads() == [head_revision()]
    for revision in script.walk_revisions():
        assert not isinstance(revision.down_revision, tuple | list), "no merge revisions"


def test_revision_ids_match_file_names() -> None:
    for path in sorted((migrations_dir() / "versions").glob("[0-9]*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        ids = [
            node.value.value
            for node in tree.body
            if isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "revision"
            and isinstance(node.value, ast.Constant)
        ]
        assert ids == [path.name.split("_", 1)[0]], path.name


def _imported_roots(path: Path) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            roots.add(node.module.split(".")[0])
    return roots


def test_migrations_import_only_alembic_and_sqlalchemy() -> None:
    # R9: the release gate runs the packaged revisions without importing application code.
    for path in [migrations_dir() / "env.py", *(migrations_dir() / "versions").glob("*.py")]:
        roots = _imported_roots(path)
        assert roots <= ALLOWED_TOP_LEVEL_IMPORTS, (path.name, roots)


def test_migrator_url_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "test")
    monkeypatch.delenv(MIGRATOR_URL_ENV, raising=False)
    assert migrator_url(Settings()) is None  # pyright: ignore[reportCallIssue]
    monkeypatch.setenv(MIGRATOR_URL_ENV, "  ")
    assert migrator_url(Settings()) is None  # pyright: ignore[reportCallIssue]
    monkeypatch.setenv(MIGRATOR_URL_ENV, "postgresql+psycopg://m@db/r")
    assert migrator_url(Settings()) == "postgresql+psycopg://m@db/r"  # pyright: ignore[reportCallIssue]


def test_job_fails_without_url(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(MIGRATOR_URL_ENV, raising=False)
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "test")
    settings = Settings()  # pyright: ignore[reportCallIssue] - fields come from the environment
    assert MIGRATE_JOB.name == "migrate"
    assert MIGRATE_JOB.run(settings, argparse.Namespace()) == 2
    assert MIGRATOR_URL_ENV in capsys.readouterr().err
