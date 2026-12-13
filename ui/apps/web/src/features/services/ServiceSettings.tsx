// Service settings (T152, T152a; FR-022, FR-034, FR-040, FR-041, FR-044): posting mode, channels,
// budgets, hourly cap and owning groups of one service, and the shadow-to-assist gate. Every role
// that sees the service reads them; OPERATOR edits. The API decides what an OPERATOR may change
// (owners: the channels only, and only to owner-allowed channel ids; budgets, hourly cap, owning
// groups, routing and data sources: the platform-operator group, decided 2026-12-12) and the UI
// shows its 403/412/422 answers. SHADOW → ASSIST needs a reason and is refused (409, with the gate
// figures) unless the gate is met or a waiver is active; ASSIST → SHADOW is always possible.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { getRouteApi } from "@tanstack/react-router";
import { useId, useState } from "react";
import type { SubmitEvent } from "react";

import { ApiError } from "../../lib/api";
import { canChange, useCurrentUser } from "../../lib/useCurrentUser";
import { AssistGateWaiverPanel } from "./AssistGateWaiverPanel";
import {
  MIN_REASON_LENGTH,
  ServiceApiError,
  assistGateQueryKey,
  changePostingMode,
  errorMessage,
  fetchAssistGate,
  fetchService,
  formatShare,
  serviceQueryKey,
  updateService,
} from "./api";
import type { AssistGateStatus, PostingMode, Service } from "./api";

const route = getRouteApi("/services/$key");

export function ServiceSettingsPage() {
  const { key } = route.useParams();
  return <ServiceSettings key={key} serviceKey={key} />;
}

/** Retry only network failures; API answers (404, 500, ...) are shown at once. */
function retryNetwork(failureCount: number, error: unknown): boolean {
  return !(error instanceof ApiError) && failureCount < 2;
}

export function ServiceSettings({ serviceKey }: { serviceKey: string }) {
  const user = useCurrentUser();
  const editable = canChange(user);
  const service = useQuery({
    queryKey: serviceQueryKey(serviceKey),
    queryFn: () => fetchService(serviceKey),
    retry: retryNetwork,
  });
  const gate = useQuery({
    queryKey: assistGateQueryKey(serviceKey),
    queryFn: () => fetchAssistGate(serviceKey),
    retry: retryNetwork,
  });
  const notVisible = service.error instanceof ApiError && service.error.status === 404;

  return (
    <section aria-labelledby="service-settings-heading">
      <h2 id="service-settings-heading">Service {service.data?.displayName ?? serviceKey}</h2>
      {!editable && <p role="note">Read-only: your role cannot change service settings.</p>}
      {service.isPending ? (
        <p role="status">Loading the service…</p>
      ) : service.isError ? (
        <p role="alert">
          {notVisible
            ? "The service configuration is not visible to you."
            : "The service could not be loaded."}
        </p>
      ) : (
        <>
          <Configuration service={service.data} editable={editable} />
          <PostingModeSection service={service.data} gate={gate.data} editable={editable} />
        </>
      )}
      <GateSection serviceKey={serviceKey} gate={gate} approver={user?.waiverApprover === true} />
    </section>
  );
}

// --- configuration ----------------------------------------------------------------------------

function Configuration({ service, editable }: { service: Service; editable: boolean }) {
  const headingId = useId();
  const budget = service.budget;
  return (
    <section aria-labelledby={headingId}>
      <h3 id={headingId}>Configuration</h3>
      <dl>
        <dt>Posting mode</dt>
        <dd>{service.postingMode}</dd>
        <dt>Shadow channel</dt>
        <dd>{service.shadowChannel}</dd>
        <dt>Incident channel</dt>
        <dd>{service.incidentChannel ?? "—"}</dd>
        <dt>Budget</dt>
        <dd>
          {budget.maxTokens} tokens, {budget.maxToolCalls} tool calls, {budget.wallClockSeconds} s
          wall clock, {budget.maxRounds} rounds
        </dd>
        <dt>Hourly cap</dt>
        <dd>{service.maxInvestigationsPerHour} per hour</dd>
        <dt>Owning groups</dt>
        <dd>{service.owningGroups.length > 0 ? service.owningGroups.join(", ") : "—"}</dd>
      </dl>
      {editable && <ConfigurationForm service={service} />}
    </section>
  );
}

function numberOr(value: string, fallback: number): number {
  if (value.trim() === "") return fallback;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
}

function text(value: number): string {
  return String(value);
}

function ConfigurationForm({ service }: { service: Service }) {
  const queryClient = useQueryClient();
  const ids = {
    shadow: useId(),
    incident: useId(),
    wallClock: useId(),
    tokens: useId(),
    toolCalls: useId(),
    rounds: useId(),
    cap: useId(),
    groups: useId(),
  };
  const [shadowChannel, setShadowChannel] = useState(service.shadowChannel);
  const [incidentChannel, setIncidentChannel] = useState(service.incidentChannel ?? "");
  const [wallClock, setWallClock] = useState(text(service.budget.wallClockSeconds));
  const [maxTokens, setMaxTokens] = useState(text(service.budget.maxTokens));
  const [maxToolCalls, setMaxToolCalls] = useState(text(service.budget.maxToolCalls));
  const [maxRounds, setMaxRounds] = useState(text(service.budget.maxRounds));
  const [cap, setCap] = useState(text(service.maxInvestigationsPerHour));
  const [groups, setGroups] = useState(service.owningGroups.join(", "));

  const save = useMutation({
    mutationFn: () =>
      updateService(service, {
        shadowChannel: shadowChannel.trim(),
        incidentChannel: incidentChannel.trim() === "" ? null : incidentChannel.trim(),
        budget: {
          ...service.budget,
          wallClockSeconds: numberOr(wallClock, service.budget.wallClockSeconds),
          maxTokens: numberOr(maxTokens, service.budget.maxTokens),
          maxToolCalls: numberOr(maxToolCalls, service.budget.maxToolCalls),
          maxRounds: numberOr(maxRounds, service.budget.maxRounds),
        },
        maxInvestigationsPerHour: numberOr(cap, service.maxInvestigationsPerHour),
        owningGroups: groups
          .split(",")
          .map((group) => group.trim())
          .filter((group) => group !== ""),
      }),
    onSuccess: (saved) => {
      queryClient.setQueryData(serviceQueryKey(service.key), saved);
    },
  });

  function submit(event: SubmitEvent<HTMLFormElement>) {
    event.preventDefault();
    save.mutate();
  }

  const field = (
    id: string,
    label: string,
    value: string,
    set: (value: string) => void,
    type: "text" | "number" = "text",
  ) => (
    <div>
      <label htmlFor={id}>{label}</label>
      <input
        id={id}
        type={type}
        value={value}
        onChange={(event) => {
          save.reset();
          set(event.target.value);
        }}
      />
    </div>
  );

  return (
    <form onSubmit={submit} aria-label="Service configuration">
      <p>
        Owners of this service may change the channels only (and only to ids on the owner-allowed
        list). The budgets, the hourly cap and the owning groups need the platform-operator group.
        The API refuses any other change and stores nothing.
      </p>
      {field(ids.shadow, "Shadow channel", shadowChannel, setShadowChannel)}
      {field(ids.incident, "Incident channel", incidentChannel, setIncidentChannel)}
      {field(ids.wallClock, "Wall clock (seconds)", wallClock, setWallClock, "number")}
      {field(ids.tokens, "Max tokens", maxTokens, setMaxTokens, "number")}
      {field(ids.toolCalls, "Max tool calls", maxToolCalls, setMaxToolCalls, "number")}
      {field(ids.rounds, "Max rounds", maxRounds, setMaxRounds, "number")}
      {field(ids.cap, "Hourly cap", cap, setCap, "number")}
      {field(ids.groups, "Owning groups", groups, setGroups)}
      <button type="submit" disabled={save.isPending}>
        Save
      </button>
      {save.isSuccess && <p role="status">Saved.</p>}
      {save.isError && <p role="alert">{errorMessage(save.error)}</p>}
    </form>
  );
}

// --- posting mode -----------------------------------------------------------------------------

function PostingModeSection({
  service,
  gate,
  editable,
}: {
  service: Service;
  gate: AssistGateStatus | undefined;
  editable: boolean;
}) {
  const headingId = useId();
  return (
    <section aria-labelledby={headingId}>
      <h3 id={headingId}>Posting mode</h3>
      <p>
        Current mode: <strong>{service.postingMode}</strong>.{" "}
        {service.postingMode === "SHADOW"
          ? "RCAs are posted to the private shadow channel only."
          : "RCAs are posted to the incident channel."}
      </p>
      {editable && (
        <PostingModeForm
          key={service.postingMode}
          service={service}
          target={service.postingMode === "ASSIST" ? "SHADOW" : "ASSIST"}
          gate={gate}
        />
      )}
    </section>
  );
}

function gateFigures(gate: AssistGateStatus): string {
  return (
    `Top-1 accuracy ${formatShare(gate.top1Accuracy)} (required ` +
    `${formatShare(gate.requiredTop1Accuracy)}), ${String(gate.gradedCount)} graded (required ` +
    `${String(gate.requiredGraded)}) in the last ${String(gate.lookbackDays)} days.`
  );
}

function assistHint(service: Service, gate: AssistGateStatus | undefined): string[] {
  const hints: string[] = [];
  if (service.incidentChannel === null || service.incidentChannel === undefined) {
    hints.push("The service has no incident channel; set one before switching to ASSIST.");
  }
  if (gate === undefined) {
    hints.push("The assist gate is not known yet; the API checks it when you switch.");
  } else if (gate.met) {
    hints.push("The assist gate is met.");
  } else if (gate.waiverActive === true) {
    hints.push("The assist gate is not met, but an active waiver allows the switch.");
  } else {
    hints.push(
      "The assist gate is not met and no waiver is active; the switch will be refused and the" +
        " refusal audited.",
    );
  }
  return hints;
}

function PostingModeForm({
  service,
  target,
  gate,
}: {
  service: Service;
  target: PostingMode;
  gate: AssistGateStatus | undefined;
}) {
  const queryClient = useQueryClient();
  const reasonId = useId();
  const [reason, setReason] = useState("");
  const change = useMutation({
    mutationFn: () => changePostingMode(service.key, { mode: target, reason: reason.trim() }),
    onSuccess: async (saved) => {
      queryClient.setQueryData(serviceQueryKey(service.key), saved);
      await queryClient.invalidateQueries({ queryKey: assistGateQueryKey(service.key) });
    },
    onError: async () => {
      await queryClient.invalidateQueries({ queryKey: assistGateQueryKey(service.key) });
    },
  });
  const tooShort = reason.trim().length < MIN_REASON_LENGTH;
  const label = `Switch to ${target}`;

  function submit(event: SubmitEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!tooShort) change.mutate();
  }

  return (
    <form onSubmit={submit} aria-label={label}>
      {target === "ASSIST" ? (
        assistHint(service, gate).map((hint) => <p key={hint}>{hint}</p>)
      ) : (
        <p>Switching back to SHADOW is always possible.</p>
      )}
      <label htmlFor={reasonId}>Reason</label>
      <input
        id={reasonId}
        value={reason}
        minLength={MIN_REASON_LENGTH}
        required
        onChange={(event) => {
          setReason(event.target.value);
        }}
      />
      <button type="submit" disabled={tooShort || change.isPending}>
        {label}
      </button>
      {change.isError && <PostingModeError error={change.error} />}
    </form>
  );
}

function PostingModeError({ error }: { error: unknown }) {
  const refusedGate =
    error instanceof ServiceApiError && error.status === 409 ? error.assistGate : undefined;
  return (
    <div role="alert">
      <p>
        {error instanceof ApiError && error.status === 409
          ? (error.problem?.detail ?? "The assist gate is not met; the mode is unchanged.")
          : errorMessage(error)}
      </p>
      {refusedGate !== undefined && <p>{gateFigures(refusedGate)}</p>}
    </div>
  );
}

// --- assist gate ------------------------------------------------------------------------------

function GateSection({
  serviceKey,
  gate,
  approver,
}: {
  serviceKey: string;
  gate: { data: AssistGateStatus | undefined; isPending: boolean; isError: boolean };
  approver: boolean;
}) {
  const headingId = useId();
  return (
    <section aria-labelledby={headingId}>
      <h3 id={headingId}>Assist gate</h3>
      {gate.isPending ? (
        <p role="status">Loading the assist gate…</p>
      ) : gate.isError || gate.data === undefined ? (
        <p role="alert">The assist gate could not be loaded.</p>
      ) : (
        <>
          <dl>
            <dt>Shadow-mode top-1 accuracy</dt>
            <dd>
              {formatShare(gate.data.top1Accuracy)} (required{" "}
              {formatShare(gate.data.requiredTop1Accuracy)})
            </dd>
            <dt>Graded RCAs</dt>
            <dd>
              {gate.data.gradedCount} (required {gate.data.requiredGraded})
            </dd>
            <dt>Look-back</dt>
            <dd>{gate.data.lookbackDays} days</dd>
            <dt>Gate</dt>
            <dd>
              {gate.data.met ? "Met" : "Not met"}
              {gate.data.waiverActive === true ? " (waiver active)" : ""}
            </dd>
          </dl>
          <AssistGateWaiverPanel serviceKey={serviceKey} gate={gate.data} approver={approver} />
        </>
      )}
    </section>
  );
}
