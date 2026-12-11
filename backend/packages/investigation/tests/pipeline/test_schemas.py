"""T080: the structured-output models match ``contracts/agent-structured-outputs.md`` and the
committed JSON Schema files (whose hash is part of ``model_routing_version``)."""

import json
import re
from pathlib import Path
from typing import Any

import pytest

from roottrail_investigation.pipeline.schemas import (
    SCHEMA_FILES,
    HypothesisSet,
    QueryPlan,
    VerifierFinding,
    check_hypothesis_set,
    check_verifier_finding,
    committed_schema,
    generated_schema,
)

CONTRACT = next(
    p / "specs/001-investigate-mvp/contracts/agent-structured-outputs.md"
    for p in Path(__file__).resolve().parents
    if (p / "specs").is_dir()
)


def contract_schemas() -> dict[str, dict[str, Any]]:
    text = CONTRACT.read_text(encoding="utf-8")
    blocks = re.findall(r"```json\n(.*?)\n```", text, flags=re.DOTALL)
    out: dict[str, dict[str, Any]] = {}
    for block in blocks:
        schema = json.loads(block)
        if isinstance(schema, dict) and "$id" in schema:
            out[schema["$id"]] = schema
    return out


CONTRACTS = contract_schemas()
MODELS = {
    "roottrail/query-plan/v1": QueryPlan,
    "roottrail/hypothesis-set/v1": HypothesisSet,
    "roottrail/verifier-finding/v1": VerifierFinding,
}


def _resolve(node: dict[str, Any], root: dict[str, Any]) -> dict[str, Any]:
    while True:
        if "$ref" in node and node["$ref"].startswith("#/$defs/"):
            node = root["$defs"][node["$ref"].removeprefix("#/$defs/")]
        elif "anyOf" in node:  # optional field: T | None
            branches = [b for b in node["anyOf"] if b.get("type") != "null"]
            assert len(branches) == 1, node
            node = branches[0]
        else:
            return node


def assert_matches(
    contract: dict[str, Any], generated: dict[str, Any], root: dict[str, Any], path: str
) -> None:
    gen = _resolve(generated, root)
    for key, expected in contract.items():
        where = f"{path}.{key}"
        if key == "$id" and path != "$":
            continue
        if key == "$ref":
            assert gen.get("$id") == expected or json.dumps(gen, sort_keys=True) == json.dumps(
                _resolve(generated_schema(MODELS[expected]), generated_schema(MODELS[expected])),
                sort_keys=True,
            ), where
            continue
        if key == "properties":
            assert set(gen["properties"]) == set(expected), where
            for name, sub in expected.items():
                assert_matches(sub, gen["properties"][name], root, f"{where}.{name}")
        elif key == "items":
            assert_matches(expected, gen["items"], root, where)
        elif key == "enum":
            actual = gen.get("enum", [gen["const"]] if "const" in gen else None)
            assert set(actual or []) == set(expected), where
        elif key == "required":
            assert set(gen.get("required", [])) == set(expected), where
        elif key == "type" and isinstance(expected, list):  # nullable: ["string", "null"]
            branches = generated.get("anyOf", [generated])
            assert {b.get("type") for b in branches} == set(expected), where
        elif key == "type" and expected == "number":
            assert gen.get("type") in ("number", "integer"), where
        else:
            assert gen.get(key) == expected, (where, gen.get(key), expected)


@pytest.mark.parametrize("schema_id", sorted(MODELS))
def test_generated_schema_matches_the_contract(schema_id: str) -> None:
    assert schema_id in CONTRACTS, f"{schema_id} missing from the contract"
    generated = generated_schema(MODELS[schema_id])
    assert_matches(CONTRACTS[schema_id], generated, generated, "$")


@pytest.mark.parametrize("file_name", sorted(SCHEMA_FILES))
def test_committed_schema_files_are_current(file_name: str) -> None:
    # Regenerate with: json.dumps(generated_schema(model), indent=2, sort_keys=True) + "\n"
    assert committed_schema(file_name) == generated_schema(SCHEMA_FILES[file_name])


def test_structured_outputs_are_closed() -> None:
    with pytest.raises(ValueError, match="extra"):
        QueryPlan.model_validate({"done": True, "intents": [], "shell": "rm -rf /"})


def test_semantic_checks_reject_unknown_citations() -> None:
    output = HypothesisSet.model_validate(
        {
            "hypotheses": [
                {
                    "claim": "c",
                    "mechanism": "m",
                    "category": "DEPLOY",
                    "citations": ["E1", "E7"],
                    "confidence": 0.5,
                    "nextSteps": [],
                }
            ]
        }
    )
    assert check_hypothesis_set(output, {"E1"}) != []
    assert check_hypothesis_set(output, {"E1", "E7"}) == []


def test_verifier_finding_checks_rank_and_labels() -> None:
    finding = VerifierFinding.model_validate(
        {
            "hypothesisRank": 2,
            "predictions": [{"prediction": "p", "status": "CONFIRMED", "evidence": ["E9"]}],
            "verdict": "SUPPORTED",
            "contradictingEvidence": [],
            "notes": "",
        }
    )
    problems = check_verifier_finding(finding, {"E1"}, expected_rank=1)
    assert len(problems) == 2
