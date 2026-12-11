// US2 investigation detail (T127). Deep link target of the Mattermost RCA posts
// (delivery's RcaMessage.investigation_url): `/investigations/{id}`.
import { createRoute } from "@tanstack/react-router";

import { InvestigationDetailPage } from "../../features/investigations/InvestigationDetailPage";
import { rootRoute } from "../__root";

export const investigationDetailRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/investigations/$id",
  component: InvestigationDetailPage,
});
