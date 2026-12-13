"""Grafana unified alerting webhook → `NormalisedAlert` (FR-001, FR-002).

Same alert shape as Alertmanager plus Grafana fields (contracts/openapi.yaml `GrafanaWebhook`).
An alert without its own `status` takes the notification's; without `startsAt` it starts when it was
received. The link is the panel, else the dashboard, else the generator URL. `values` (the query
results that fired the rule) are not kept.
"""

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, ValidationError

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

_STATUSES = {"firing": AlertStatus.FIRING, "resolved": AlertStatus.RESOLVED}


class _Payload(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class GrafanaAlert(_Payload):
    status: StrictStr | None = None
    labels: dict[StrictStr, StrictStr] = Field(default_factory=dict[str, str])
    annotations: dict[StrictStr, StrictStr] = Field(default_factory=dict[str, str])
    startsAt: datetime | None = None  # noqa: N815 - payload field name
    endsAt: datetime | None = None  # noqa: N815
    generatorURL: StrictStr | None = None  # noqa: N815
    fingerprint: StrictStr | None = None
    silenceURL: StrictStr | None = None  # noqa: N815
    dashboardURL: StrictStr | None = None  # noqa: N815
    panelURL: StrictStr | None = None  # noqa: N815


class GrafanaWebhook(_Payload):
    status: StrictStr
    orgId: StrictInt | None = None  # noqa: N815
    externalURL: StrictStr | None = None  # noqa: N815
    alerts: Annotated[list[GrafanaAlert], Field(max_length=MAX_ALERTS_PER_NOTIFICATION)]


class GrafanaNormaliser:
    """Parses and normalises one Grafana notification."""

    source_type = AlertSourceType.GRAFANA

    def __init__(
        self, redactor: Redactor, clock: Clock, *, volatile_labels: VolatileLabels | None = None
    ) -> None:
        self._redactor = redactor
        self._clock = clock
        self._volatile = volatile_labels or VolatileLabels()

    def normalise(self, body: bytes | str, source_instance: str) -> list[NormalisedAlert]:
        """All alerts of the notification; raises `InvalidAlertPayloadError` when malformed."""
        try:
            payload = GrafanaWebhook.model_validate_json(body)
        except ValidationError as exc:
            raise InvalidAlertPayloadError(payload_problem(exc)) from None
        received_at = self._clock.now()
        scope = intake_scope(source_instance)
        out: list[NormalisedAlert] = []
        for index, alert in enumerate(payload.alerts):
            status = _STATUSES.get((alert.status or payload.status).strip().lower())
            if status is None:
                msg = f"malformed payload (alerts.{index}.status: unknown status)"
                raise InvalidAlertPayloadError(msg)
            raw_labels = dict(alert.labels)
            fingerprint = payload_fingerprint(alert.fingerprint)
            url = (
                http_url(alert.panelURL)
                or http_url(alert.dashboardURL)
                or http_url(alert.generatorURL)
            )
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
