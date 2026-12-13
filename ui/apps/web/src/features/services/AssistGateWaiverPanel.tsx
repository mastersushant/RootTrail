// Assist-gate waiver panel (T152b; FR-045, research R24): the pending or active waiver of a service
// with its approvers, groups, reasons and expiry, next to the live shadow-mode accuracy and graded
// count, which stay visible whatever the waiver says. Approver-group members (`waiverApprover` of
// `GET /api/v1/me`) see the approve form and approve with a reason; the API records the caller's
// own SSO identity and group and refuses everyone else (403). A
// waiver never switches the service: an OPERATOR still switches to ASSIST in ServiceSettings.
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useId, useState } from "react";
import type { SubmitEvent } from "react";

import { formatTime } from "../../lib/useCurrentUser";
import {
  MAX_WAIVER_REASON_LENGTH,
  MIN_REASON_LENGTH,
  approveWaiver,
  assistGateQueryKey,
  daysUntil,
  errorMessage,
  expiresSoon,
  formatShare,
  pendingCancelAt,
  shownWaiver,
} from "./api";
import type { AssistGateStatus, AssistGateWaiver } from "./api";

export interface AssistGateWaiverPanelProps {
  serviceKey: string;
  gate: AssistGateStatus;
  /** `waiverApprover` of `GET /api/v1/me`: only approvers see the approve form. */
  approver: boolean;
  /** Reference time for the expiry warning; the current time by default. */
  now?: Date;
}

export function AssistGateWaiverPanel({
  serviceKey,
  gate,
  approver,
  now,
}: AssistGateWaiverPanelProps) {
  const headingId = useId();
  // The answer to the user's own approval, shown until the parent hands in a newer gate status.
  const [approved, setApproved] = useState<{ base: AssistGateStatus; status: AssistGateStatus }>();
  const current = approved !== undefined && approved.base === gate ? approved.status : gate;
  const waiver = shownWaiver(current);
  const reference = now ?? new Date();
  return (
    <section aria-labelledby={headingId}>
      <h3 id={headingId}>Assist gate waiver</h3>
      <p>
        Live shadow-mode top-1 accuracy: <strong>{formatShare(current.top1Accuracy)}</strong>,{" "}
        <strong>{current.gradedCount} graded</strong> in the last {current.lookbackDays} days.
      </p>
      {waiver === undefined ? (
        <p>No pending or active waiver.</p>
      ) : (
        <WaiverDetails waiver={waiver} now={reference} />
      )}
      {approver && (
        <ApproveForm
          serviceKey={serviceKey}
          waiver={waiver}
          onApproved={(status) => {
            setApproved({ base: gate, status });
          }}
        />
      )}
    </section>
  );
}

function WaiverDetails({ waiver, now }: { waiver: AssistGateWaiver; now: Date }) {
  const active = waiver.status === "ACTIVE";
  const cancelAt = pendingCancelAt(waiver);
  return (
    <div>
      {active ? (
        <p>
          <strong>Active</strong> since {formatTime(waiver.activatedAt)}, expires{" "}
          {formatTime(waiver.expiresAt)}. The switch to ASSIST is allowed while it is active.
        </p>
      ) : (
        <p>
          <strong>Pending approval</strong> since {formatTime(waiver.requestedAt)}. It is cancelled
          at {cancelAt ?? "—"} if the second approver group has not approved by then.
        </p>
      )}
      {active && expiresSoon(waiver, now) && (
        <p role="note" aria-label="Waiver expiry">
          Warning: the waiver expires in {daysUntil(waiver.expiresAt, now)} days, on{" "}
          {formatTime(waiver.expiresAt)}. Unless the gate is met or a renewal is approved, the
          service then switches back to SHADOW.
        </p>
      )}
      <table>
        <caption>Approvals</caption>
        <thead>
          <tr>
            <th scope="col">Approver</th>
            <th scope="col">Group</th>
            <th scope="col">Reason</th>
            <th scope="col">Approved at</th>
          </tr>
        </thead>
        <tbody>
          {(waiver.approvals ?? []).map((approval) => (
            <tr key={`${approval.group ?? ""}:${approval.subject ?? ""}`}>
              <td>{approval.subject ?? "—"}</td>
              <td>{approval.group ?? "—"}</td>
              <td>{approval.reason ?? "—"}</td>
              <td>{formatTime(approval.at)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function ApproveForm({
  serviceKey,
  waiver,
  onApproved,
}: {
  serviceKey: string;
  waiver: AssistGateWaiver | undefined;
  onApproved: (status: AssistGateStatus) => void;
}) {
  const queryClient = useQueryClient();
  const reasonId = useId();
  const [reason, setReason] = useState("");
  const approve = useMutation({
    mutationFn: () => approveWaiver(serviceKey, { reason: reason.trim() }),
    onSuccess: (status) => {
      setReason("");
      onApproved(status);
      queryClient.setQueryData(assistGateQueryKey(serviceKey), status);
    },
  });
  const tooShort = reason.trim().length < MIN_REASON_LENGTH;
  const purpose =
    waiver === undefined
      ? "Your approval starts a waiver; the other approver group must approve it too."
      : waiver.status === "ACTIVE"
        ? "Your approval starts a renewal that replaces the active waiver once both groups approved."
        : "Your approval counts for your own approver group.";

  function submit(event: SubmitEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!tooShort) approve.mutate();
  }

  return (
    <form onSubmit={submit} aria-label="Approve waiver">
      <p>{purpose}</p>
      <label htmlFor={reasonId}>Reason</label>
      <textarea
        id={reasonId}
        value={reason}
        minLength={MIN_REASON_LENGTH}
        maxLength={MAX_WAIVER_REASON_LENGTH}
        required
        onChange={(event) => {
          setReason(event.target.value);
        }}
      />
      <button type="submit" disabled={tooShort || approve.isPending}>
        Approve waiver
      </button>
      {approve.isError && <p role="alert">{errorMessage(approve.error)}</p>}
    </form>
  );
}
