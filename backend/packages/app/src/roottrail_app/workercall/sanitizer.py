"""The worker-call result sanitizer: a last redaction pass before a result is stored (T052a).

Results reaching the executor have already passed `RedactingConnector`; this second pass with the
same `Redactor` makes the `worker_call.result` column hold only redacted content even if a handler
slipped (defence in depth, FR-009). Redaction failures propagate, and the executor then fails the
call without storing anything.
"""

from collections.abc import Mapping
from typing import cast

from roottrail_app.workercall.executor import ClaimedWorkerCall
from roottrail_safety.redaction import JsonValue, Redactor


class RedactingResultSanitizer:
    def __init__(self, redactor: Redactor) -> None:
        self._redactor = redactor

    def __call__(self, call: ClaimedWorkerCall, result: Mapping[str, object]) -> dict[str, object]:
        # Pseudonyms are consistent per investigation; ad-hoc calls get their own scope.
        scope = str(call.investigation_id or call.id)
        redacted = self._redactor.redact_json(cast("JsonValue", dict(result)), scope).value
        if not isinstance(redacted, dict):
            msg = "redacted result is not an object"
            raise TypeError(msg)
        return dict(redacted)
