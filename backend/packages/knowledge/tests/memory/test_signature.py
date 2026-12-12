"""The canonical incident signature (research R8) is deterministic and bounded."""

import pytest

from roottrail_knowledge.memory import SignatureParts, canonical_signature


def test_fields_in_fixed_order_with_sorted_names_and_labels() -> None:
    text = canonical_signature(
        SignatureParts(
            service=" checkout ",
            alert_names=["LatencyP99", "HighErrorRate", "LatencyP99"],
            labels={"severity": "critical", "namespace": "shop", "empty": " "},
            category="DEPLOY",
            symptoms="5xx  above\n5%",
            root_cause="Deploy 4f2a",
            postmortem="Rollback took\t20 min",
        )
    )
    assert text.splitlines() == [
        "service: checkout",
        "alerts: HighErrorRate, LatencyP99",
        "labels: namespace=shop; severity=critical",
        "category: DEPLOY",
        "symptoms: 5xx above 5%",
        "root cause: Deploy 4f2a",
        "postmortem: Rollback took 20 min",
    ]


def test_same_incident_same_text() -> None:
    a = SignatureParts(service="s", alert_names=["B", "A"], labels={"x": "1", "y": "2"})
    b = SignatureParts(service="s", alert_names=("A", "B"), labels={"y": "2", "x": "1"})
    assert canonical_signature(a) == canonical_signature(b)


def test_empty_fields_are_left_out() -> None:
    assert canonical_signature(SignatureParts(service="checkout")) == "service: checkout"


def test_truncation_cuts_the_postmortem_first() -> None:
    text = canonical_signature(
        SignatureParts(service="checkout", root_cause="cert expired", postmortem="p" * 500),
        max_chars=80,
    )
    assert len(text) <= 80
    assert "root cause: cert expired" in text


def test_max_chars_must_be_positive() -> None:
    with pytest.raises(ValueError, match="positive"):
        canonical_signature(SignatureParts(service="s"), max_chars=0)
