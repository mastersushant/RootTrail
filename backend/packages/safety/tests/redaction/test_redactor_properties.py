"""Hypothesis properties: idempotence, no detector match after redaction, pseudonym consistency
per investigation. Seeds come from the labelled corpus."""

import json
from pathlib import Path
from typing import cast

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from roottrail_safety.redaction import (
    TOKEN_PATTERN,
    HmacPseudonymiser,
    JsonValue,
    PipelineRedactor,
)

REDACTOR = PipelineRedactor(HmacPseudonymiser(b"p" * 32))


def _corpus() -> list[dict[str, object]]:
    path = Path(__file__).parent / "corpus" / "positives.jsonl"
    lines = path.read_text(encoding="utf-8").replace("{SPLIT}", "").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


CORPUS = _corpus()
SEEDS: list[str] = [str(c["text"]) for c in CORPUS] + [
    str(s) for c in CORPUS for s in cast("list[object]", c["sensitive"])
]
PII_VALUES: list[str] = [
    str(c["sensitive"][0])  # type: ignore[index]
    for c in CORPUS
    if c["kind"] != "SECRET"
]

_noise = st.lists(
    st.sampled_from(
        [*"abcdefXYZ0123456789 _-.:=/@+<>\"'{}[],;\n", "password=", "token: ", "Bearer "]
    ),
    max_size=40,
).map("".join)
_seeded = st.lists(st.one_of(_noise, st.sampled_from(SEEDS)), min_size=1, max_size=6).map("".join)
TEXTS = st.one_of(st.text(max_size=200), _seeded)

SETTINGS = settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])


@SETTINGS
@given(TEXTS)
def test_idempotent(text: str) -> None:
    once = REDACTOR.redact_text(text, "inv-1").value
    assert REDACTOR.redact_text(once, "inv-1").value == once


@SETTINGS
@given(TEXTS)
def test_no_detector_match_after_redaction(text: str) -> None:
    redacted = REDACTOR.redact_text(text, "inv-1").value
    assert REDACTOR.find(redacted) == []
    assert "<<<" not in redacted
    assert ">>>" not in redacted


_plain = st.text(alphabet="abcdefg XYZ", max_size=40)


@SETTINGS
@given(st.sampled_from(PII_VALUES), _plain, _plain)
def test_pseudonym_consistency_per_investigation(value: str, left: str, right: str) -> None:
    def tokens(text: str, scope: str) -> set[str]:
        return set(TOKEN_PATTERN.findall(REDACTOR.redact_text(text, scope).value))

    standalone = tokens(f" {value} ", "inv-A")
    assert standalone
    assert standalone <= tokens(f"{left} {value} ", "inv-A"), "same value -> same token"
    assert standalone <= tokens(f" {value} {right}", "inv-A"), "same value -> same token"
    assert not standalone & tokens(f" {value} ", "inv-B"), "tokens differ between investigations"


_leaf = st.one_of(
    st.none(), st.booleans(), st.integers(), st.sampled_from(SEEDS), st.text(max_size=30)
)
JSON = st.recursive(
    _leaf,
    lambda children: st.one_of(
        st.lists(children, max_size=4),
        st.dictionaries(
            st.one_of(st.text(max_size=10), st.sampled_from(["password", "env", "user"])),
            children,
            max_size=4,
        ),
    ),
    max_leaves=12,
)


def _strings(node: JsonValue) -> list[str]:
    if isinstance(node, str):
        return [node]
    if isinstance(node, list):
        return [s for item in node for s in _strings(item)]
    if isinstance(node, dict):
        return [s for k, v in node.items() for s in (k, *_strings(v))]
    if isinstance(node, int) and not isinstance(node, bool):
        return [str(node)]
    return []


@SETTINGS
@given(JSON)
def test_json_redaction_leaves_no_findings_and_is_idempotent(value: JsonValue) -> None:
    redacted = REDACTOR.redact_json(value, "inv-1").value
    for text in _strings(redacted):
        assert REDACTOR.find(text) == []
    assert REDACTOR.redact_json(redacted, "inv-1").value == redacted
