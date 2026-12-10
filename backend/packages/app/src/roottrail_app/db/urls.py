"""Database URL helpers."""

from sqlalchemy.engine import make_url


def libpq_conninfo(sqlalchemy_url: str) -> str:
    """A plain libpq URL (for psycopg `LISTEN` connections) from a SQLAlchemy URL."""
    return (
        make_url(sqlalchemy_url).set(drivername="postgresql").render_as_string(hide_password=False)
    )
