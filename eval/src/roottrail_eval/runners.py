"""Case runners: how one benchmark case is replayed.

``CaseRunner`` is the seam to the investigation pipeline. ``RecordedOutcomeRunner`` (the CI
default, R17 "recorded model responses") loads the case's recorded evidence into a
``FixtureConnector`` (validating it) and returns the outcome recorded from a pipeline run, so the
scoring, baseline and waiver gate run without a model. A pipeline-backed runner (replaying the
recordings through ``roottrail_investigation`` with a fixed clock and a configured vLLM) plugs in
through the same protocol once the pipeline's entry point exists.
"""

from typing import Protocol

from roottrail_connectors.testing.fixture_connector import FixtureConnector
from roottrail_domain.clock import FixedClock
from roottrail_eval.models import CaseOutcome, LoadedCase, TaskRole

__all__ = ["CaseRunner", "RecordedOutcomeRunner", "RunnerConfig"]


class RunnerConfig:
    """Per-run settings: the model profile per role (model selection, R7)."""

    def __init__(self, profiles: dict[TaskRole, str] | None = None) -> None:
        self.profiles: dict[TaskRole, str] = dict(profiles or {})

    def label(self) -> str | None:
        if not self.profiles:
            return None
        return "+".join(f"{role.value}={name}" for role, name in sorted(self.profiles.items()))


class CaseRunner(Protocol):
    name: str

    async def run(self, case: LoadedCase, config: RunnerConfig) -> CaseOutcome:
        """Replay ``case`` with its recorded evidence and fixed clock; never raises for an
        investigation failure (that is an outcome), only for a broken case."""
        ...


class RecordedOutcomeRunner:
    name = "recorded"

    async def run(self, case: LoadedCase, config: RunnerConfig) -> CaseOutcome:
        clock = FixedClock(case.case.clock)
        # Validates the recorded evidence (ConnectorQuery/ConnectorResult schemas).
        FixtureConnector.from_file(case.recordings_path, clock=clock.now)
        profile = _single_profile(config)
        path = case.recorded_outcome_path(profile)
        return CaseOutcome.model_validate_json(path.read_bytes())


def _single_profile(config: RunnerConfig) -> str | None:
    names = set(config.profiles.values())
    return names.pop() if len(names) == 1 else None
