"""Pinned Testcontainers images (never `latest`).

Images the local stack also runs use exactly the tags of `deploy/local/compose.yaml`; the test
`tests/test_images_match_compose.py` fails when they drift apart. Testcontainers-based tests use
only these constants.
"""

from typing import Final


class TestImages:
    """Image references for Testcontainers."""

    __test__ = False  # not a pytest test class

    # Shared with deploy/local/compose.yaml
    PGVECTOR: Final = "pgvector/pgvector:0.8.0-pg16"
    ELASTICSEARCH: Final = "docker.elastic.co/elasticsearch/elasticsearch:8.17.0"
    MATTERMOST: Final = "mattermost/mattermost-team-edition:10.5.1"

    # Not run by the local stack (Testcontainers only)
    OPENSEARCH: Final = "opensearchproject/opensearch:2.18.0"
    K3S: Final = "rancher/k3s:v1.31.4-k3s1"

    @classmethod
    def all(cls) -> dict[str, str]:
        """All pinned images by constant name."""
        return {
            name: value
            for name, value in vars(cls).items()
            if name.isupper() and isinstance(value, str)
        }
