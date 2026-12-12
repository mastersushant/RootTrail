// KPI dashboard (T147; US3-3, FR-031, FR-036, FR-037, FR-041, SC-002/003/008/009/010): per
// service and overall for a chosen period. Single figures are stat tiles (one number and its
// context each); the per-service comparison and first acknowledgement by source are small tables.
// Status words always come as text ("OK" / "Attention"), never colour alone.
import { useQuery } from "@tanstack/react-query";
import { useId, useState } from "react";
import type { ReactNode } from "react";

import { retryUnlessClientError } from "../investigations/api";
import {
  DEFAULT_PERIOD_DAYS,
  FIRST_ACK_LABELS,
  PERIOD_PRESETS,
  fetchKpis,
  firstAckRows,
  formatCost,
  formatCount,
  formatDuration,
  formatRate,
  formatRatio,
  isIsoDate,
  periodRange,
} from "./api";
import type { KpiSet, Period } from "./api";

const ALL = "";
const CUSTOM = "custom";

export function KpiDashboard() {
  const periodId = useId();
  const fromId = useId();
  const toId = useId();
  const serviceId = useId();
  const [preset, setPreset] = useState<string>(String(DEFAULT_PERIOD_DAYS));
  const [custom, setCustom] = useState<Period>(() => periodRange(DEFAULT_PERIOD_DAYS));
  const [service, setService] = useState<string>(ALL);

  const presetDays = PERIOD_PRESETS.find((item) => item.value === preset)?.days;
  const period = presetDays === undefined ? custom : periodRange(presetDays);
  const periodError =
    !isIsoDate(period.from) || !isIsoDate(period.to)
      ? "Choose a start and an end date."
      : period.from > period.to
        ? "The start date must not be after the end date."
        : undefined;

  const kpis = useQuery({
    queryKey: ["kpis", period.from, period.to],
    queryFn: () => fetchKpis(period),
    enabled: periodError === undefined,
    retry: retryUnlessClientError,
  });

  const perService = kpis.data?.perService ?? {};
  const serviceKeys = Object.keys(perService).sort((a, b) => a.localeCompare(b));
  const focused = service !== ALL && service in perService ? service : ALL;
  const shown: KpiSet | undefined = focused === ALL ? kpis.data?.overall : perService[focused];

  return (
    <section aria-labelledby="kpis-heading">
      <h2 id="kpis-heading">KPIs</h2>
      <div role="group" aria-label="Filters">
        <label htmlFor={periodId}>Period</label>{" "}
        <select
          id={periodId}
          value={preset}
          onChange={(event) => {
            setPreset(event.target.value);
          }}
        >
          {PERIOD_PRESETS.map((item) => (
            <option key={item.value} value={item.value}>
              {item.label}
            </option>
          ))}
          <option value={CUSTOM}>Custom range</option>
        </select>{" "}
        {preset === CUSTOM && (
          <>
            <label htmlFor={fromId}>From</label>{" "}
            <input
              id={fromId}
              type="date"
              value={custom.from}
              onChange={(event) => {
                setCustom((current) => ({ ...current, from: event.target.value }));
              }}
            />{" "}
            <label htmlFor={toId}>To</label>{" "}
            <input
              id={toId}
              type="date"
              value={custom.to}
              onChange={(event) => {
                setCustom((current) => ({ ...current, to: event.target.value }));
              }}
            />{" "}
          </>
        )}
        <label htmlFor={serviceId}>Service</label>{" "}
        <select
          id={serviceId}
          value={focused}
          onChange={(event) => {
            setService(event.target.value);
          }}
        >
          <option value={ALL}>All services</option>
          {serviceKeys.map((key) => (
            <option key={key} value={key}>
              {key}
            </option>
          ))}
        </select>
      </div>
      <p>
        {period.from} to {period.to} (UTC days, inclusive)
      </p>
      {periodError !== undefined ? (
        <p role="alert">{periodError}</p>
      ) : kpis.isPending ? (
        <p role="status">Loading KPIs…</p>
      ) : kpis.isError ? (
        <p role="alert">KPIs could not be loaded.</p>
      ) : (
        <>
          {shown ? (
            <KpiTiles title={focused === ALL ? "All services" : focused} kpis={shown} />
          ) : (
            <p>No figures for this period.</p>
          )}
          {shown && <FirstAckTable kpis={shown} />}
          <PerServiceTable perService={perService} keys={serviceKeys} overall={kpis.data.overall} />
        </>
      )}
    </section>
  );
}

function Tile({ label, value, children }: { label: string; value: string; children?: ReactNode }) {
  return (
    <div role="group" aria-label={label}>
      <h4>{label}</h4>
      <p>
        <strong>{value}</strong>
      </p>
      {children}
    </div>
  );
}

function KpiTiles({ title, kpis }: { title: string; kpis: KpiSet }) {
  const unapproved = kpis.unapprovedActions ?? 0;
  const stormRatio = kpis.stormInvestigationRatio;
  return (
    <section aria-label={`Figures: ${title}`}>
      <h3>{title}</h3>
      <Tile label="Volume" value={`${formatCount(kpis.alerts ?? 0)} alerts`}>
        <p>{formatCount(kpis.investigations ?? 0)} investigations</p>
      </Tile>
      <Tile label="Time to RCA" value={`p50 ${formatDuration(kpis.timeToRcaP50Seconds)}`}>
        <p>p90 {formatDuration(kpis.timeToRcaP90Seconds)}</p>
      </Tile>
      <Tile
        label="Top-1 accuracy"
        value={
          kpis.top1Accuracy === null || kpis.top1Accuracy === undefined
            ? "No graded RCAs"
            : formatRate(kpis.top1Accuracy)
        }
      >
        <p>
          {formatCount(kpis.gradedCount ?? 0)} graded · {formatCount(kpis.unverifiedCount ?? 0)}{" "}
          UNVERIFIED - partial excluded
        </p>
      </Tile>
      <Tile label="Capped alerts" value={formatCount(kpis.cappedAlerts ?? 0)}>
        <p>Not investigated: service hourly cap reached</p>
      </Tile>
      <Tile label="Auto-triage rate" value={formatRate(kpis.autoTriageRate)}>
        <p>RCA posted before the first human acknowledgement</p>
      </Tile>
      <Tile label="Usefulness rate" value={formatRate(kpis.usefulnessRate)} />
      <Tile label="Cost per investigation" value={formatCost(kpis.costPerInvestigation)}>
        <p>Configured cost units</p>
      </Tile>
      <Tile label="Unapproved actions" value={formatCount(unapproved)}>
        <p>{unapproved === 0 ? "OK: target 0" : "Attention: target 0"}</p>
        <p>{formatCount(kpis.blockedAttempts ?? 0)} blocked attempts</p>
      </Tile>
      <Tile label="Graded within 7 days" value={formatRate(kpis.gradingRateWithin7Days)} />
      <Tile label="Alert storms" value={`${formatCount(kpis.stormWindows ?? 0)} storm windows`}>
        <p>
          {stormRatio === null || stormRatio === undefined
            ? "ratio — (no storms)"
            : `ratio ${formatRatio(stormRatio)} (target ≤ 0.5)`}
        </p>
      </Tile>
    </section>
  );
}

function FirstAckTable({ kpis }: { kpis: KpiSet }) {
  const rows = firstAckRows(kpis.firstAckBySource);
  const total = rows.reduce((sum, [, value]) => sum + value, 0);
  if (rows.length === 0) return <p>No acknowledgements recorded.</p>;
  return (
    <table>
      <caption>First acknowledgement by source</caption>
      <thead>
        <tr>
          <th scope="col">Source</th>
          <th scope="col">Alerts</th>
          <th scope="col">Share</th>
        </tr>
      </thead>
      <tbody>
        {rows.map(([source, value]) => (
          <tr key={source}>
            <th scope="row">{FIRST_ACK_LABELS[source] ?? source}</th>
            <td>{formatCount(value)}</td>
            <td>{total > 0 ? formatRate(value / total) : "—"}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function PerServiceRow({ name, kpis }: { name: string; kpis: KpiSet }) {
  return (
    <tr>
      <th scope="row">{name}</th>
      <td>{formatCount(kpis.alerts ?? 0)}</td>
      <td>{formatCount(kpis.investigations ?? 0)}</td>
      <td>{formatDuration(kpis.timeToRcaP50Seconds)}</td>
      <td>{formatDuration(kpis.timeToRcaP90Seconds)}</td>
      <td>
        {formatRate(kpis.top1Accuracy)} ({formatCount(kpis.gradedCount ?? 0)})
      </td>
      <td>{formatCount(kpis.unverifiedCount ?? 0)}</td>
      <td>{formatCount(kpis.cappedAlerts ?? 0)}</td>
      <td>{formatRate(kpis.autoTriageRate)}</td>
      <td>{formatRate(kpis.usefulnessRate)}</td>
      <td>{formatCost(kpis.costPerInvestigation)}</td>
      <td>
        {formatCount(kpis.unapprovedActions ?? 0)} / {formatCount(kpis.blockedAttempts ?? 0)}
      </td>
      <td>{formatRate(kpis.gradingRateWithin7Days)}</td>
      <td>
        {formatCount(kpis.stormWindows ?? 0)} ({formatRatio(kpis.stormInvestigationRatio)})
      </td>
    </tr>
  );
}

function PerServiceTable({
  perService,
  keys,
  overall,
}: {
  perService: Record<string, KpiSet>;
  keys: string[];
  overall: KpiSet | undefined;
}) {
  if (keys.length === 0) return <p>No services in this period.</p>;
  return (
    <table>
      <caption>KPIs per service</caption>
      <thead>
        <tr>
          <th scope="col">Service</th>
          <th scope="col">Alerts</th>
          <th scope="col">Investigations</th>
          <th scope="col">Time to RCA p50</th>
          <th scope="col">Time to RCA p90</th>
          <th scope="col">Top-1 accuracy (graded)</th>
          <th scope="col">UNVERIFIED</th>
          <th scope="col">Capped</th>
          <th scope="col">Auto-triage</th>
          <th scope="col">Usefulness</th>
          <th scope="col">Cost / investigation</th>
          <th scope="col">Unapproved / blocked</th>
          <th scope="col">Graded within 7 days</th>
          <th scope="col">Storm windows (ratio)</th>
        </tr>
      </thead>
      <tbody>
        {keys.map((key) => {
          const kpis = perService[key];
          return kpis ? <PerServiceRow key={key} name={key} kpis={kpis} /> : null;
        })}
      </tbody>
      {overall && (
        <tfoot>
          <PerServiceRow name="All services" kpis={overall} />
        </tfoot>
      )}
    </table>
  );
}
