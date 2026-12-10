# ADR-017: Per-service access control from SSO owning groups; read-all auditor role

- **Status**: Accepted
- **Date**: 2026-12-09
- **Deciders**: Product owner
- **Covers**: P7, FR-040, FR-027; R14, R21; constitution Principle VII

## Context

FR-027 required organisation SSO for the web UI with viewer and operator roles. The security
hardening decided for the MVP (P7) adds FR-040: viewers and operators see, grade and configure
only the services they own, and security reviewers need read access to everything without change
rights.

## Decision

- Backend-for-frontend in `roottrail_app.security`: Authlib OIDC client (Authorization Code +
  PKCE) against the org IdP; tokens stay server-side in a Postgres session table; the browser holds
  an opaque session id in an HttpOnly, Secure, SameSite=Lax cookie; state-changing calls need a
  CSRF token in `X-CSRF-Token`. Roles `VIEWER`, `OPERATOR` and `AUDITOR` are mapped from IdP group
  claims via configuration.
- Each `service` row lists its `owning_groups`. A `VIEWER` or `OPERATOR` sees, grades and
  (operator) configures only services whose owning groups intersect the user's group claim. The
  filter is applied in the repository layer (investigations, alerts, trace, evidence, grades, KPIs,
  audit events) and by an authorisation dependency on single-object endpoints, which return 404 for
  other services so their existence is not disclosed.
- `AUDITOR` reads all services, traces, KPIs and audit events and has no change rights, not even
  grading.
- Global actions (global kill switch, imports, creating a service) need `OPERATOR` plus membership
  of `roottrail.security.platform-operator-group`.
- The same check applies to Mattermost callbacks (resolved SSO identity) and to `/mcp` (token
  groups). The domain port `ServiceAccessPolicy` is implemented only in `roottrail_app.security`.
- `owning_groups` is required for `enabled`: a service can be saved without groups while being
  onboarded, but cannot be enabled.
- Auth endpoint names (P17, no separate ADR): `/auth/login`, `/auth/callback`, `/auth/logout`,
  cookie `roottrail_session`.

## Consequences

### Positive

- Least-privilege visibility per service; reviewers get full read access without write rights.

### Negative

- Needs each pilot service's SSO groups and an IdP group claim in the token (plan risk 11).

## Alternatives considered

- *SPA holding access tokens*: rejected; tokens in browser storage.
- *Signed client-side session cookies (Starlette `SessionMiddleware`)*: rejected; tokens would
  travel in the cookie and sessions could not be revoked server-side.
- *fastapi-users or a full auth framework*: rejected; built around local user accounts, not an
  external IdP BFF.
- *Keycloak as a mandatory component*: rejected; we use the existing org IdP (Keycloak only for
  local dev).
- *Keeping the Spring Security default names (`SESSION`, `/oauth2/authorization/oidc`)*: rejected
  by the product owner on 2026-12-10 (P17).

## References

- [research.md R14](../../specs/001-investigate-mvp/research.md#r14-authentication-and-authorisation)
- [research.md R21](../../specs/001-investigate-mvp/research.md#r21-backend-package-layout-and-import-linter-boundaries)
- [plan.md, P7, P17 and Open risk 11](../../specs/001-investigate-mvp/plan.md#platform-deployment-and-scope-decisions-product-owner-2026-12-09-and-2026-12-10)
- [spec.md FR-027, FR-040](../../specs/001-investigate-mvp/spec.md#functional-requirements)
- ADR-012, ADR-016
