"""Git connector (``GIT_RECENT_CHANGES``) over a read-only bare mirror and a strict git CLI wrapper.

``roottrail_app.wiring`` builds ``GitConnector`` with ``roottrail_safety.policy.GitArgvGuard``.
"""

from roottrail_connectors.git.git_cli import (
    DEFAULT_ALLOWED_PROTOCOLS,
    SHELL_METACHARACTERS,
    GitCli,
    GitOutput,
)
from roottrail_connectors.git.git_connector import (
    GIT_RECORD_BYTE_CAP,
    MAX_COMMITS,
    GitConnection,
    GitConnector,
)

__all__ = [
    "DEFAULT_ALLOWED_PROTOCOLS",
    "GIT_RECORD_BYTE_CAP",
    "MAX_COMMITS",
    "SHELL_METACHARACTERS",
    "GitCli",
    "GitConnection",
    "GitConnector",
    "GitOutput",
]
