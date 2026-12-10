"""T018: port defaults satisfy their protocols and behave as documented."""

import uuid
from datetime import UTC, datetime

from roottrail_domain.model import (
    Caller,
    HumanActionSource,
    InvestigationEnded,
    InvestigationStatus,
    Role,
    SimilarIncidentQuery,
)
from roottrail_domain.ports import (
    AcknowledgementRecorder,
    InvestigationOutcomeSink,
    NoOpAcknowledgementRecorder,
    NoOpInvestigationOutcomeSink,
    NoOpSimilarIncidentFinder,
    RoleOnlyServiceAccessPolicy,
    ServiceAccessPolicy,
    SimilarIncidentFinder,
)

AT = datetime(2026, 12, 10, tzinfo=UTC)


async def test_no_op_similar_incident_finder() -> None:
    finder: SimilarIncidentFinder = NoOpSimilarIncidentFinder()
    query = SimilarIncidentQuery(investigation_id=uuid.uuid4(), service_id=uuid.uuid4())
    assert list(await finder.find(query, 5)) == []


async def test_no_op_acknowledgement_recorder() -> None:
    recorder: AcknowledgementRecorder = NoOpAcknowledgementRecorder()
    recorded = await recorder.record(uuid.uuid4(), HumanActionSource.ROOTTRAIL_ACTION, "u", AT)
    assert recorded is False


async def test_no_op_outcome_sink() -> None:
    sink: InvestigationOutcomeSink = NoOpInvestigationOutcomeSink()
    ended = InvestigationEnded(
        investigation_id=uuid.uuid4(),
        service_id=uuid.uuid4(),
        status=InvestigationStatus.FAILED,
        ended_at=AT,
    )
    await sink.investigation_ended(ended)


async def test_role_only_access_policy() -> None:
    policy: ServiceAccessPolicy = RoleOnlyServiceAccessPolicy()
    sid = uuid.uuid4()
    viewer = Caller(subject="v", roles=frozenset({Role.VIEWER}))
    operator = Caller(subject="o", roles=frozenset({Role.OPERATOR}))
    auditor = Caller(subject="a", roles=frozenset({Role.AUDITOR}))
    nobody = Caller(subject="n")
    groups = frozenset({"team-a"})

    assert (await policy.visible_services(viewer)).contains(sid)
    assert (await policy.visible_services(auditor)).contains(sid)
    assert not (await policy.visible_services(nobody)).contains(sid)
    assert policy.may_grade(viewer, groups)
    assert policy.may_grade(operator, groups)
    assert not policy.may_grade(auditor, groups)
    assert not policy.may_configure(viewer, groups)
    assert policy.may_configure(operator, groups)
