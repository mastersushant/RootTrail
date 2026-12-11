"""Check and execute the onboarding notebooks in `notebooks/`.

Two checks, both over every `notebooks/*.ipynb` that exists (missing notebooks are fine):

1. Commit-ready: no cell has outputs or an execution count (students and CI run them).
2. Offline notebooks (metadata `roottrail.mode == "offline"`) run top to bottom with nbclient
   in the repository root's environment. Results are never saved back to the file.

Live notebooks (`roottrail.mode == "live"`) need the local stack and are only checked, not run.

    uv sync --group notebooks
    uv run python -m poethepoet notebooks
    uv run python scripts/dev/run_notebooks.py notebooks/01_aiops_fundamentals.ipynb

Exits non-zero when any check fails.
"""

import argparse
import asyncio
import sys
import time
from pathlib import Path

import nbformat
from nbclient import NotebookClient
from nbclient.exceptions import CellExecutionError, CellTimeoutError

REPO_ROOT = Path(__file__).resolve().parents[2]
NOTEBOOKS_DIR = REPO_ROOT / "notebooks"
CELL_TIMEOUT_S = 120


def say(message: str) -> None:
    sys.stdout.write(message + "\n")


def mode_of(notebook: nbformat.NotebookNode) -> str:
    return str(notebook.metadata.get("roottrail", {}).get("mode", "unknown"))


def commit_problems(notebook: nbformat.NotebookNode) -> list[str]:
    """Cells that still carry outputs or an execution count."""
    problems: list[str] = []
    for index, cell in enumerate(notebook.cells):
        if cell.cell_type != "code":
            continue
        if cell.get("outputs"):
            problems.append(f"cell {index} has outputs")
        if cell.get("execution_count") is not None:
            problems.append(f"cell {index} has an execution count")
    return problems


def execute(path: Path, notebook: nbformat.NotebookNode) -> str | None:
    """Run the notebook in memory with `notebooks/` as the working directory; None on success."""
    client = NotebookClient(
        notebook,
        timeout=CELL_TIMEOUT_S,
        kernel_name="python3",
        resources={"metadata": {"path": str(path.parent)}},
    )
    try:
        client.execute()
    except (CellExecutionError, CellTimeoutError) as error:
        return str(error)
    return None


def main(argv: list[str] | None = None) -> int:
    if sys.platform == "win32":
        # pyzmq (the kernel channels) needs a selector event loop; avoids a warning on Windows.
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("notebooks", nargs="*", type=Path, help="default: notebooks/*.ipynb")
    parser.add_argument("--no-execute", action="store_true", help="only run the commit check")
    args = parser.parse_args(argv)

    paths: list[Path] = [p.resolve() for p in args.notebooks] or sorted(
        NOTEBOOKS_DIR.glob("*.ipynb")
    )
    if not paths:
        say(f"no notebooks found in {NOTEBOOKS_DIR}")
        return 0

    failures: list[str] = []
    for path in paths:
        name = (
            path.relative_to(REPO_ROOT).as_posix() if path.is_relative_to(REPO_ROOT) else str(path)
        )
        notebook = nbformat.read(path, as_version=4)
        failures.extend(
            f"{name}: {problem} (clear all outputs before committing)"
            for problem in commit_problems(notebook)
        )

        mode = mode_of(notebook)
        if mode != "offline" or args.no_execute:
            say(f"SKIP  {name} (mode: {mode})")
            continue
        started = time.monotonic()
        error = execute(path, notebook)
        elapsed = time.monotonic() - started
        if error is None:
            say(f"OK    {name} ({len(notebook.cells)} cells, {elapsed:.1f} s)")
        else:
            say(f"FAIL  {name} ({elapsed:.1f} s)\n{error}")
            failures.append(f"{name}: execution failed")

    if failures:
        say("\nFailures:")
        for failure in failures:
            say(f"  - {failure}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
