// The signed-in user for screens rendered inside the shell (the shell has already loaded the
// session through the same query, so this reads the cache).
import { useQuery } from "@tanstack/react-query";

import { fetchSession, hasAnyRole, sessionQueryKey } from "./auth";
import type { CurrentUser } from "./auth";

export function useCurrentUser(): CurrentUser | undefined {
  const session = useQuery({
    queryKey: sessionQueryKey,
    queryFn: () => fetchSession(),
    retry: false,
    staleTime: 60_000,
  });
  return session.data?.status === "authenticated" ? session.data.user : undefined;
}

/** OPERATOR may change; AUDITOR (without OPERATOR) and VIEWER only read (FR-040). */
export function canChange(user: CurrentUser | undefined): boolean {
  return user !== undefined && hasAnyRole(user, ["OPERATOR"]);
}

/** ISO date-time for display; the raw value when it does not parse. */
export function formatTime(value: string | null | undefined): string {
  if (value === null || value === undefined || value === "") return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toISOString().replace(".000Z", "Z");
}
