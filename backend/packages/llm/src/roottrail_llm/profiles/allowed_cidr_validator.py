"""Startup check that every model base URL stays inside the allowed private CIDRs (R7, FR-019).

Hosts given as IP literals are checked directly. Host names (the platform vLLM Service names) are
resolved once at startup and every resolved address must be inside an allowed network; a name that
does not resolve is rejected (fail closed). The egress NetworkPolicy is the second guard.
"""

import ipaddress
import socket
from collections.abc import Callable, Iterable, Sequence
from urllib.parse import urlsplit

type IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
type HostResolver = Callable[[str], Sequence[str]]
"""Resolves a host name to its IP address strings (injectable for tests)."""

DEFAULT_ALLOWED_CIDRS: tuple[str, ...] = (
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "fd00::/8",
)
"""RFC 1918 private ranges and IPv6 unique-local addresses (in-cluster and private networks)."""


class DisallowedModelEndpointError(ValueError):
    """A model base URL is malformed or resolves outside the allowed CIDRs."""


def system_resolver(host: str) -> Sequence[str]:
    """Resolve ``host`` with the system resolver (blocking; used only at startup)."""
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    return [str(info[4][0]) for info in infos]


class AllowedCidrValidator:
    """Checks model base URLs against a list of allowed networks."""

    def __init__(
        self,
        allowed_cidrs: Iterable[str] = DEFAULT_ALLOWED_CIDRS,
        resolver: HostResolver = system_resolver,
    ) -> None:
        networks: list[IPNetwork] = [ipaddress.ip_network(c, strict=True) for c in allowed_cidrs]
        if not networks:
            raise DisallowedModelEndpointError("no allowed CIDRs configured for model endpoints")
        self._networks = tuple(networks)
        self._resolver = resolver

    @property
    def networks(self) -> tuple[IPNetwork, ...]:
        return self._networks

    def validate(self, name: str, base_url: str) -> None:
        """Raise :class:`DisallowedModelEndpointError` unless ``base_url`` is allowed.

        ``name`` identifies the profile in the error message; the URL itself is reported without
        credentials (none are allowed in it anyway).
        """
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https"):
            raise DisallowedModelEndpointError(
                f"model profile {name!r}: base URL scheme must be http or https"
            )
        if parts.username is not None or parts.password is not None:
            raise DisallowedModelEndpointError(
                f"model profile {name!r}: base URL must not carry credentials"
            )
        host = parts.hostname
        if not host:
            raise DisallowedModelEndpointError(f"model profile {name!r}: base URL has no host")
        for address in self._addresses(name, host):
            if not any(address in network for network in self._networks):
                raise DisallowedModelEndpointError(
                    f"model profile {name!r}: host {host!r} resolves to {address}, "
                    "outside the allowed CIDRs"
                )

    def _addresses(self, name: str, host: str) -> list[IPAddress]:
        try:
            return [ipaddress.ip_address(host)]
        except ValueError:
            pass
        try:
            resolved = self._resolver(host)
        except OSError as exc:
            raise DisallowedModelEndpointError(
                f"model profile {name!r}: host {host!r} does not resolve"
            ) from exc
        if not resolved:
            raise DisallowedModelEndpointError(
                f"model profile {name!r}: host {host!r} does not resolve"
            )
        # Strip an IPv6 zone index (fe80::1%eth0) before parsing.
        return [ipaddress.ip_address(raw.split("%", 1)[0]) for raw in resolved]
