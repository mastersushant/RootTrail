// The application shell (T058): session check through `GET /api/v1/me`, sign-in through the BFF,
// and the navigation the user's roles allow. Rendered by the root route in `routes/__root.tsx`.
import { useMutation, useQuery } from "@tanstack/react-query";
import { Outlet, useRouterState } from "@tanstack/react-router";

import { fetchSession, loginHref, logout, navigationFor, sessionQueryKey } from "../lib/auth";
import type { CurrentUser } from "../lib/auth";

export function RootLayout() {
  const session = useQuery({
    queryKey: sessionQueryKey,
    queryFn: () => fetchSession(),
    retry: false,
    staleTime: 60_000,
  });
  const user = session.data?.status === "authenticated" ? session.data.user : undefined;

  return (
    <>
      <header>
        <h1>RootTrail</h1>
        {user && <UserMenu user={user} />}
      </header>
      {user && user.roles.length > 0 && <MainNavigation user={user} />}
      <main>
        {session.isPending ? (
          <p role="status">Checking your session…</p>
        ) : session.isError ? (
          <div role="alert">
            <p>RootTrail could not load your session.</p>
            <button type="button" onClick={() => void session.refetch()}>
              Try again
            </button>
          </div>
        ) : !user ? (
          <SignIn />
        ) : user.roles.length === 0 ? (
          <p role="alert">Your account has no RootTrail role. Ask your platform team for access.</p>
        ) : (
          <Outlet />
        )}
      </main>
    </>
  );
}

function SignIn() {
  const returnTo = useRouterState({ select: (state) => state.location.href });
  return (
    <section aria-labelledby="sign-in-heading">
      <h2 id="sign-in-heading">Sign in</h2>
      <p>You are not signed in.</p>
      <a href={loginHref(returnTo)}>Sign in with SSO</a>
    </section>
  );
}

function MainNavigation({ user }: { user: CurrentUser }) {
  return (
    <nav aria-label="Main">
      <ul>
        {navigationFor(user).map((item) => (
          <li key={item.href}>
            <a href={item.href}>{item.label}</a>
          </li>
        ))}
      </ul>
    </nav>
  );
}

function UserMenu({ user }: { user: CurrentUser }) {
  const signOut = useMutation({ mutationFn: () => logout() });
  return (
    <div aria-label="Current user">
      <span>{user.displayName}</span>
      {user.roles.length > 0 && <span> ({user.roles.join(", ")})</span>}
      <button
        type="button"
        onClick={() => {
          signOut.mutate();
        }}
        disabled={signOut.isPending}
      >
        Sign out
      </button>
      {signOut.isError && <span role="alert">Sign-out failed; try again.</span>}
    </div>
  );
}

export function NotFound() {
  return <p>This screen is not available.</p>;
}
