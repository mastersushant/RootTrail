// US6 memory promotion batches (T175c): `/admin/memory`, for operators and auditors (read-only).
import { createRoute } from "@tanstack/react-router";

import { MemoryBatchesPage } from "../../features/memory/MemoryBatchesPage";
import { rootRoute } from "../__root";

export const memoryBatchesRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/admin/memory",
  component: MemoryBatchesPage,
});
