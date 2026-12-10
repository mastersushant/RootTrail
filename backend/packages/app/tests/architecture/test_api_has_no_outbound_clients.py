"""T052 / plan P15: `roottrail-api` builds no connector registry, Mattermost client or gateway.

The API holds no connector, Mattermost delivery or vLLM credentials; `/mcp` tool calls go to the
worker through the worker-call queue. Two checks:

- importing and creating the API app loads none of the modules that construct those clients
  (connector implementations, `roottrail_app.wiring`, `roottrail_llm.gateway`/`.providers`,
  `roottrail_delivery.mattermost`), in a fresh interpreter;
- starting the API app (its lifespan, against a migrated Postgres) constructs no
  `ConnectorRegistry`, `ModelGateway`, `EmbeddingGateway` or Mattermost client.
"""

import json
import subprocess
import sys
import textwrap
from typing import Any

import pytest
from pydantic import SecretStr

from roottrail_app.api_main import create_app
from roottrail_app.config import Settings
from roottrail_app.config.db_settings import DbSettings
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_app.wiring import connector_wiring
from roottrail_llm.gateway import embedding_gateway, model_gateway

FORBIDDEN_PREFIXES = (
    "roottrail_app.wiring",
    "roottrail_llm.gateway",
    "roottrail_llm.providers",
    "roottrail_delivery.mattermost",
    "roottrail_connectors.prometheus",
    "roottrail_connectors.elasticsearch",
    "roottrail_connectors.kubernetes",
    "roottrail_connectors.git",
    "roottrail_connectors.alertsource",
    "roottrail_connectors.testing",
    "openai",
    "pydantic_ai",
    "kubernetes",
    "elasticsearch",
    "opensearchpy",
)


def test_api_app_imports_no_outbound_client_module() -> None:
    script = textwrap.dedent(
        """
        import json, sys
        from roottrail_app.api_main import create_app
        create_app()
        print(json.dumps(sorted(sys.modules)))
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True, timeout=120
    )
    loaded: list[str] = json.loads(result.stdout.strip().splitlines()[-1])
    offenders = sorted(
        name
        for name in loaded
        if any(name == p or name.startswith(p + ".") for p in FORBIDDEN_PREFIXES)
    )
    assert offenders == []


@pytest.fixture
def constructed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    for owner, name in (
        (connector_wiring, "ConnectorRegistry"),
        (model_gateway, "ModelGateway"),
        (embedding_gateway, "EmbeddingGateway"),
    ):
        cls: Any = getattr(owner, name)
        original = cls.__init__

        def spy(
            self: object, *args: object, _name: str = name, _orig: Any = original, **kwargs: object
        ) -> None:
            seen.append(_name)
            _orig(self, *args, **kwargs)

        monkeypatch.setattr(cls, "__init__", spy)
    return seen


@pytest.mark.integration
async def test_starting_the_api_constructs_no_outbound_client(
    postgres: RoottrailPostgres, constructed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "test")
    settings = Settings().model_copy(  # pyright: ignore[reportCallIssue]
        update={"db": DbSettings(url=SecretStr(postgres.url(DbRole.APP)))}
    )
    app = create_app(settings=settings)
    async with app.router.lifespan_context(app):
        assert app.state.security is not None
        assert app.state.worker_calls is not None
    assert constructed == []
