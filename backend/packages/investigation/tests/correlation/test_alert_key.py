"""T157: `Alert.alert_key` and the label-hash fingerprint fallback (R4, data-model.md `Alert`).

`alert_key = sha256(source_type:source_instance:source_fingerprint)`. When the payload carries no
usable fingerprint, it is the SHA-256 (16 hex) of the sorted label set without the volatile labels
(configurable; default `pod`, `instance`, `container_id` and every `__*` label), so the same alert
re-fired from another pod or scrape target deduplicates.
"""

from datetime import UTC, datetime

import pytest

from roottrail_domain.clock import FixedClock
from roottrail_domain.model import AlertSourceType
from roottrail_investigation.correlation import (
    DEFAULT_VOLATILE_LABELS,
    VolatileLabels,
    alert_key,
    label_fingerprint,
)
from roottrail_investigation.intake import AlertmanagerNormaliser
from roottrail_investigation.intake.normalising import computed_fingerprint
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

LABELS = {"alertname": "HighErrorRate", "service": "podinfo", "severity": "critical"}


def test_alert_key_is_sha256_of_type_instance_fingerprint() -> None:
    key = alert_key(AlertSourceType.ALERTMANAGER, "am", "0123abcd")
    assert len(key) == 64
    assert key == alert_key(AlertSourceType.ALERTMANAGER, "am", "0123abcd")
    assert key != alert_key(AlertSourceType.GRAFANA, "am", "0123abcd")
    assert key != alert_key(AlertSourceType.ALERTMANAGER, "am-2", "0123abcd")
    assert key != alert_key(AlertSourceType.ALERTMANAGER, "am", "0123abce")


def test_default_volatile_labels() -> None:
    assert DEFAULT_VOLATILE_LABELS == ("pod", "instance", "container_id", "__*")
    volatile = VolatileLabels()
    assert volatile.is_volatile("pod")
    assert volatile.is_volatile("instance")
    assert volatile.is_volatile("container_id")
    assert volatile.is_volatile("__name__")
    assert volatile.is_volatile("__meta_kubernetes_pod_name")
    assert not volatile.is_volatile("service")
    assert not volatile.is_volatile("pod_name"), "exact names match exactly"


def test_volatile_labels_do_not_change_the_fingerprint() -> None:
    a = label_fingerprint({**LABELS, "pod": "podinfo-7d9f-abcde", "instance": "10.0.0.1:9090"})
    b = label_fingerprint({**LABELS, "pod": "podinfo-7d9f-zzzzz", "instance": "10.0.0.2:9090"})
    c = label_fingerprint({**LABELS, "__replica__": "1", "container_id": "docker://x"})
    assert a == b == c == label_fingerprint(LABELS)
    assert len(a) == 16
    assert int(a, 16) >= 0
    assert label_fingerprint({**LABELS, "severity": "warning"}) != a


def test_label_order_does_not_matter() -> None:
    assert label_fingerprint(dict(reversed(list(LABELS.items())))) == label_fingerprint(LABELS)


def test_volatile_labels_are_configurable() -> None:
    region = VolatileLabels(("region", "zone_*"))
    with_region = {**LABELS, "region": "eu-1", "zone_a": "x"}
    assert label_fingerprint(with_region, region) == label_fingerprint(LABELS, region)
    # `pod` is no longer volatile with this configuration.
    assert label_fingerprint({**LABELS, "pod": "p1"}, region) != label_fingerprint(LABELS, region)


def test_only_volatile_labels_still_give_distinct_fingerprints() -> None:
    """Nothing stable left: the full label set is hashed rather than collapsing all to one key."""
    assert label_fingerprint({"pod": "a"}) != label_fingerprint({"pod": "b"})


def test_normaliser_fallback_uses_the_label_hash() -> None:
    labels = {**LABELS, "pod": "podinfo-1"}
    assert computed_fingerprint(labels) == label_fingerprint(labels)
    custom = VolatileLabels(("severity",))
    assert computed_fingerprint(labels, custom) == label_fingerprint(labels, custom)


@pytest.mark.parametrize("pattern", ["", "a*b", "*", "po d", "x**"])
def test_invalid_patterns_are_refused(pattern: str) -> None:
    with pytest.raises(ValueError, match="volatile label"):
        VolatileLabels((pattern,))


def test_normalisers_use_the_configured_volatile_labels() -> None:
    body = (
        '{"version": "4", "status": "firing", "receiver": "r", "groupLabels": {}, '
        '"commonLabels": {}, "commonAnnotations": {}, "externalURL": "http://am", '
        '"groupKey": "k", "alerts": [{"status": "firing", "labels": {"alertname": "A", '
        '"service": "s", "pod": "%s"}, "annotations": {}, '
        '"startsAt": "2026-12-10T09:00:00Z", "endsAt": "0001-01-01T00:00:00Z"}]}'
    )
    redactor = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
    clock = FixedClock(datetime(2026, 12, 10, 9, 1, tzinfo=UTC))
    default = AlertmanagerNormaliser(redactor, clock)
    keep_pod = AlertmanagerNormaliser(redactor, clock, volatile_labels=VolatileLabels(("x",)))
    (a,) = default.normalise(body % "p1", "am")
    (b,) = default.normalise(body % "p2", "am")
    assert a.fingerprint_computed
    assert a.source_fingerprint == b.source_fingerprint
    (c,) = keep_pod.normalise(body % "p1", "am")
    (d,) = keep_pod.normalise(body % "p2", "am")
    assert c.source_fingerprint != d.source_fingerprint
