// Grading API (US3, FR-028, FR-030, FR-040, FR-043): `GET /api/v1/investigations/{id}/grades`
// (history) and `POST` (record or change a grade, optionally with a postmortem link and/or text).
import type { components } from "@roottrail/api-client";

import { apiFetch, getJson } from "../../lib/api";
import type { FetchLike } from "../../lib/api";
import { investigationPath } from "../investigations/api";

export type Grade = components["schemas"]["Grade"];
export type GradeRequest = components["schemas"]["GradeRequest"];
export type Verdict = GradeRequest["verdict"];
export type Category = NonNullable<GradeRequest["actualCategory"]>;
export type Usefulness = NonNullable<GradeRequest["usefulness"]>;

/** Contract limits (GradeRequest). */
export const MAX_ACTUAL_CAUSE = 4_000;
export const MAX_POSTMORTEM_URL = 2_048;
export const MAX_POSTMORTEM_TEXT = 20_000;

export const VERDICT_LABELS: Readonly<Record<Verdict, string>> = {
  CORRECT: "Correct",
  PARTIALLY_CORRECT: "Partially correct",
  WRONG: "Wrong",
};

export const CATEGORY_LABELS: Readonly<Record<Category, string>> = {
  DEPLOY: "Deploy",
  CONFIG: "Configuration",
  CAPACITY: "Capacity",
  DEPENDENCY: "Dependency",
  INFRASTRUCTURE: "Infrastructure",
  DATA: "Data",
  CODE: "Code",
  OTHER: "Other",
};

export const USEFULNESS_LABELS: Readonly<Record<Usefulness, string>> = {
  USEFUL: "Useful",
  NOT_USEFUL: "Not useful",
};

export const CHANNEL_LABELS: Readonly<Record<string, string>> = {
  WEB: "web UI",
  MATTERMOST: "Mattermost",
};

export const VERDICTS = Object.keys(VERDICT_LABELS) as Verdict[];
export const CATEGORIES = Object.keys(CATEGORY_LABELS) as Category[];
export const USEFULNESS_VALUES = Object.keys(USEFULNESS_LABELS) as Usefulness[];

function isOneOf<T extends string>(values: readonly T[], value: string): value is T {
  return (values as readonly string[]).includes(value);
}

export const isVerdict = (value: string): value is Verdict => isOneOf(VERDICTS, value);
export const isCategory = (value: string): value is Category => isOneOf(CATEGORIES, value);
export const isUsefulness = (value: string): value is Usefulness =>
  isOneOf(USEFULNESS_VALUES, value);

/** The form's state: empty strings stand for "not chosen" / "not given". */
export interface GradeDraft {
  verdict: Verdict | "";
  actualRootCause: string;
  actualCategory: Category | "";
  usefulness: Usefulness | "";
  postmortemUrl: string;
  postmortemText: string;
}

export const EMPTY_GRADE_DRAFT: GradeDraft = {
  verdict: "",
  actualRootCause: "",
  actualCategory: "",
  usefulness: "",
  postmortemUrl: "",
  postmortemText: "",
};

export type GradeErrors = Partial<
  Record<"verdict" | "actualRootCause" | "postmortemUrl" | "postmortemText", string>
>;

const numberFormat = new Intl.NumberFormat("en-US");
export const formatCount = (value: number): string => numberFormat.format(value);

/** Client-side checks mirroring the contract; the API validates again (422). */
export function validateGrade(draft: GradeDraft): GradeErrors {
  const errors: GradeErrors = {};
  if (draft.verdict === "") errors.verdict = "Choose a verdict.";
  const cause = draft.actualRootCause.trim();
  if (draft.verdict !== "" && draft.verdict !== "CORRECT" && cause === "") {
    errors.actualRootCause = "Actual root cause is required unless the verdict is Correct.";
  } else if (cause.length > MAX_ACTUAL_CAUSE) {
    errors.actualRootCause = `Actual root cause must be at most ${formatCount(MAX_ACTUAL_CAUSE)} characters.`;
  }
  const url = draft.postmortemUrl.trim();
  if (url !== "") {
    if (!/^https?:\/\/\S+$/i.test(url)) {
      errors.postmortemUrl = "The postmortem link must start with http:// or https://.";
    } else if (url.length > MAX_POSTMORTEM_URL) {
      errors.postmortemUrl = `The postmortem link must be at most ${formatCount(MAX_POSTMORTEM_URL)} characters.`;
    }
  }
  if (draft.postmortemText.length > MAX_POSTMORTEM_TEXT) {
    errors.postmortemText = `The postmortem text must be at most ${formatCount(MAX_POSTMORTEM_TEXT)} characters.`;
  }
  return errors;
}

/** The request body: trimmed, with empty optional fields left out. Call after `validateGrade`. */
export function toGradeRequest(draft: GradeDraft): GradeRequest {
  if (draft.verdict === "") throw new Error("a grade needs a verdict");
  const request: GradeRequest = { verdict: draft.verdict };
  const cause = draft.actualRootCause.trim();
  if (cause !== "") request.actualRootCause = cause;
  if (draft.actualCategory !== "") request.actualCategory = draft.actualCategory;
  if (draft.usefulness !== "") request.usefulness = draft.usefulness;
  const url = draft.postmortemUrl.trim();
  if (url !== "") request.postmortemUrl = url;
  if (draft.postmortemText.trim() !== "") request.postmortemText = draft.postmortemText;
  return request;
}

/** Latest first (FR-030). The API already answers newest first; this keeps the UI right anyway. */
export function latestFirst(grades: readonly Grade[]): Grade[] {
  const time = (grade: Grade) => {
    const parsed = Date.parse(grade.createdAt ?? "");
    return Number.isNaN(parsed) ? 0 : parsed;
  };
  return [...grades].sort((a, b) => time(b) - time(a));
}

export function gradesPath(investigationId: string): string {
  return `${investigationPath(investigationId)}/grades`;
}

export const gradesQueryKey = (investigationId: string) => ["grades", investigationId] as const;

export async function fetchGrades(
  investigationId: string,
  fetchImpl?: FetchLike,
): Promise<Grade[]> {
  return (await getJson(gradesPath(investigationId), fetchImpl)) as Grade[];
}

export async function recordGrade(
  investigationId: string,
  request: GradeRequest,
  fetchImpl?: FetchLike,
): Promise<Grade> {
  const response = await apiFetch(
    gradesPath(investigationId),
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(request),
    },
    fetchImpl,
  );
  return (await response.json()) as Grade;
}
