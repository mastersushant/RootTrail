"""Startup check that every model base URL stays inside the allowed private CIDRs (R7, FR-019).

Hosts given as IP literals are checked directly. Host names (the platform vLLM Service names) are
resolved once at startup and every resolved address must be inside an allowed network; a name that
does not resolve is rejected (fail closed). The egress NetworkPolicy is the second guard.

Loopback equivalents: an IPv4-mapped address (``::ffff:a.b.c.d``) is checked as its IPv4 address,
and the unspecified addresses (``0.0.0.0/8``, ``::``) reach the local host just like ``127.0.0.0/8``
and ``::1``. Such an address is accepted only when an allowed network is itself a loopback network
(inside ``127.0.0.0/8`` or ``::1/128``); a broad range that merely covers loopback (``0.0.0.0/0``)
does not grant it. Whether loopback may be configured at all is the deployment profile's decision
(``roottrail_app.config.model_settings`` refuses it outside local/test).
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


LOOPBACK_NETWORKS: tuple[IPNetwork, ...] = (
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv6Network("::1/128"),
)
"""The canonical loopback networks; an allowed network inside one of these grants loopback."""

LOOPBACK_EQUIVALENT_NETWORKS: tuple[IPNetwork, ...] = (
    *LOOPBACK_NETWORKS,
    ipaddress.IPv4Network("0.0.0.0/8"),
    ipaddress.IPv6Network("::/128"),
    ipaddress.IPv6Network("::ffff:127.0.0.0/104"),
    ipaddress.IPv6Network("::ffff:0.0.0.0/104"),
)
"""Every network that reaches the local host: loopback, unspecified and their IPv4-mapped forms."""


def canonical_address(address: IPAddress) -> IPAddress:
    """``address`` with an IPv4-mapped IPv6 address replaced by its IPv4 address."""
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def is_loopback_equivalent(address: IPAddress) -> bool:
    """True for loopback and unspecified addresses, including their IPv4-mapped forms."""
    canonical = canonical_address(address)
    return (
        canonical.is_loopback
        or canonical.is_unspecified
        or any(canonical in network for network in LOOPBACK_EQUIVALENT_NETWORKS)
    )


def overlaps_loopback(network: IPNetwork) -> bool:
    """True when ``network`` contains any loopback or unspecified (or IPv4-mapped) address."""
    for candidate in LOOPBACK_EQUIVALENT_NETWORKS:
        if isinstance(network, ipaddress.IPv4Network) and isinstance(
            candidate, ipaddress.IPv4Network
        ):
            if network.overlaps(candidate):
                return True
        elif (
            isinstance(network, ipaddress.IPv6Network)
            and isinstance(candidate, ipaddress.IPv6Network)
            and network.overlaps(candidate)
        ):
            return True
    return False


def _is_loopback_network(network: IPNetwork) -> bool:
    if isinstance(network, ipaddress.IPv4Network):
        return network.subnet_of(ipaddress.IPv4Network("127.0.0.0/8"))
    return network.subnet_of(ipaddress.IPv6Network("::1/128"))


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
        self._allows_loopback = any(_is_loopback_network(n) for n in networks)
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
        for resolved in self._addresses(name, host):
            address = canonical_address(resolved)
            if is_loopback_equivalent(address):
                if not self._allows_loopback:
                    raise DisallowedModelEndpointError(
                        f"model profile {name!r}: host {host!r} resolves to {resolved}, a loopback"
                        " or unspecified address, and no loopback network is allowed"
                    )
                continue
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
