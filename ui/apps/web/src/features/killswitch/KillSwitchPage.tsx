// Kill switch screen (T117; FR-017, US7-1). Operators activate or release the global switch and
// per-service switches with a reason; auditors and viewers see the same states read-only. The
// server enforces the rights (global needs the platform-operator group) and audits every change.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useId, useState } from "react";
import type { SubmitEvent } from "react";

import { ApiError } from "../../lib/api";
import { canChange, formatTime, useCurrentUser } from "../../lib/useCurrentUser";
import {
  MIN_REASON_LENGTH,
  changeKillSwitch,
  fetchKillSwitches,
  killSwitchQueryKey,
  killSwitchRows,
  serviceKeyOf,
} from "./api";
import type { KillSwitch } from "./api";

export function KillSwitchPage() {
  const user = useCurrentUser();
  const editable = canChange(user);
  const switches = useQuery({ queryKey: killSwitchQueryKey, queryFn: () => fetchKillSwitches() });

  return (
    <section aria-labelledby="kill-switch-heading">
      <h2 id="kill-switch-heading">Kill switch</h2>
      <p>
        An active switch stops new investigations and halts running ones within seconds. Workers
        that cannot confirm the state behave as if the global switch were active.
      </p>
      {!editable && <p role="note">Read-only: your role cannot change kill switches.</p>}
      {switches.isPending ? (
        <p role="status">Loading kill switches…</p>
      ) : switches.isError ? (
        <p role="alert">Kill switch states could not be loaded.</p>
      ) : (
        <table>
          <thead>
            <tr>
              <th scope="col">Scope</th>
              <th scope="col">State</th>
              <th scope="col">Reason</th>
              <th scope="col">Changed by</th>
              <th scope="col">Changed at</th>
              {editable && <th scope="col">Change</th>}
            </tr>
          </thead>
          <tbody>
            {killSwitchRows(switches.data, user?.services ?? []).map((item) => (
              <KillSwitchRow key={item.scope} item={item} editable={editable} />
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}

function scopeLabel(scope: string | undefined): string {
  const key = serviceKeyOf(scope);
  return key === null ? "Global" : `Service ${key}`;
}

function KillSwitchRow({ item, editable }: { item: KillSwitch; editable: boolean }) {
  const active = item.active === true;
  const label = scopeLabel(item.scope);
  return (
    <tr>
      <th scope="row">{label}</th>
      <td>{active ? "Active" : "Inactive"}</td>
      <td>{item.reason ?? "—"}</td>
      <td>{item.changedBy ?? "—"}</td>
      <td>{formatTime(item.changedAt)}</td>
      {editable && (
        <td>
          <KillSwitchForm item={item} label={label} active={active} />
        </td>
      )}
    </tr>
  );
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 403) return "Not allowed: you lack the rights for this switch.";
    return error.message;
  }
  return "The change failed; try again.";
}

function KillSwitchForm({
  item,
  label,
  active,
}: {
  item: KillSwitch;
  label: string;
  active: boolean;
}) {
  const queryClient = useQueryClient();
  const reasonId = useId();
  const [reason, setReason] = useState("");
  const change = useMutation({
    mutationFn: () => changeKillSwitch(serviceKeyOf(item.scope), { active: !active, reason }),
    onSuccess: async () => {
      setReason("");
      await queryClient.invalidateQueries({ queryKey: killSwitchQueryKey });
    },
  });
  const action = active ? "Release" : "Activate";
  const tooShort = reason.trim().length < MIN_REASON_LENGTH;

  function submit(event: SubmitEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!tooShort) change.mutate();
  }

  return (
    <form onSubmit={submit} aria-label={`${action} ${label}`}>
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
        {action}
      </button>
      {change.isError && <span role="alert">{errorMessage(change.error)}</span>}
    </form>
  );
}
