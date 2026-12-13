"""Alertmanager webhook (`webhook_config`, version "4") → `NormalisedAlert` (FR-001, FR-002).

Only the fields of contracts/openapi.yaml `AlertmanagerWebhook` are read; others are ignored.
Labels, annotations, the alert name and the generator link are redacted at intake (untrusted data).
"""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError

from roottrail_domain.clock import Clock
from roottrail_domain.model import AlertSourceType, AlertStatus, Severity
from roottrail_investigation.correlation.alert_key import VolatileLabels
from roottrail_investigation.intake.alert_record import (
    MAX_ALERTS_PER_NOTIFICATION,
    InvalidAlertPayloadError,
    NormalisedAlert,
)
from roottrail_investigation.intake.normalising import (
    UNNAMED_ALERT,
    computed_fingerprint,
    http_url,
    intake_scope,
    optional_time,
    payload_fingerprint,
    payload_problem,
    redact_mapping,
    redact_text,
)
from roottrail_safety.redaction import Redactor

SUPPORTED_VERSION = "4"


class _Payload(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class AlertmanagerAlert(_Payload):
    status: Literal["firing", "resolved"]
    labels: dict[StrictStr, StrictStr]
    annotations: dict[StrictStr, StrictStr] = Field(default_factory=dict[str, str])
    startsAt: datetime  # noqa: N815 - payload field name
    endsAt: datetime | None = None  # noqa: N815
    generatorURL: StrictStr | None = None  # noqa: N815
    fingerprint: StrictStr | None = None


class AlertmanagerWebhook(_Payload):
    version: StrictStr
    status: Literal["firing", "resolved"]
    groupKey: StrictStr | None = None  # noqa: N815
    receiver: StrictStr | None = None
    externalURL: StrictStr | None = None  # noqa: N815
    alerts: Annotated[list[AlertmanagerAlert], Field(max_length=MAX_ALERTS_PER_NOTIFICATION)]


class AlertmanagerNormaliser:
    """Parses and normalises one Alertmanager notification."""

    source_type = AlertSourceType.ALERTMANAGER

    def __init__(
        self, redactor: Redactor, clock: Clock, *, volatile_labels: VolatileLabels | None = None
    ) -> None:
        self._redactor = redactor
        self._clock = clock
        self._volatile = volatile_labels or VolatileLabels()

    def normalise(self, body: bytes | str, source_instance: str) -> list[NormalisedAlert]:
        """All alerts of the notification; raises `InvalidAlertPayloadError` when malformed."""
        try:
            payload = AlertmanagerWebhook.model_validate_json(body)
        except ValidationError as exc:
            raise InvalidAlertPayloadError(payload_problem(exc)) from None
        if payload.version != SUPPORTED_VERSION:
            msg = f"unsupported Alertmanager webhook version (expected {SUPPORTED_VERSION})"
            raise InvalidAlertPayloadError(msg)
        received_at = self._clock.now()
        scope = intake_scope(source_instance)
        out: list[NormalisedAlert] = []
        for alert in payload.alerts:
            status = AlertStatus.RESOLVED if alert.status == "resolved" else AlertStatus.FIRING
            raw_labels = dict(alert.labels)
            fingerprint = payload_fingerprint(alert.fingerprint)
            url = http_url(alert.generatorURL)
            out.append(
                NormalisedAlert(
                    source_type=self.source_type,
                    source_instance=source_instance,
                    source_fingerprint=fingerprint
                    or computed_fingerprint(raw_labels, self._volatile),
                    fingerprint_computed=not fingerprint,
                    name=redact_text(
                        self._redactor, raw_labels.get("alertname") or UNNAMED_ALERT, scope
                    ),
                    status=status,
                    severity=Severity.normalise(raw_labels.get("severity")),
                    starts_at=optional_time(alert.startsAt) or received_at,
                    ends_at=optional_time(alert.endsAt) if status is AlertStatus.RESOLVED else None,
                    labels=redact_mapping(self._redactor, raw_labels, scope),
                    annotations=redact_mapping(self._redactor, alert.annotations, scope),
                    source_url=redact_text(self._redactor, url, scope) if url else None,
                    match_labels=raw_labels,
                )
            )
        return out
