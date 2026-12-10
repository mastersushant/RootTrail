"""Wire-level guard Protocols for non-HTTP connectors (contracts/connector-spi.md, C7).

``roottrail_safety.policy`` implements them (``KubernetesCallGuard``, ``GitArgvGuard``) and
``roottrail_app.wiring`` injects them into the Kubernetes and git connectors, which call ``check``
before every request or subprocess, so ``roottrail_connectors`` never imports ``roottrail_safety``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ["ArgvGuard", "CallGuard"]


class CallGuard(Protocol):
    """Kubernetes guard: allows only allow-listed ``(verb, resource)`` pairs."""

    def check(self, verb: str, resource: str) -> None:
        """Return normally when allowed; raise ``ReadOnlyViolation`` otherwise."""
        ...


class ArgvGuard(Protocol):
    """git guard: allows only allow-listed argv vectors (subcommand and flags)."""

    def check(self, argv: Sequence[str]) -> None:
        """Return normally when allowed; raise ``ReadOnlyViolation`` otherwise."""
        ...
