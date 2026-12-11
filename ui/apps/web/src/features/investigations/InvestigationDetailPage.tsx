// Route screen for `/investigations/$id` (T127): reads the id from the route and shows the detail.
import { getRouteApi } from "@tanstack/react-router";

import { InvestigationDetail } from "./InvestigationDetail";

const route = getRouteApi("/investigations/$id");

export function InvestigationDetailPage() {
  const { id } = route.useParams();
  // Keyed so that moving between investigations resets tabs and the open evidence item.
  return <InvestigationDetail key={id} investigationId={id} />;
}
