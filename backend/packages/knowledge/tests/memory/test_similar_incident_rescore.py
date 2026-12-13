"""T169: the deterministic re-score of similar-incident retrieval (research R8, FR-015)."""

import uuid
from datetime import UTC, datetime, timedelta

from roottrail_domain.model import RootCauseCategory
from roottrail_knowledge.memory.similar_incident_retriever import MemoryCandidate, rescore

NOW = datetime(2026, 12, 13, tzinfo=UTC)


def _c(
    similarity: float,
    names: set[str],
    category: RootCauseCategory = RootCauseCategory.DEPLOY,
    days: int = 10,
    labels: dict[str, str] | None = None,
) -> MemoryCandidate:
    return MemoryCandidate(
        id=uuid.uuid4(),
        provenance="GRADED_INVESTIGATION",
        similarity=similarity,
        occurred_at=NOW - timedelta(days=days),
        alert_names=frozenset(names),
        labels=labels or {},
        category=category,
    )


def test_alert_overlap_and_recency_outweigh_a_small_cosine_lead() -> None:
    stranger = _c(0.95, {"DiskFull"}, RootCauseCategory.CAPACITY, days=900)
    match = _c(0.80, {"HighErrorRate"}, days=5, labels={"namespace": "shop"})

    ranked = rescore([stranger, match], ["HighErrorRate"], {"namespace": "shop"}, NOW, 3)

    assert [c for c, _, _ in ranked] == [match, stranger]
    _, _, features = ranked[0]
    assert features["alertNames"] == ["HighErrorRate"]
    assert features["labels"] == {"namespace": "shop"}
    assert features["category"] == "DEPLOY"


def test_keeps_the_limit_and_is_deterministic() -> None:
    candidates = [_c(0.5, {"A"}) for _ in range(5)]

    first = rescore(candidates, ["A"], {}, NOW, 3)
    second = rescore(list(reversed(candidates)), ["A"], {}, NOW, 3)

    assert len(first) == 3
    assert [c.id for c, _, _ in first] == [c.id for c, _, _ in second]
    assert rescore(candidates, ["A"], {}, NOW, 0) == []


def test_non_key_labels_are_ignored() -> None:
    [(_, _, features)] = rescore(
        [_c(0.9, {"A"}, labels={"pod": "web-1"})], ["A"], {"pod": "web-1"}, NOW, 1
    )
    assert features["labels"] == {}
