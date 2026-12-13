// Per-release benchmark gate (T175d): `/admin/benchmarks`, for operators, auditors (read-only) and
// waiver approvers.
import { createRoute } from "@tanstack/react-router";

import { BenchmarkRunsPage } from "../../features/benchmarks/BenchmarkRunsPage";
import { rootRoute } from "../__root";

export const benchmarkRunsRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/admin/benchmarks",
  component: BenchmarkRunsPage,
});
