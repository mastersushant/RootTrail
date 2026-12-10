# Contract: Agent structured outputs and query intents v1

**Packages**: `roottrail_investigation.pipeline.schemas` (Pydantic models), `roottrail_safety.policy`
(query-intent validation), `roottrail_llm.providers` (Pydantic AI calls) | Research: R1, R2, R5, R19

Every model output is a Pydantic v2 model in `roottrail_investigation.pipeline.schemas`. Its JSON
Schema (`Model.model_json_schema()`) is sent through Pydantic AI (structured output, tool execution
off) to the shared vLLM as guided decoding (OpenAI-compatible `response_format: {type: json_schema}`,
vLLM `guided_json`). The reply is then parsed and validated by the same model
(`model_validate_json`), followed by deterministic checks: citation ids exist in the investigation's
evidence, enum values, numeric bounds and list lengths. Invalid output is retried once with the
validation error appended (counted against budget), then the phase fails soft (e.g. no refinement,
or `INSUFFICIENT_EVIDENCE`). The models are versioned (`$id` below, set via
`model_config = ConfigDict(json_schema_extra={"$id": ...})`); the hash of their generated JSON
Schemas is part of `model_routing_version`, and a test asserts the generated schemas are
semantically identical to the JSON shown here.

Common base:

```python
# roottrail_investigation/pipeline/schemas/base.py
from enum import StrEnum
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from pydantic.alias_generators import to_camel
from pydantic.json_schema import SkipJsonSchema

class SchemaModel(BaseModel):
    # extra="forbid" -> "additionalProperties": false; snake_case attributes, camelCase JSON
    model_config = ConfigDict(extra="forbid", frozen=True,
                              alias_generator=to_camel, populate_by_name=True)

EvidenceLabel = Annotated[str, StringConstraints(pattern=r"^E[0-9]+$")]
```

Schemas are generated with `model_json_schema(by_alias=True)`, so JSON field names are camelCase as
shown in the JSON blocks.

## QueryPlan (roles: planner in PLAN/REFINE, verifier in VERIFY)

```json
{
  "$id": "roottrail/query-plan/v1",
  "type": "object",
  "required": ["done", "intents"],
  "additionalProperties": false,
  "properties": {
    "done": { "type": "boolean" },
    "intents": {
      "type": "array", "maxItems": 8,
      "items": {
        "type": "object",
        "required": ["tool", "args", "reason"],
        "additionalProperties": false,
        "properties": {
          "tool": { "enum": ["metrics.range_query", "metrics.instant_query", "logs.search",
                             "k8s.events", "k8s.workload_state", "k8s.rollout_history",
                             "git.recent_changes"] },
          "args": { "type": "object" },
          "reason": { "type": "string", "maxLength": 300 }
        }
      }
    }
  }
}
```

```python
# roottrail_investigation/pipeline/schemas/query_plan.py
ToolName = Literal["metrics.range_query", "metrics.instant_query", "logs.search",
                   "k8s.events", "k8s.workload_state", "k8s.rollout_history",
                   "git.recent_changes"]

class QueryIntent(SchemaModel):
    tool: ToolName
    args: dict[str, object]                          # validated against the tool's input model after parsing
    reason: Annotated[str, Field(max_length=300)]

class QueryPlan(SchemaModel):
    model_config = ConfigDict(json_schema_extra={"$id": "roottrail/query-plan/v1"})
    done: bool
    intents: Annotated[list[QueryIntent], Field(max_length=8)]
```

`args` must validate against the tool's input model ([mcp-tools.md](./mcp-tools.md)). The policy
sub-package (`roottrail_safety.policy`) then checks: data source belongs to the service; namespace/index/repo/label matchers within
`ServiceDataSource.scope`; time range within the look-back caps; tool-call budget; kill switch.
Each decision is a `POLICY_DECISION` trace step (`allow` / `deny` + rule id).

## HypothesisSet (role: analyst)

```json
{
  "$id": "roottrail/hypothesis-set/v1",
  "type": "object",
  "required": ["hypotheses"],
  "additionalProperties": false,
  "properties": {
    "hypotheses": {
      "type": "array", "maxItems": 5,
      "items": {
        "type": "object",
        "required": ["claim", "mechanism", "category", "citations", "confidence", "nextSteps"],
        "additionalProperties": false,
        "properties": {
          "claim": { "type": "string", "maxLength": 400 },
          "mechanism": { "type": "string", "maxLength": 1200 },
          "category": { "enum": ["DEPLOY","CONFIG","CAPACITY","DEPENDENCY","INFRASTRUCTURE","DATA","CODE","OTHER"] },
          "citations": { "type": "array", "minItems": 1, "items": { "type": "string", "pattern": "^E[0-9]+$" } },
          "fromMemoryEntry": { "type": ["string", "null"] },
          "confidence": { "type": "number", "minimum": 0, "maximum": 1 },
          "nextSteps": { "type": "array", "maxItems": 5, "items": { "type": "string", "maxLength": 300 } }
        }
      }
    },
    "insufficientEvidence": { "type": "boolean" }
  }
}
```

```python
# roottrail_investigation/pipeline/schemas/hypothesis_set.py
class RootCauseCategory(StrEnum):                    # same enum as import rootCauseCategory
    DEPLOY = "DEPLOY"; CONFIG = "CONFIG"; CAPACITY = "CAPACITY"; DEPENDENCY = "DEPENDENCY"
    INFRASTRUCTURE = "INFRASTRUCTURE"; DATA = "DATA"; CODE = "CODE"; OTHER = "OTHER"

class HypothesisOut(SchemaModel):
    claim: Annotated[str, Field(max_length=400)]
    mechanism: Annotated[str, Field(max_length=1200)]
    category: RootCauseCategory
    citations: Annotated[list[EvidenceLabel], Field(min_length=1)]
    from_memory_entry: str | None = None             # optional, nullable
    confidence: Annotated[float, Field(ge=0, le=1)]
    next_steps: Annotated[list[Annotated[str, Field(max_length=300)]], Field(max_length=5)]

class HypothesisSet(SchemaModel):
    model_config = ConfigDict(json_schema_extra={"$id": "roottrail/hypothesis-set/v1"})
    hypotheses: Annotated[list[HypothesisOut], Field(max_length=5)]
    insufficient_evidence: bool | SkipJsonSchema[None] = None   # optional, not nullable in the schema
```

## VerifierFinding (role: verifier)

```json
{
  "$id": "roottrail/verifier-finding/v1",
  "type": "object",
  "required": ["hypothesisRank", "predictions", "verdict", "contradictingEvidence", "notes"],
  "additionalProperties": false,
  "properties": {
    "hypothesisRank": { "type": "integer", "minimum": 1 },
    "predictions": {
      "type": "array", "maxItems": 6,
      "items": { "type": "object", "required": ["prediction", "status", "evidence"],
        "properties": {
          "prediction": { "type": "string" },
          "status": { "enum": ["CONFIRMED", "CONTRADICTED", "UNTESTED"] },
          "evidence": { "type": "array", "items": { "type": "string", "pattern": "^E[0-9]+$" } } } }
    },
    "falsificationQueries": { "$ref": "roottrail/query-plan/v1" },
    "verdict": { "enum": ["SUPPORTED", "WEAKENED", "REFUTED"] },
    "contradictingEvidence": { "type": "array", "items": { "type": "string", "pattern": "^E[0-9]+$" } },
    "notes": { "type": "string", "maxLength": 1200 }
  }
}
```

```python
# roottrail_investigation/pipeline/schemas/verifier_finding.py
class Prediction(BaseModel):                         # no extra="forbid": the schema above does not close it
    model_config = ConfigDict(frozen=True)
    prediction: str
    status: Literal["CONFIRMED", "CONTRADICTED", "UNTESTED"]
    evidence: list[EvidenceLabel]

class VerifierFinding(SchemaModel):
    model_config = ConfigDict(json_schema_extra={"$id": "roottrail/verifier-finding/v1"})
    hypothesis_rank: Annotated[int, Field(ge=1)]
    predictions: Annotated[list[Prediction], Field(max_length=6)]
    falsification_queries: QueryPlan | SkipJsonSchema[None] = None   # optional
    verdict: Literal["SUPPORTED", "WEAKENED", "REFUTED"]
    contradicting_evidence: list[EvidenceLabel]
    notes: Annotated[str, Field(max_length=1200)]
```

The generated schemas differ from the JSON above only in non-semantic ways (`title` and `default`
annotations, `$defs`/`$ref` instead of inline objects, `const`/`enum` spelling of `Literal`s). Where
Pydantic's defaults would change meaning (closed vs open objects, nullable vs optional) the models
above pin the behaviour explicitly.

Deterministic post-processing (RANK phase) is specified in research R1/R19: unknown citation labels
are removed; a hypothesis left with zero citations is dropped (FR-011); verifier verdict adjusts
the score; threshold decides `RCA` vs `INSUFFICIENT_EVIDENCE` (FR-013). If no `VerifierFinding`
exists because VERIFY was skipped (kill switch or hard deadline; the verifier budget is reserved
before GATHER so budget exhaustion alone cannot skip it), RANK sets `verification_status =
UNVERIFIED_*`, caps every score at the configured unverified cap and marks the RCA "UNVERIFIED -
partial", excluded from accuracy KPIs (FR-037, R1, R19).

## Prompt envelope (data channel)

Evidence and other untrusted text reach a model only inside the `user` message, as:

```text
<<<EVIDENCE id="E7" source="logs" status="OK" nonce="{per-investigation nonce}">>>
{redacted, bounded summary}
<<<END {nonce}>>>
```

The system message contains only versioned template text (`prompt_template_id@sha`). Any
occurrence of `<<<` in data is escaped by the redaction pipeline before wrapping (R2).
