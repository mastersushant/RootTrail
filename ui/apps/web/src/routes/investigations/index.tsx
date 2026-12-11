// US2 investigation list (T126).
import { createRoute } from "@tanstack/react-router";

import { InvestigationList } from "../../features/investigations/InvestigationList";
import { rootRoute } from "../__root";

export const investigationsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/investigations",
  component: InvestigationList,
});
