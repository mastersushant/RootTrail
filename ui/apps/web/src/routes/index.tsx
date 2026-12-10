import { createRoute } from "@tanstack/react-router";

import { rootRoute } from "./__root";

// Screens (investigations, trace, grading, KPIs, services, kill switch, audit, imports) are added
// by the user-story tasks as children of the root route in `__root.tsx`.
const homeRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/",
  component: () => <p>Investigate MVP</p>,
});

export const routeTree = rootRoute.addChildren([homeRoute]);
