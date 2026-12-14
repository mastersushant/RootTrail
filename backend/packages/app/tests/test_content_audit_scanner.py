"""T186a: the content-audit scanner (production detectors + independent rule set). No Docker.

Canary values are built by concatenation so that no literal secret sits in the source.
"""

import pytest

from roottrail_app.jobs.content_audit import ContentScanner
from roottrail_app.jobs.content_audit_rules import denied_key, independent_rules, strip_tokens

AWS_KEY = "AKIA" + "Z7QW" + "LMNO" + "PQRS" + "TUVX"
GH_TOKEN = "ghp" + "_" + "a1B2c3D4e5F6g7H8i9J0" + "k1L2m3N4o5P6q7R8s9T0"
JWT = "eyJ" + "hbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiIxMjM0In0" + "." + "c2lnbmF0dXJlLXZhbHVl"
EMAIL = "jane.doe" + "@" + "example-corp" + ".com"
CARD = "4111" + "-1111" + "-1111" + "-1111"
IBAN = "DE89" + " 3704 0044 0532 0130 00"
PEM = "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIB\n-----END RSA " + "PRIVATE KEY-----"
URL_CREDS = "postgres://app:" + "s3cr3t-pw" + "@db:5432/x"


def _independent(text: str) -> set[str]:
    plain = strip_tokens(text)
    return {rule.rule_id for rule in independent_rules() if rule.hits(plain)}


@pytest.mark.parametrize(
    ("value", "rule_id"),
    [
        (f"key={AWS_KEY}", "ind.aws-key-id"),
        (f"pushed {GH_TOKEN}", "ind.github-token"),
        (f"Authorization: Bearer {JWT}", "ind.jwt"),
        (f"Authorization: Bearer {JWT}", "ind.bearer"),
        (f"from {EMAIL}", "ind.email"),
        (f"card {CARD}", "ind.card-luhn"),
        (f"iban {IBAN}", "ind.iban-mod97"),
        (PEM, "ind.pem-private-key"),
        (URL_CREDS, "ind.url-userinfo"),
        ("client 203.0.113.7 timed out", "ind.ipv4"),
        ("call +31 612345678", "ind.phone-e164"),
        ('{"password": "' + "Tr0ub4dor" + '&3"}', "ind.key-value-secret"),
    ],
)
def test_independent_rules_catch_canaries(value: str, rule_id: str) -> None:
    assert rule_id in _independent(value)


@pytest.mark.parametrize(
    "value",
    [
        "p99 latency above 2s for <EMAIL:5f3a9c0d1e> on <IP:0a1b2c3d4e>",
        "password: <SECRET:masked>",
        "card 4111-1111-1111-1112",  # fails Luhn
        "version 1.2.3 on 127.0.0.1 and 0.0.0.0",
        "deploy 7f3c2a1 rolled back after 12 minutes",
    ],
)
def test_independent_rules_leave_redacted_and_benign_text(value: str) -> None:
    assert _independent(value) == set()


def test_scanner_reports_detector_ids_and_counts_only() -> None:
    hits = ContentScanner().scan({"annotations": {"description": f"{AWS_KEY} by {EMAIL}"}})
    assert ("prod.aws-access-key-id", "SECRET") in hits
    assert ("ind.aws-key-id", "SECRET") in hits
    assert ("ind.email", "EMAIL") in hits
    for detector, kind in hits:
        assert AWS_KEY not in detector
        assert EMAIL not in detector
        assert kind.isupper()


def test_scanner_flags_unredacted_values_under_denied_keys() -> None:
    scanner = ContentScanner()
    hits = scanner.scan({"db_password": "plain" + "text-value"})
    assert ("prod.structural-field", "FIELD") in hits
    assert ("ind.denied-key", "FIELD") in hits
    assert scanner.scan({"db_password": "<FIELD:masked>", "tokens_in": 12}) == {}


def test_scanner_walks_nested_json_and_ignores_non_text() -> None:
    hits = ContentScanner().scan([{"a": [1, 2.5, True, None, {"b": f"x {GH_TOKEN}"}]}])
    assert ("ind.github-token", "SECRET") in hits
    assert ContentScanner().scan(None) == {}
    assert ContentScanner().scan({"n": 3, "ok": False}) == {}


@pytest.mark.parametrize(
    ("key", "denied"),
    [
        ("password", True),
        ("db_password", True),
        ("client_secret", True),
        ("api-key", True),
        ("tokens_in", False),
        ("prompt_template_id", False),
        ("secretary", False),
    ],
)
def test_denied_key(key: str, *, denied: bool) -> None:
    assert denied_key(key) is denied
