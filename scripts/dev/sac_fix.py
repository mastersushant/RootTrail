"""Rename SQLAlchemy's compiled extensions so Windows Smart App Control stops blocking imports.

Smart App Control refuses to load the unsigned `*.pyd` files that SQLAlchemy ships in its wheel,
which breaks every import of `sqlalchemy` on such machines. SQLAlchemy falls back to its pure-Python
implementation when the extensions are missing, so this script renames each `*.pyd` under the
active environment's `site-packages/sqlalchemy` to `*.pyd.sac-blocked`. Run it after every
`uv sync` that (re)installs SQLAlchemy:

    uv run python -m poethepoet sac-fix

Idempotent; does nothing on other operating systems or when SQLAlchemy is not installed.
"""

import sys
import sysconfig
from pathlib import Path

SUFFIX = ".sac-blocked"


def sqlalchemy_dir() -> Path:
    return Path(sysconfig.get_paths()["purelib"]) / "sqlalchemy"


def block_extensions(package_dir: Path) -> list[Path]:
    """Rename every `*.pyd` below `package_dir`; returns the new paths."""
    renamed: list[Path] = []
    for extension in sorted(package_dir.rglob("*.pyd")):
        target = extension.with_name(extension.name + SUFFIX)
        extension.replace(target)  # overwrites a stale copy from an earlier run
        renamed.append(target)
    return renamed


def main() -> int:
    if sys.platform != "win32":
        print("sac-fix: not Windows, nothing to do")
        return 0
    package_dir = sqlalchemy_dir()
    if not package_dir.is_dir():
        print(f"sac-fix: {package_dir} not found, nothing to do")
        return 0
    renamed = block_extensions(package_dir)
    for path in renamed:
        print(f"sac-fix: renamed {path.relative_to(package_dir)}")
    print(f"sac-fix: {len(renamed)} compiled extension(s) renamed under {package_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
