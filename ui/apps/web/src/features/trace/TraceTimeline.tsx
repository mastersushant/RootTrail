// Investigation trace timeline (T128; FR-025, US2): every step in `seq` order (prompts exactly
// as stored, i.e. redacted, plans, policy decisions, tool calls and results, verifier findings,
// injection flags), per-step duration and tokens, totals, and the hash-chain verification state.
import { useInfiniteQuery } from "@tanstack/react-query";
import type { InfiniteData, UseInfiniteQueryResult } from "@tanstack/react-query";

import { ApiError } from "../../lib/api";
import { formatTime } from "../../lib/useCurrentUser";
import {
  STEP_LABELS,
  contentText,
  fetchTracePage,
  formatDuration,
  orderedSteps,
  traceTotals,
} from "./api";
import type { TracePage, TraceStep } from "./api";

/** Purged (410) or unknown / not visible (404): no trace content. */
function isAbsent(error: unknown): error is ApiError {
  return error instanceof ApiError && (error.status === 404 || error.status === 410);
}

export function TraceTimeline({ investigationId }: { investigationId: string }) {
  const trace = useInfiniteQuery({
    queryKey: ["investigation-trace", investigationId],
    queryFn: ({ pageParam }) => fetchTracePage(investigationId, pageParam),
    initialPageParam: undefined as number | undefined,
    getNextPageParam: (last) => last.nextAfterSeq ?? undefined,
    // An answer from the API (404/410/5xx problem) is final; only network failures are retried.
    retry: (failureCount, error) => !(error instanceof ApiError) && failureCount < 2,
  });

  return (
    <section aria-labelledby="trace-heading" data-investigation-id={investigationId}>
      <h3 id="trace-heading">Trace</h3>
      <TraceBody trace={trace} />
    </section>
  );
}

type TraceQuery = UseInfiniteQueryResult<InfiniteData<TracePage>>;

function TraceBody({ trace }: { trace: TraceQuery }) {
  if (trace.isPending) return <p role="status">Loading trace…</p>;
  if (trace.isError) {
    if (isAbsent(trace.error)) {
      return trace.error.status === 410 ? (
        <p>
          This investigation&apos;s trace was purged after the retention period; only the tombstone
          remains.
        </p>
      ) : (
        <p>No trace is available for this investigation.</p>
      );
    }
    return <p role="alert">The trace could not be loaded.</p>;
  }

  const pages = trace.data.pages;
  const steps = orderedSteps(pages);
  const chainVerified = pages.every((page) => page.chainVerified);
  const totals = traceTotals(steps);

  return (
    <>
      {chainVerified ? (
        <p className="badge badge-ok" aria-label="Hash chain status">
          <span aria-hidden="true">✓ </span>Hash chain verified
        </p>
      ) : (
        <div role="alert" className="warning">
          <strong>Warning: the trace hash chain could not be verified.</strong> The steps below may
          have been altered or are incomplete; do not rely on them without checking the audit
          record.
        </div>
      )}
      <section aria-label="Trace totals">
        <dl>
          <dt>Tokens</dt>
          <dd>
            {String(totals.tokensIn)} in / {String(totals.tokensOut)} out
          </dd>
          <dt>Time</dt>
          <dd>{formatDuration(totals.durationMs)}</dd>
          <dt>Tool calls</dt>
          <dd data-testid="total-tool-calls">{String(totals.toolCalls)}</dd>
          <dt>Steps</dt>
          <dd>{String(totals.steps)}</dd>
        </dl>
        {trace.hasNextPage && <p>Totals cover the loaded steps; more steps not loaded yet.</p>}
      </section>
      {steps.length === 0 ? (
        <p>No trace steps recorded.</p>
      ) : (
        <ol aria-label="Trace steps">
          {steps.map((step, index) => (
            <TraceStepItem key={step.seq ?? `unsequenced-${String(index)}`} step={step} />
          ))}
        </ol>
      )}
      {trace.hasNextPage && (
        <button
          type="button"
          disabled={trace.isFetchingNextPage}
          onClick={() => void trace.fetchNextPage()}
        >
          Load more steps
        </button>
      )}
    </>
  );
}

function TraceStepItem({ step }: { step: TraceStep }) {
  const label = step.type === undefined ? "Step" : STEP_LABELS[step.type];
  const flagged = step.type === "INJECTION_FLAG" || step.type === "ERROR";
  const text = contentText(step.content);
  return (
    <li
      data-seq={step.seq === undefined ? undefined : String(step.seq)}
      data-type={step.type}
      className={flagged ? "trace-step trace-step-flagged" : "trace-step"}
    >
      <header>
        <span>#{step.seq === undefined ? "?" : String(step.seq)}</span> <strong>{label}</strong>{" "}
        <span>{step.phase ?? ""}</span> <span>{step.actor ?? ""}</span>{" "}
        <time dateTime={step.at}>{formatTime(step.at)}</time>
      </header>
      <dl>
        {step.model ? (
          <>
            <dt>Model</dt>
            <dd>{step.model}</dd>
          </>
        ) : null}
        {step.promptTemplateId ? (
          <>
            <dt>Template</dt>
            <dd>{step.promptTemplateId}</dd>
          </>
        ) : null}
        {step.evidenceLabel ? (
          <>
            <dt>Evidence</dt>
            <dd>{step.evidenceLabel}</dd>
          </>
        ) : null}
        <dt>Duration</dt>
        <dd>{formatDuration(step.durationMs ?? 0)}</dd>
        <dt>Tokens</dt>
        <dd>
          {String(step.tokensIn ?? 0)} in / {String(step.tokensOut ?? 0)} out
        </dd>
        {step.toolCalls ? (
          <>
            <dt>Tool calls</dt>
            <dd>{String(step.toolCalls)}</dd>
          </>
        ) : null}
      </dl>
      {text !== "" && <pre>{text}</pre>}
    </li>
  );
}
