// Root route of the SPA (T058): every screen renders inside the application shell.
import { createRootRoute } from "@tanstack/react-router";

import { NotFound, RootLayout } from "../components/AppShell";

export const rootRoute = createRootRoute({
  component: RootLayout,
  notFoundComponent: NotFound,
});
