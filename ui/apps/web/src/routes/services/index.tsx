// US4 services list (T152); every role sees the services it may read.
import { createRoute } from "@tanstack/react-router";

import { ServiceList } from "../../features/services/ServiceList";
import { rootRoute } from "../__root";

export const servicesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/services",
  component: ServiceList,
});
