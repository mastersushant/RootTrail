"""T053: the import-linter contracts of research R21 hold (CI also runs `lint-imports`).

Runs import-linter over the `[tool.importlinter]` configuration of the root `pyproject.toml`, so a
boundary break fails `uv run pytest` as well. The report (which contract broke, and the import
chains) is printed and shown by pytest on failure.
"""

from pathlib import Path

from importlinter import configuration
from importlinter.application.use_cases import lint_imports

ROOT_PYPROJECT = Path(__file__).resolve().parents[5] / "pyproject.toml"


def test_root_config_declares_the_contracts() -> None:
    text = ROOT_PYPROJECT.read_text(encoding="utf-8")
    assert "[tool.importlinter]" in text
    assert "[[tool.importlinter.contracts]]" in text


def test_no_import_contract_is_broken() -> None:
    configuration.configure()  # what the `lint-imports` CLI does first
    kept = lint_imports(config_filename=str(ROOT_PYPROJECT), cache_dir=None, no_logo=True)
    assert kept, "import-linter reports broken contracts (see the captured output above)"
