"""``ScopeValidator``: every query intent against the service scope and look-back caps, before any
network call (connector-spi C6, research R2). Built on the SPI's shared ``check_query_scope``,
which connectors also run themselves (defence in depth)."""

from roottrail_connectors.spi import ConnectorQuery, ExecutionContext, check_query_scope
from roottrail_domain.clock import Clock

__all__ = ["ScopeValidator"]


class ScopeValidator:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock

    def validate(self, query: ConnectorQuery, ctx: ExecutionContext) -> None:
        """Raise ``ScopeViolation`` for an out-of-scope data source, label matcher, index
        pattern, cluster, namespace, repository, branch, path or time range."""
        check_query_scope(query, ctx, self._clock.now())
