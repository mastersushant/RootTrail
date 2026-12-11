import { createRoute } from "@tanstack/react-router";

import { AlertsPage } from "../features/alerts/AlertsPage";
import { AuditPage } from "../features/audit/AuditPage";
import { KillSwitchPage } from "../features/killswitch/KillSwitchPage";
import { rootRoute } from "./__root";

// Screens (investigations, trace, grading, KPIs, services, kill switch, audit, imports) are added
// by the user-story tasks as children of the root route in `__root.tsx`.
const homeRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/",
  component: () => <p>Investigate MVP</p>,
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

export const routeTree = rootRoute.addChildren([
  homeRoute,
  killSwitchRoute,
  alertsRoute,
  auditRoute,
]);
