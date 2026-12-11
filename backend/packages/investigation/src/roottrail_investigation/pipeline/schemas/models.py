"""The structured-output models, their committed JSON Schemas and the deterministic validator.

Every model output is parsed by Pydantic (the gateway validates the reply against the model) and
then checked here (contracts/agent-structured-outputs.md): citation ids must exist in the
investigation's evidence, and a verifier finding must name the hypothesis it was asked about.
The JSON Schema files next to this module are package data; a test asserts they equal the
schemas the models generate, and their hash is part of ``Investigation.model_routing_version``.
"""

import hashlib
import json
from collections.abc import Collection, Iterable
from importlib.resources import files
from typing import Any, Final

from pydantic import BaseModel

from roottrail_investigation.pipeline.schemas.hypothesis_set import HypothesisSet
from roottrail_investigation.pipeline.schemas.query_plan import QueryPlan
from roottrail_investigation.pipeline.schemas.report_summary import ReportSummary
from roottrail_investigation.pipeline.schemas.verifier_finding import VerifierFinding

__all__ = [
    "SCHEMA_FILES",
    "check_hypothesis_set",
    "check_verifier_finding",
    "committed_schema",
    "generated_schema",
    "schemas_fingerprint",
    "unknown_labels",
]

SCHEMA_FILES: Final[dict[str, type[BaseModel]]] = {
    "query-plan.v1.json": QueryPlan,
    "hypothesis-set.v1.json": HypothesisSet,
    "verifier-finding.v1.json": VerifierFinding,
    "report-summary.v1.json": ReportSummary,
}


def generated_schema(model: type[BaseModel]) -> dict[str, Any]:
    """The JSON Schema sent as guided decoding (camelCase field names)."""
    return model.model_json_schema(by_alias=True)


def committed_schema(file_name: str) -> dict[str, Any]:
    """The committed schema file (package data)."""
    text = files(__package__ or __name__).joinpath(file_name).read_text(encoding="utf-8")
    loaded: dict[str, Any] = json.loads(text)
    return loaded


def schemas_fingerprint() -> str:
    """sha256 over the generated schemas (part of ``model_routing_version``)."""
    canonical = json.dumps(
        {name: generated_schema(model) for name, model in sorted(SCHEMA_FILES.items())},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def unknown_labels(labels: Iterable[str], known: Collection[str]) -> list[str]:
    """Labels not among ``known``, in first-seen order, without duplicates."""
    seen: list[str] = []
    for label in labels:
        if label not in known and label not in seen:
            seen.append(label)
    return seen


def check_hypothesis_set(output: HypothesisSet, known: Collection[str]) -> list[str]:
    """Deterministic checks of an analyst reply; an empty list means valid."""
    problems: list[str] = []
    for number, hypothesis in enumerate(output.hypotheses, start=1):
        missing = unknown_labels(hypothesis.citations, known)
        if missing:
            problems.append(
                f"hypothesis {number}: citations {', '.join(missing)} are not evidence labels"
                " of this investigation"
            )
    return problems


def check_verifier_finding(
    finding: VerifierFinding, known: Collection[str], expected_rank: int
) -> list[str]:
    """Deterministic checks of a verifier reply; an empty list means valid."""
    problems: list[str] = []
    if finding.hypothesis_rank != expected_rank:
        problems.append(f"hypothesisRank must be {expected_rank}")
    cited = [label for p in finding.predictions for label in p.evidence]
    cited.extend(finding.contradicting_evidence)
    missing = unknown_labels(cited, known)
    if missing:
        problems.append(f"evidence {', '.join(missing)} are not evidence labels")
    # Falsification queries are validated by the executor's policy step, like any plan.
    return problems
