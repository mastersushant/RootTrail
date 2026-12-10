"""Shared corpus loading and fixtures for the redaction tests."""

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor, RedactionProfile

CORPUS = Path(__file__).parent / "corpus"
TEST_KEY = b"k" * 32
# Fixture strings are split with {SPLIT} so no full token-shaped literal sits in the repository.
_SPLIT = "{SPLIT}"


@dataclass(frozen=True)
class PositiveCase:
    id: str
    kind: str
    text: str
    sensitive: tuple[str, ...]


def _join(value: str) -> str:
    return value.replace(_SPLIT, "")


def load_positives() -> list[PositiveCase]:
    cases: list[PositiveCase] = []
    for line in (CORPUS / "positives.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            raw = json.loads(line)
            cases.append(
                PositiveCase(
                    id=raw["id"],
                    kind=raw["kind"],
                    text=_join(raw["text"]),
                    sensitive=tuple(_join(s) for s in raw["sensitive"]),
                )
            )
    return cases


def load_negatives() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for line in (CORPUS / "negatives.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            raw = json.loads(line)
            out.append((raw["id"], _join(raw["text"])))
    return out


def make_redactor(profile: RedactionProfile | None = None) -> PipelineRedactor:
    return PipelineRedactor(HmacPseudonymiser(TEST_KEY), profile)


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "positive_case" in metafunc.fixturenames:
        cases = load_positives()
        metafunc.parametrize("positive_case", cases, ids=[c.id for c in cases])
    if "negative_text" in metafunc.fixturenames:
        negatives = load_negatives()
        metafunc.parametrize(
            "negative_text", [t for _, t in negatives], ids=[i for i, _ in negatives]
        )


@pytest.fixture(scope="session")
def redactor() -> PipelineRedactor:
    return make_redactor()


@pytest.fixture(scope="session")
def positives() -> list[PositiveCase]:
    return load_positives()
