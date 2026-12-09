# Contract: Agent structured outputs and query intents v1

**Module**: `api/investigation` (schemas, package `pipeline`), `api/safety` (validation, package
`policy`) | Research: R1, R2, R5, R19

Every model role answers with JSON constrained by the schemas below (vLLM guided decoding via
`response_format: {type: json_schema}`), then validated again in Java. Invalid output is retried once
with the validation error appended (counted against budget), then the phase fails soft (e.g. no
refinement, or `INSUFFICIENT_EVIDENCE`). Schemas are versioned files in
`api/investigation/src/main/resources/schemas/` and their hash is part of
`model_routing_version`.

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

`args` must validate against the tool's input schema ([mcp-tools.md](./mcp-tools.md)). The policy
package (`safety`) then checks: data source belongs to the service; namespace/index/repo/label matchers within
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
