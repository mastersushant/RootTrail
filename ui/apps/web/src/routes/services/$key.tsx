// US4 service settings (T152, T152a, T152b): `/services/{key}`.
import { createRoute } from "@tanstack/react-router";

import { ServiceSettingsPage } from "../../features/services/ServiceSettings";
import { rootRoute } from "../__root";

export const serviceSettingsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/services/$key",
  component: ServiceSettingsPage,
});
