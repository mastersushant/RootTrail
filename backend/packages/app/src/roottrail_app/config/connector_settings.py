"""`roottrail.connectors.*`: the connector connections defined in Helm values (T052).

`ServiceDataSource.connection_ref` names one of these connections; the database never holds
credentials. Each connection's credentials are files of its own Secret, mounted only into
`roottrail-worker` under `/var/run/secrets/roottrail/connector-<name>/<key>` (research R14a).
"""

from pathlib import Path
from typing import Annotated, Final

from pydantic import BaseModel, ConfigDict, Field

SECRETS_ROOT: Final = Path("/var/run/secrets/roottrail")
CONNECTION_NAME_PATTERN: Final = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$"


class ConnectionSettings(BaseModel):
    """One connection: its implementation type and non-secret options (URLs, flavours, ...)."""

    model_config = ConfigDict(frozen=True)

    type: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{1,31}$")]
    options: dict[str, str] = Field(default_factory=lambda: dict[str, str]())
    secret_dir: Path | None = None
    """Defaults to `/var/run/secrets/roottrail/connector-<name>`."""


class ConnectorsSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    connections: dict[
        Annotated[str, Field(pattern=CONNECTION_NAME_PATTERN)], ConnectionSettings
    ] = Field(default_factory=lambda: dict[str, ConnectionSettings]())
