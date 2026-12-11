"""T052 / plan P15, P18: `roottrail-api` builds no outbound client except the CALLBACK_ONLY
`MattermostCallbackClient`.

The API holds no connector or vLLM credentials and no Mattermost delivery client; `/mcp` tool calls
go to the worker through the worker-call queue. Plan P18: with `roottrail.mattermost` configured,
the API holds exactly one outbound client, `MattermostCallbackClient` behind a `ChatWriteGuard` in
the `CALLBACK_ONLY` profile (the three callback follow-ups), and nothing else. Checks:

- creating the API app without Mattermost settings loads none of the modules that construct
  outbound clients (connector implementations, `roottrail_app.wiring`, `roottrail_llm.gateway` /
  `.providers`, `roottrail_delivery.mattermost`), in a fresh interpreter;
- building the API's resources with Mattermost settings loads only the callback wiring
  (`roottrail_app.wiring.callback_wiring`, `roottrail_delivery.mattermost`) and constructs exactly
  one Mattermost client, a `MattermostCallbackClient` with a `CALLBACK_ONLY` guard, and no
  `MattermostChatDelivery`, in a fresh interpreter;
- starting the API app (its lifespan, against a migrated Postgres) constructs no
  `ConnectorRegistry`, `ModelGateway`, `EmbeddingGateway` or Mattermost client.
"""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any, Final

import pytest
from pydantic import SecretStr

from roottrail_app.api_main import create_app
from roottrail_app.config import Settings
from roottrail_app.config.db_settings import DbSettings
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_app.wiring import connector_wiring
from roottrail_delivery.mattermost import mattermost_chat_delivery, mattermost_client
from roottrail_llm.gateway import embedding_gateway, model_gateway

MATTERMOST_CALLBACK_MODULES: Final = ("roottrail_app.wiring", "roottrail_delivery.mattermost")
"""Allowed only with Mattermost configured (plan P18): the callback wiring and its client."""

FORBIDDEN_PREFIXES: Final = (
    *MATTERMOST_CALLBACK_MODULES,
    "roottrail_llm.gateway",
    "roottrail_llm.providers",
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

CALLBACK_WIRING: Final = frozenset({"roottrail_app.wiring", "roottrail_app.wiring.callback_wiring"})
"""The only `roottrail_app.wiring` modules the API may load (no connector or investigation
wiring)."""


def _offenders(loaded: list[str], forbidden: tuple[str, ...]) -> list[str]:
    return sorted(
        name for name in loaded if any(name == p or name.startswith(p + ".") for p in forbidden)
    )


def _run(script: str, env: dict[str, str] | None = None) -> Any:
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_api_app_imports_no_outbound_client_module() -> None:
    loaded: list[str] = _run(
        """
        import json, sys
        from roottrail_app.api_main import create_app
        create_app()
        print(json.dumps(sorted(sys.modules)))
        """
    )
    assert _offenders(loaded, FORBIDDEN_PREFIXES) == []


def test_api_with_mattermost_holds_only_the_callback_only_client(tmp_path: Path) -> None:
    for name, content in (("token", "bot-token"), ("hmac", "c" * 40), ("redaction", "r" * 40)):
        (tmp_path / name).write_text(content, encoding="utf-8")
    env = {
        **os.environ,
        "ROOTTRAIL_PROFILE": "test",
        # Never connected: building the resources opens no connection.
        "ROOTTRAIL__DB__URL": "postgresql+psycopg://roottrail:unused@127.0.0.1:1/roottrail",
        "ROOTTRAIL__REDACTION__HMAC_KEY_FILE": str(tmp_path / "redaction"),
        "ROOTTRAIL__MATTERMOST__BASE_URL": "https://mattermost.test",
        "ROOTTRAIL__MATTERMOST__BOT_USER_ID": "botuserid00000000000000000",
        "ROOTTRAIL__MATTERMOST__TOKEN_FILE": str(tmp_path / "token"),
        "ROOTTRAIL__MATTERMOST__CALLBACK_HMAC_KEY_FILE": str(tmp_path / "hmac"),
    }
    report: dict[str, Any] = _run(
        """
        import json, sys
        from roottrail_delivery.mattermost import mattermost_chat_delivery, mattermost_client

        built = []
        for cls in (mattermost_client.MattermostClient,
                    mattermost_chat_delivery.MattermostChatDelivery):
            original = cls.__init__
            def spy(self, *args, _orig=original, **kwargs):
                guard = args[2] if len(args) > 2 else kwargs.get("guard")
                profile = getattr(getattr(guard, "profile", None), "value", None)
                built.append([type(self).__name__, profile])
                _orig(self, *args, **kwargs)
            cls.__init__ = spy

        from roottrail_app.api_main import build_resources
        from roottrail_app.config import Settings
        resources = build_resources(Settings())
        assert resources.callbacks is not None
        print(json.dumps({"built": built, "modules": sorted(sys.modules)}))
        """,
        env,
    )
    assert report["built"] == [["MattermostCallbackClient", "CALLBACK_ONLY"]]
    modules: list[str] = report["modules"]
    others = tuple(p for p in FORBIDDEN_PREFIXES if p not in MATTERMOST_CALLBACK_MODULES)
    assert _offenders(modules, others) == []
    wiring = {m for m in modules if m.startswith("roottrail_app.wiring")}
    assert wiring == CALLBACK_WIRING


@pytest.fixture
def constructed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    for owner, name in (
        (connector_wiring, "ConnectorRegistry"),
        (model_gateway, "ModelGateway"),
        (embedding_gateway, "EmbeddingGateway"),
        (mattermost_client, "MattermostClient"),
        (mattermost_chat_delivery, "MattermostChatDelivery"),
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
