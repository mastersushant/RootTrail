// Grading on the investigation detail page (T146, T146a; US3-1, US3-4, FR-028, FR-030, FR-043):
// verdict, actual root cause (required unless Correct), category, usefulness and an optional
// postmortem link and/or text, plus the grade history, latest first, with attached postmortems.
// A new grade supersedes the previous one; the history is kept. The postmortem link is stored and
// shown, never fetched; the postmortem text is redacted by the API before storage.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useId, useState } from "react";
import type { SubmitEvent } from "react";

import { ApiError } from "../../lib/api";
import { formatTime } from "../../lib/useCurrentUser";
import { retryUnlessClientError } from "../investigations/api";
import {
  CATEGORIES,
  CATEGORY_LABELS,
  CHANNEL_LABELS,
  EMPTY_GRADE_DRAFT,
  MAX_ACTUAL_CAUSE,
  MAX_POSTMORTEM_TEXT,
  USEFULNESS_LABELS,
  USEFULNESS_VALUES,
  VERDICTS,
  VERDICT_LABELS,
  fetchGrades,
  formatCount,
  gradesQueryKey,
  isCategory,
  isUsefulness,
  isVerdict,
  latestFirst,
  recordGrade,
  toGradeRequest,
  validateGrade,
} from "./api";
import type { Grade, GradeDraft } from "./api";

/**
 * `gradable` comes from the investigation detail (the API's answer to "may this caller grade this
 * investigation now", FR-040): only then is the form shown. The history is shown to everyone who
 * may see the investigation, auditors included.
 */
export function GradeForm({
  investigationId,
  gradable,
}: {
  investigationId: string;
  gradable: boolean;
}) {
  return (
    <section aria-labelledby="grade-heading">
      <h3 id="grade-heading">Grade</h3>
      {gradable ? (
        <GradeEditor investigationId={investigationId} />
      ) : (
        <p>
          You cannot grade this investigation: grading needs the Viewer or Operator role in one of
          the service&apos;s owning groups, and the investigation must have ended.
        </p>
      )}
      <GradeHistory investigationId={investigationId} />
    </section>
  );
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 403) {
      return "Not allowed: you are not in one of this service's owning groups.";
    }
    if (error.status === 404) return "Investigation not found.";
    return error.message;
  }
  return "The grade could not be saved.";
}

function GradeEditor({ investigationId }: { investigationId: string }) {
  const queryClient = useQueryClient();
  const ids = {
    verdict: useId(),
    cause: useId(),
    causeHelp: useId(),
    category: useId(),
    usefulness: useId(),
    url: useId(),
    urlHelp: useId(),
    text: useId(),
    textHelp: useId(),
  };
  const [draft, setDraft] = useState<GradeDraft>(EMPTY_GRADE_DRAFT);
  const [saved, setSaved] = useState(false);
  const save = useMutation({
    mutationFn: () => recordGrade(investigationId, toGradeRequest(draft)),
    onSuccess: async () => {
      setDraft(EMPTY_GRADE_DRAFT);
      setSaved(true);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: gradesQueryKey(investigationId) }),
        queryClient.invalidateQueries({ queryKey: ["investigation", investigationId] }),
      ]);
    },
  });
  const errors = validateGrade(draft);
  const valid = Object.keys(errors).length === 0;
  const causeRequired = draft.verdict !== "" && draft.verdict !== "CORRECT";

  function update(change: Partial<GradeDraft>) {
    setSaved(false);
    save.reset();
    setDraft((current) => ({ ...current, ...change }));
  }

  function submit(event: SubmitEvent<HTMLFormElement>) {
    event.preventDefault();
    if (valid) save.mutate();
  }

  return (
    <form onSubmit={submit} aria-label="Grade this investigation" noValidate>
      <p>
        <label htmlFor={ids.verdict}>Verdict</label>{" "}
        <select
          id={ids.verdict}
          value={draft.verdict}
          required
          onChange={(event) => {
            const value = event.target.value;
            update({ verdict: isVerdict(value) ? value : "" });
          }}
        >
          <option value="">Choose…</option>
          {VERDICTS.map((value) => (
            <option key={value} value={value}>
              {VERDICT_LABELS[value]}
            </option>
          ))}
        </select>
      </p>
      <p>
        <label htmlFor={ids.cause}>
          Actual root cause {causeRequired ? "(required)" : "(required unless Correct)"}
        </label>
        <br />
        <textarea
          id={ids.cause}
          value={draft.actualRootCause}
          rows={3}
          required={causeRequired}
          aria-invalid={errors.actualRootCause !== undefined}
          aria-describedby={ids.causeHelp}
          onChange={(event) => {
            update({ actualRootCause: event.target.value });
          }}
        />
        <br />
        <small id={ids.causeHelp}>
          {errors.actualRootCause ??
            `${formatCount(draft.actualRootCause.length)} / ${formatCount(MAX_ACTUAL_CAUSE)} characters`}
        </small>
      </p>
      <p>
        <label htmlFor={ids.category}>Category</label>{" "}
        <select
          id={ids.category}
          value={draft.actualCategory}
          onChange={(event) => {
            const value = event.target.value;
            update({ actualCategory: isCategory(value) ? value : "" });
          }}
        >
          <option value="">Not set</option>
          {CATEGORIES.map((value) => (
            <option key={value} value={value}>
              {CATEGORY_LABELS[value]}
            </option>
          ))}
        </select>{" "}
        <label htmlFor={ids.usefulness}>Usefulness</label>{" "}
        <select
          id={ids.usefulness}
          value={draft.usefulness}
          onChange={(event) => {
            const value = event.target.value;
            update({ usefulness: isUsefulness(value) ? value : "" });
          }}
        >
          <option value="">Not rated</option>
          {USEFULNESS_VALUES.map((value) => (
            <option key={value} value={value}>
              {USEFULNESS_LABELS[value]}
            </option>
          ))}
        </select>
      </p>
      <fieldset>
        <legend>Postmortem (optional)</legend>
        <p>
          <label htmlFor={ids.url}>Postmortem link (optional)</label>
          <br />
          <input
            id={ids.url}
            type="url"
            inputMode="url"
            placeholder="https://"
            value={draft.postmortemUrl}
            aria-invalid={errors.postmortemUrl !== undefined}
            aria-describedby={ids.urlHelp}
            onChange={(event) => {
              update({ postmortemUrl: event.target.value });
            }}
          />
          <br />
          <small id={ids.urlHelp}>
            {errors.postmortemUrl ??
              "http(s) only. The link is stored with the grade and never fetched by RootTrail."}
          </small>
        </p>
        <p>
          <label htmlFor={ids.text}>Postmortem text (optional)</label>
          <br />
          <textarea
            id={ids.text}
            value={draft.postmortemText}
            rows={6}
            aria-invalid={errors.postmortemText !== undefined}
            aria-describedby={ids.textHelp}
            onChange={(event) => {
              update({ postmortemText: event.target.value });
            }}
          />
          <br />
          <small id={ids.textHelp}>
            <span aria-live="polite">
              {formatCount(draft.postmortemText.length)} / {formatCount(MAX_POSTMORTEM_TEXT)}{" "}
              characters
            </span>
            {errors.postmortemText ? ` ${errors.postmortemText}` : ""} Secrets and personal data are
            redacted before storage.
          </small>
        </p>
      </fieldset>
      <button type="submit" disabled={!valid || save.isPending}>
        Save grade
      </button>
      {save.isError && <p role="alert">{errorMessage(save.error)}</p>}
      {saved && <p role="status">Grade saved.</p>}
    </form>
  );
}

function GradeHistory({ investigationId }: { investigationId: string }) {
  const grades = useQuery({
    queryKey: gradesQueryKey(investigationId),
    queryFn: () => fetchGrades(investigationId),
    retry: retryUnlessClientError,
  });
  return (
    <section aria-labelledby="grade-history-heading">
      <h4 id="grade-history-heading">Grade history</h4>
      {grades.isPending ? (
        <p>Loading grades…</p>
      ) : grades.isError ? (
        <p role="alert">The grade history could not be loaded.</p>
      ) : grades.data.length === 0 ? (
        <p>Not graded yet.</p>
      ) : (
        <ol aria-label="Grade history">
          {latestFirst(grades.data).map((grade, index) => (
            <GradeRow key={grade.id ?? index} grade={grade} current={index === 0} />
          ))}
        </ol>
      )}
    </section>
  );
}

function isHttpUrl(value: string | null | undefined): value is string {
  return typeof value === "string" && /^https?:\/\//i.test(value);
}

function GradeRow({ grade, current }: { grade: Grade; current: boolean }) {
  const verdict = grade.verdict ? VERDICT_LABELS[grade.verdict] : "Usefulness rating only";
  const channel = grade.channel ? (CHANNEL_LABELS[grade.channel] ?? grade.channel) : undefined;
  return (
    <li>
      <p>
        <strong>{verdict}</strong>
        {current ? " (current)" : ""} by {grade.grader ?? "unknown"}
        {channel ? ` via ${channel}` : ""}, {formatTime(grade.createdAt)}
      </p>
      <dl>
        {grade.actualRootCause && (
          <>
            <dt>Actual root cause</dt>
            <dd>{grade.actualRootCause}</dd>
          </>
        )}
        {grade.actualCategory && (
          <>
            <dt>Category</dt>
            <dd>{CATEGORY_LABELS[grade.actualCategory]}</dd>
          </>
        )}
        {grade.usefulness && (
          <>
            <dt>Usefulness</dt>
            <dd>{USEFULNESS_LABELS[grade.usefulness]}</dd>
          </>
        )}
        {grade.postmortemUrl && (
          <>
            <dt>Postmortem link</dt>
            <dd>
              {isHttpUrl(grade.postmortemUrl) ? (
                <a href={grade.postmortemUrl} target="_blank" rel="noopener noreferrer">
                  {grade.postmortemUrl}
                </a>
              ) : (
                grade.postmortemUrl
              )}
            </dd>
          </>
        )}
        {grade.postmortemText && (
          <>
            <dt>Postmortem text (redacted)</dt>
            <dd>
              <pre>{grade.postmortemText}</pre>
            </dd>
          </>
        )}
      </dl>
    </li>
  );
}
