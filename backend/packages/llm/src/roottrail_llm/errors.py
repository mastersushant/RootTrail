"""Model gateway errors. Messages never carry prompt or response content."""

from roottrail_llm.messages import TokenUsage


class ModelGatewayError(Exception):
    """Base class of every model gateway failure."""


class ModelUnavailable(ModelGatewayError):  # noqa: N818 - name fixed by tasks.md T048
    """Retryable: the model server is overloaded (429/503), unreachable or timed out.

    ``retry_after_s`` is the server's ``Retry-After`` hint, if any.
    """

    def __init__(
        self,
        message: str,
        *,
        profile: str,
        status_code: int | None = None,
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__(message)
        self.profile = profile
        self.status_code = status_code
        self.retry_after_s = retry_after_s


class ModelCallFailed(ModelGatewayError):  # noqa: N818 - parallel to ModelUnavailable
    """Non-retryable model server error (e.g. 400, 401, 404)."""

    def __init__(self, message: str, *, profile: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.profile = profile
        self.status_code = status_code


class ModelOutputInvalid(ModelGatewayError):  # noqa: N818 - parallel to ModelUnavailable
    """The reply did not validate against the output model.

    ``validation_error`` is meant to be appended to the single retry prompt (contract
    agent-structured-outputs); ``usage`` is what the failed call consumed, to be settled.
    """

    def __init__(
        self,
        message: str,
        *,
        profile: str,
        validation_error: str,
        usage: TokenUsage,
    ) -> None:
        super().__init__(message)
        self.profile = profile
        self.validation_error = validation_error
        self.usage = usage


class EmbeddingDimensionMismatch(ModelGatewayError):  # noqa: N818 - reads as a fact
    """The embedding server returned vectors of an unexpected dimension."""
