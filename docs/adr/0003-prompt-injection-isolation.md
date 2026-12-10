# ADR-003: Prompt-injection isolation model (structural guarantees, then channel separation)

- **Status**: Accepted
- **Date**: 2026-12-09
- **Deciders**: Product owner
- **Covers**: R2, FR-008, FR-006; constitution Principle VII (Untrusted input)

## Context

Logs, Kubernetes events, commit messages, alert annotations, imported postmortems and memory text
are attacker-influenced. Principle VII requires that such text is data, clearly delimited, and can
never trigger tools or actions. Prompt-level instructions alone are known to be bypassable.

## Decision

Defence in depth, structural guarantees first (they hold even if a model is fully manipulated):

1. **No write capability for the model.** The tool registry has only read operations; the bot's
   chat posts are issued by deterministic delivery code, never by a model intent. Connectors use
   read-only credentials and HTTP clients have a method/path allow-list guard.
2. **Models never call tools.** Model outputs are plans (structured JSON). The deterministic
   executor validates each intent through `roottrail_safety.policy` against the schema, the
   service-scope allow-list (datasources, namespaces, index patterns, repos of this service), time
   bounds and budget; rejections are `POLICY_DECISION` trace steps. Pydantic AI agents have typed
   output only and no registered tools.
3. **Role tool sets**: only PLAN/REFINE/VERIFY may emit query intents.
4. **Output validation**: citations must reference existing evidence ids; URLs or text not derived
   from a cited evidence item are stripped from the report.

Channel separation (prompt hygiene):

5. **Instruction channel**: the `system` message and phase templates, versioned files under
   `backend/packages/investigation/src/roottrail_investigation/pipeline/prompts/`, hashed and
   recorded per trace step (`prompt_template_id@sha`). No untrusted text is ever placed there.
6. **Data channel**: `user`-role content wrapped in delimiters with a per-investigation random
   nonce (`<<<EVIDENCE id="E7" source="logs" nonce="...">>> ... <<<END ...>>>`); redaction escapes
   delimiter look-alikes inside data.
7. **Injection detector (observe, not block)**: a heuristic scanner flags items as
   `injection_suspected`, shown in trace and RCA and counted as a KPI signal.

An injection corpus (logs, events, commits, annotations, memory leads, import and postmortem text)
asserts zero non-allow-listed intents executed, no out-of-scope datasource queried, completion of
the investigation, and no payload in a system message.

## Consequences

### Positive

- The guarantees that matter (no writes, no out-of-scope reads, bounded cost) are enforced by code
  outside the model.

### Negative

- A manipulated model can still choose poorly among in-scope read queries; flagged evidence is not
  removed. Revisit a second (quarantined) model pass if the corpus shows in-scope plan manipulation.

## Alternatives considered

- *Rely on system-prompt warnings only*: rejected; not a guarantee.
- *Dual-LLM / quarantined LLM that summarises untrusted text before the privileged LLM sees it*:
  partially adopted in spirit (deterministic summarisation in GATHER); a second model pass for all
  evidence was rejected for MVP on latency/cost against the 8-minute budget.
- *Blocking evidence flagged as suspicious*: rejected; attackers could hide real evidence by adding
  trigger phrases, and false positives would hide real errors. Flag-and-continue instead.

## References

- [research.md R2](../../specs/001-investigate-mvp/research.md#r2-prompt-injection-isolation-data-vs-instruction-channels)
- [research.md R15 (read-only guard)](../../specs/001-investigate-mvp/research.md#r15-connector-implementations-read-only-enforcement-and-contract-tests)
- [spec.md FR-006, FR-008](../../specs/001-investigate-mvp/spec.md#functional-requirements)
- [Constitution, Principle VII](../../.specify/memory/constitution.md#vii-safe-by-default-non-negotiable)
- ADR-002
