"""`roottrail-worker job onboard --file service.yaml`: onboard or update a service from a file.

Local and test profiles only: the local stack has no SSO, so the API's OPERATOR-only
`POST /api/v1/services` cannot be called there. This job applies the same `ServiceWrite` document
(contracts/openapi.yaml; YAML or JSON) through the same `ServiceCatalogService` and the same
onboarding rules, audited as the system actor (`AuditEvent.actor = "system"`, no role). An existing
service with the key is updated (its current version is the expected version). With any other
profile the job refuses to run; production onboarding goes through the API.
"""

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from roottrail_app.api.services import ServiceWriteBody, build_service_catalog, to_definition
from roottrail_app.config import Settings
from roottrail_app.jobs.base import Job
from roottrail_investigation.catalog import ServiceValidationError
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import SYSTEM_ACTOR

__all__ = ["ONBOARD_JOB", "onboard"]


def _err(message: str) -> None:
    print(f"roottrail-worker job onboard: {message}", file=sys.stderr)  # noqa: T201 - CLI output


def _load(path: Path) -> ServiceWriteBody:
    raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    return ServiceWriteBody.model_validate(raw)


async def onboard(settings: Settings, body: ServiceWriteBody) -> tuple[str, int]:
    """Create or update the service; returns (`created`/`updated`, version)."""
    engine = create_async_engine(settings.db.require_url())
    try:
        redactor = PipelineRedactor(
            HmacPseudonymiser(settings.redaction.load_hmac_key().get_secret_value())
        )
        catalog = build_service_catalog(
            settings, async_sessionmaker(engine, expire_on_commit=False), redactor
        )
        definition = to_definition(body)
        current = await catalog.find(definition.key)
        if current is None:
            # The onboarding job runs with the deployer's authority (Helm/kubectl), i.e. the
            # platform's: it may set routing, data sources and channels (security review H1).
            record = await catalog.create(
                definition, actor=SYSTEM_ACTOR, role=None, platform_operator=True
            )
            return "created", record.version
        record = await catalog.update(
            definition.key,
            definition,
            expected_version=current.version,
            actor=SYSTEM_ACTOR,
            role=None,
            platform_operator=True,
        )
        return "updated", record.version
    finally:
        await engine.dispose()


def _configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--file", required=True, type=Path, help="ServiceWrite document (YAML or JSON)"
    )


def _run(settings: Settings, args: argparse.Namespace) -> int:
    if not settings.profile.allows_dev_overrides:
        _err("only allowed with ROOTTRAIL_PROFILE local or test; onboard through the API")
        return 2
    path: Path = args.file
    try:
        body = _load(path)
    except (OSError, yaml.YAMLError) as exc:
        _err(f"cannot read {path}: {type(exc).__name__}")
        return 2
    except ValidationError as exc:
        _err(f"{path} is not a ServiceWrite document ({exc.error_count()} errors)")
        for error in exc.errors():
            _err(f"  {'.'.join(str(p) for p in error['loc'])}: {error['type']}")
        return 2
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    try:
        outcome, version = asyncio.run(onboard(settings, body), loop_factory=loop_factory)
    except ServiceValidationError as exc:
        _err("the service violates onboarding rules:")
        for problem in exc.problems:
            _err(f"  {problem}")
        return 1
    except ValidationError as exc:
        _err(f"invalid routing matchers ({exc.error_count()} errors)")
        return 1
    print(f"service {body.key} {outcome} (version {version})")  # noqa: T201 - CLI output
    return 0


ONBOARD_JOB = Job(
    name="onboard",
    help="onboard or update a service from a file (local/test profiles only)",
    run=_run,
    configure=_configure,
)
