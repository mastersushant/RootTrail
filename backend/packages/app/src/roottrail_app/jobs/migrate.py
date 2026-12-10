"""`roottrail-worker job migrate`: apply the Alembic migrations (`upgrade head`) and exit (R9, P4).

Run only by the Helm pre-install/pre-upgrade hook Job `roottrail-migrate` as `roottrail_migrator`
(URL from `ROOTTRAIL__DB__MIGRATOR_URL`). The Alembic `Config` is built in code with the revisions
packaged into the wheel as `roottrail_app/migrations` (hatch `force-include`), so it works in the
non-editable runtime image without the root `pyproject.toml` (whose `[tool.alembic]` is for dev
`uv run alembic` only). In the editable dev install the revisions are read from
`backend/packages/app/migrations`.
"""

import argparse
import sys
from importlib.resources import files
from pathlib import Path
from typing import Final

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from roottrail_app.config import Settings
from roottrail_app.jobs.base import Job

MIGRATOR_URL_ENV: Final = "ROOTTRAIL__DB__MIGRATOR_URL"
"""Environment variable of `Settings.db.migrator_url` (for messages and tests)."""
VERSION_TABLE_SCHEMA: Final = "roottrail"
VERSION_TABLE: Final = "alembic_version"


def migrations_dir() -> Path:
    """The Alembic script directory: packaged in the wheel, or the source tree in dev."""
    packaged = Path(str(files("roottrail_app").joinpath("migrations")))
    if packaged.joinpath("env.py").is_file():
        return packaged
    source_tree = Path(__file__).resolve().parents[3] / "migrations"
    if source_tree.joinpath("env.py").is_file():
        return source_tree
    msg = f"Alembic migrations not found (looked in {packaged} and {source_tree})"
    raise FileNotFoundError(msg)


def alembic_config(url: str | None = None) -> Config:
    """An Alembic `Config` for the RootTrail revisions, optionally bound to a database URL.

    `url` is a SQLAlchemy URL with the psycopg 3 driver, e.g.
    `postgresql+psycopg://roottrail_migrator:...@host:5432/roottrail`.
    """
    config = Config()
    config.set_main_option("script_location", str(migrations_dir()))
    if url is not None:
        # ConfigParser interpolation: a literal % (e.g. URL-encoded passwords) must be doubled.
        config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return config


def head_revision() -> str:
    """The single head revision shipped with this build (the chain is linear)."""
    heads = ScriptDirectory.from_config(alembic_config()).get_heads()
    if len(heads) != 1:
        msg = f"expected exactly one Alembic head, found {sorted(heads)}"
        raise RuntimeError(msg)
    return heads[0]


def upgrade(url: str, revision: str = "head") -> None:
    """Apply the migrations up to `revision` against `url` (as the migrator role)."""
    command.upgrade(alembic_config(url), revision)


def migrator_url(settings: Settings) -> str | None:
    """The migrator URL (`roottrail.db.migrator-url`, env `ROOTTRAIL__DB__MIGRATOR_URL`)."""
    secret = settings.db.migrator_url
    if secret is None:
        return None
    return secret.get_secret_value().strip() or None


def run(settings: Settings, args: argparse.Namespace) -> int:
    """Job entry point: `upgrade head`, then exit 0; exit 2 when the URL is missing."""
    del args
    url = migrator_url(settings)
    if url is None:
        print(  # noqa: T201 - CLI error output
            f"roottrail-worker job migrate: {MIGRATOR_URL_ENV} is not set", file=sys.stderr
        )
        return 2
    upgrade(url)
    print(f"roottrail-worker job migrate: database at revision {head_revision()}")  # noqa: T201
    return 0


MIGRATE_JOB: Final = Job(
    name="migrate",
    help="apply the database migrations (alembic upgrade head) as roottrail_migrator and exit",
    run=run,
)
