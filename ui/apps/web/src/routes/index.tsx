import { Outlet, createRootRoute, createRoute } from "@tanstack/react-router";

// Screens (investigations, trace, grading, KPIs, services, kill switch, audit, imports) are added
// by the user-story tasks; this is the shell they plug into.
const rootRoute = createRootRoute({
  component: () => (
    <>
      <header>
        <h1>RootTrail</h1>
      </header>
      <main>
        <Outlet />
      </main>
    </>
  ),
});

const homeRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/",
  component: () => <p>Investigate MVP</p>,
});

export const routeTree = rootRoute.addChildren([homeRoute]);
