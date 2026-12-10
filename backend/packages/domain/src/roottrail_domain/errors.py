"""Domain errors. Adapters translate them to HTTP statuses, tool errors or exit codes."""


class DomainError(Exception):
    """Base of all RootTrail domain errors. Messages never carry content, secrets or PII."""


class NotFoundError(DomainError):
    """The referenced entity does not exist (or is outside the caller's service scope)."""


class AccessDeniedError(DomainError):
    """The caller's roles or groups do not allow the operation (FR-040)."""


class ValidationFailedError(DomainError):
    """The request violates a domain rule (e.g. a budget below the minimum, FR-016)."""


class ConflictError(DomainError):
    """The operation conflicts with the current state (e.g. a duplicate or a refused gate)."""


class OptimisticLockError(ConflictError):
    """The entity changed since it was read (`Service.version`)."""


class InvalidStateTransitionError(ConflictError):
    """The state machine does not allow the requested transition."""

    def __init__(self, entity: str, current: str, target: str) -> None:
        super().__init__(f"{entity}: transition {current} -> {target} is not allowed")
        self.entity = entity
        self.current = current
        self.target = target
