# ADR-006: Model abstraction with routing by task role

- **Status**: Accepted
- **Date**: 2026-12-09
- **Deciders**: Product owner
- **Covers**: R7; FR-019; constitution Principle I and Engineering Standards (Models)
- **Relations**: Extended by ADR-011; technology part superseded by ADR-022

## Context

The constitution requires self-hosted models reached only through a model abstraction; callers
must not bind to a specific model or serving engine, and model choice is configuration per task.
All inference stays in our environment (FR-019). Concrete models are to be chosen on the replay
benchmark, not in code.

## Decision

- A thin `roottrail_llm` package: `ModelGateway.chat(role, prompt, output_type) -> T` (`T` a
  Pydantic model) and `EmbeddingGateway.embed(...)` in `roottrail_llm.gateway`.
- Roles `planner`, `analyst`, `verifier`, `summarizer`, `embedding` map in configuration
  (`roottrail_llm.profiles`, `roottrail.models.routes`) to named model profiles (for example
  `large-reasoner`, `small-fast`, `embedder`), each with `base-url`, `model`, temperature and token
  limits; optional per-service overrides (for example a verifier on a different model family).
- Chat profiles build Pydantic AI agents on an OpenAI-compatible model with structured output only
  and no tools; embeddings use the `openai` `AsyncOpenAI` client. `pydantic_ai` and `openai` are
  imported only in `roottrail_llm.providers` (import-linter).
- Structured output uses `response_format: json_schema` (vLLM guided decoding) from the Pydantic
  output model; a validation failure is a trace step and a bounded retry.
- The gateway wraps every call with budget, kill-switch check, redaction assertion, trace
  recording and OTel spans. The config validator rejects hosts outside allowed in-cluster/private
  CIDRs; an egress NetworkPolicy blocks the internet.
- Routing config is versioned with the release so benchmark runs pin it. `<open-weight-*>` model
  names stay placeholders until the per-role model-selection evaluation pins them.

## Consequences

### Positive

- Callers name a role, not a model; any OpenAI-compatible self-hosted server (vLLM, TGI, SGLang,
  llama.cpp server) works without code changes.
- Typed, validated outputs without handing control flow to a framework.

### Negative

- Model quality per role is unknown until the foundation-phase benchmark; routing changes go
  through the release gate.

## Alternatives considered

- *LiteLLM proxy in front of vLLM*: rejected for MVP (extra service to run; routing per task is
  still needed in our code). Compatible later because it is OpenAI-compatible.
- *Vendor-specific SDKs or the Ollama client*: rejected; ties to an engine.
- *Raw `openai` client for chat with hand-written validation*: workable, but Pydantic AI already
  gives schema generation, validation and retry on invalid output; kept for embeddings only.

## References

- [research.md R7](../../specs/001-investigate-mvp/research.md#r7-model-abstraction-and-per-task-routing)
- [research.md R17 (model selection on the benchmark)](../../specs/001-investigate-mvp/research.md#r17-replay-benchmark-and-rca-evaluation-harness)
- [spec.md FR-019](../../specs/001-investigate-mvp/spec.md#functional-requirements)
- [Constitution, Principle I](../../.specify/memory/constitution.md#i-our-cloud-our-data)
- ADR-011, ADR-022
