// US6 historical import (T176): `/admin/imports`, for operators in the platform-operator group.
import { createRoute } from "@tanstack/react-router";

import { ImportsPage } from "../../features/imports/ImportsPage";
import { rootRoute } from "../__root";

export const importsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/admin/imports",
  component: ImportsPage,
});
