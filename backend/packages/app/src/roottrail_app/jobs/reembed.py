"""`roottrail-worker job reembed [--release VERSION]`: re-embed incident memory (T173).

Runs after an `embedding_model` change, only for a release whose pilot-suite gate is `PASSED` or
`WAIVED` (T175d; exit code 3 otherwise). The release defaults to `$ROOTTRAIL_RELEASE`. The job
runs in the worker image with the worker's Secrets: the `embedding` role's profile through the
`EmbeddingGateway` (endpoints checked against the allowed CIDRs), the kill switch kept current by
its own listener (fail closed until the first read; a global switch stops the job, exit code 4)
and the redaction key for the re-scan of each signature.
"""

import argparse
import asyncio
import contextlib
import os
import sys
from typing import Final

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from roottrail_app.config import Settings
from roottrail_app.config.model_settings import models_for_profile
from roottrail_app.jobs.base import Job
from roottrail_domain.clock import SystemClock
from roottrail_knowledge.memory.reembed_job import (
    GateNotPassedError,
    ReembedJob,
    ReembedResult,
    ReembedStoppedError,
    SqlReembedStore,
)
from roottrail_safety.killswitch import KillSwitchGuard, KillSwitchListener, KillSwitchState
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

__all__ = ["REEMBED_JOB"]

EXIT_GATE: Final = 3
EXIT_STOPPED: Final = 4
_FIRST_READ_TIMEOUT_S: Final = 30.0


def _libpq_conninfo(sqlalchemy_url: str) -> str:
    """A plain libpq URL for the listener (as `roottrail_app.db.urls`, which `jobs` must not
    import: `db.schema_check` imports `jobs`)."""
    return (
        make_url(sqlalchemy_url).set(drivername="postgresql").render_as_string(hide_password=False)
    )


async def reembed(settings: Settings, release: str) -> ReembedResult:
    # Imported here: registering the job (`jobs/__init__`, which the API loads through
    # `db.schema_check`) must load no model client (plan P15).
    from roottrail_llm.gateway import EmbeddingGateway

    if settings.models is None:
        msg = "roottrail.models is required"
        raise ValueError(msg)
    db_url = settings.db.require_url()
    engine = create_async_engine(db_url)
    clock = SystemClock()
    state = KillSwitchState(clock, settings.kill_switch)
    listener = KillSwitchListener.from_conninfo(
        state,
        _libpq_conninfo(db_url),
        poll_interval_s=settings.kill_switch.poll_interval.total_seconds(),
    )
    task = asyncio.create_task(listener.run(), name="kill-switch-listener")
    try:
        async with asyncio.timeout(_FIRST_READ_TIMEOUT_S):
            while not state.confirmed:  # noqa: ASYNC110 - the state has no event
                await asyncio.sleep(0.2)
        gateway = EmbeddingGateway.from_settings(
            models_for_profile(settings.models, settings.profile)
        )
        redactor = PipelineRedactor(
            HmacPseudonymiser(settings.redaction.load_hmac_key().get_secret_value())
        )
        job = ReembedJob(
            SqlReembedStore(engine),
            gateway,
            clock,
            model_name=gateway.model_name,
            kill_switch=KillSwitchGuard(state),
            scanner=redactor,
        )
        return await job.run(release)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await engine.dispose()


def _configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--release",
        default=os.environ.get("ROOTTRAIL_RELEASE"),
        help="release whose pilot-suite gate must be PASSED or WAIVED (default $ROOTTRAIL_RELEASE)",
    )


def _run(settings: Settings, args: argparse.Namespace) -> int:
    release: str | None = args.release
    if not release:
        print("roottrail-worker job reembed: --release is required")  # noqa: T201 - CLI output
        return 2
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    try:
        result = asyncio.run(reembed(settings, release), loop_factory=loop_factory)
    except GateNotPassedError:
        print(  # noqa: T201 - CLI output
            f"roottrail-worker job reembed: release {release} has no PASSED or WAIVED pilot gate"
        )
        return EXIT_GATE
    except ReembedStoppedError:
        print("roottrail-worker job reembed: stopped by the kill switch")  # noqa: T201
        return EXIT_STOPPED
    print(  # noqa: T201 - CLI output
        f"roottrail-worker job reembed: re-embedded {result.reembedded}, skipped {result.skipped}"
    )
    return 0


REEMBED_JOB = Job(
    name="reembed",
    help="re-embed incident memory after an embedding-model change (gated release) and exit",
    run=_run,
    configure=_configure,
)
