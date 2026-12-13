"""`roottrail.intake.*`: where the intake webhooks find the caller address (FR-041, research R4).

`trusted-proxy-hops` is the number of trusted reverse proxies (the Ingress controller) in front of
`roottrail-api`; each appends the address it received the request from to `X-Forwarded-For`, so
the caller address checked against `roottrail.alert-sources.<name>.allowed-cidrs` is the entry that
many places from the right. The NetworkPolicy limits ingress to `roottrail-api` to the Ingress
controller, so that entry cannot be forged. `0` uses the TCP peer address (no proxy). A request
with fewer entries than hops has no trusted caller address and fails every allow-list (403).

`trusted-proxy-cidrs` (security review M1): `X-Forwarded-For` is read only when the TCP peer is
inside one of these networks (the Ingress controller pods); a request from any other peer (a pod
that reaches `roottrail-api` directly) is judged by its peer address. Empty: `X-Forwarded-For` is
never trusted. Required outside the local and test profiles when `trusted-proxy-hops` > 0
(`SafetyConfigValidator`).

`volatile-labels` (research R4, T157): labels left out of the fallback fingerprint of alerts whose
payload has no usable fingerprint (the alert's dedup key): exact label names, or prefixes ending in
`*`. Default `pod`, `instance`, `container_id`, `__*`.
"""

import ipaddress
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from roottrail_investigation.correlation import DEFAULT_VOLATILE_LABELS, VolatileLabels


def _networks(cidrs: tuple[str, ...]) -> tuple[str, ...]:
    for cidr in cidrs:
        try:
            ipaddress.ip_network(cidr, strict=True)
        except ValueError as exc:
            msg = f"trusted-proxy-cidrs: {cidr!r} is not a network address ({exc})"
            raise ValueError(msg) from None
    return cidrs


def _volatile(patterns: tuple[str, ...]) -> tuple[str, ...]:
    VolatileLabels(patterns)  # raises ValueError for an invalid pattern
    return patterns


class IntakeSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    trusted_proxy_hops: int = Field(default=1, ge=0, le=5)
    trusted_proxy_cidrs: Annotated[tuple[str, ...], AfterValidator(_networks)] = ()
    # --- lane C (T157): fallback fingerprint ---
    volatile_labels: Annotated[tuple[str, ...], AfterValidator(_volatile)] = DEFAULT_VOLATILE_LABELS

    def volatile(self) -> VolatileLabels:
        return VolatileLabels(self.volatile_labels)
