import { createRoute, redirect } from "@tanstack/react-router";

import { AlertsPage } from "../features/alerts/AlertsPage";
import { AuditPage } from "../features/audit/AuditPage";
import { KillSwitchPage } from "../features/killswitch/KillSwitchPage";
import { KpiDashboard } from "../features/kpis/KpiDashboard";
import { QueuePage } from "../features/queue/QueuePage";
import { rootRoute } from "./__root";
import { benchmarkRunsRoute } from "./admin/benchmarks";
import { importsRoute } from "./admin/imports";
import { memoryBatchesRoute } from "./admin/memory";
import { investigationDetailRoute } from "./investigations/$id";
import { investigationsRoute } from "./investigations/index";
import { serviceSettingsRoute } from "./services/$key";
import { servicesRoute } from "./services/index";

// Screens (investigations, trace, grading, KPIs, services, kill switch, audit, imports) are added
// by the user-story tasks as children of the root route in `__root.tsx`.
// The home page is the investigation history (US2), which every role may open.
const homeRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/",
  beforeLoad: () => {
    redirect({ to: "/investigations", replace: true, throw: true });
  },
});

// US7 operator safety controls (T117)
const killSwitchRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/kill-switch",
  component: KillSwitchPage,
});

const alertsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/alerts",
  component: AlertsPage,
});

const auditRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/audit",
  component: AuditPage,
});

// US3 KPI dashboard (T147); every role may read the KPIs of the services it sees.
const kpisRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/kpis",
  component: KpiDashboard,
});

// US5 investigation queue (T161); every role may see the queue of the services it sees.
const queueRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/queue",
  component: QueuePage,
});

export const routeTree = rootRoute.addChildren([
  homeRoute,
  investigationsRoute,
  investigationDetailRoute,
  killSwitchRoute,
  alertsRoute,
  auditRoute,
  kpisRoute,
  queueRoute,
  servicesRoute,
  serviceSettingsRoute,
  // US6 historical import (T176) and memory promotion batches (T175c)
  importsRoute,
  memoryBatchesRoute,
  // Release benchmarks and their waivers (T175d)
  benchmarkRunsRoute,
]);
