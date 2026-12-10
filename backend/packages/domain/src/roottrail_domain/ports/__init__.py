"""Domain ports (`typing.Protocol`) and their no-op / role-only defaults.

`investigation`, `knowledge` and `delivery` meet only through these ports; `roottrail_app.wiring`
binds the implementations (research R21).
"""

from roottrail_domain.ports.access import RoleOnlyServiceAccessPolicy, ServiceAccessPolicy
from roottrail_domain.ports.acknowledgement import (
    AcknowledgementRecorder,
    NoOpAcknowledgementRecorder,
    SilenceSource,
)
from roottrail_domain.ports.delivery import RcaPublisher
from roottrail_domain.ports.grading import GradeRecorder, ShadowAccuracySource
from roottrail_domain.ports.memory import (
    InvestigationOutcomeSink,
    NoOpInvestigationOutcomeSink,
    NoOpSimilarIncidentFinder,
    SimilarIncidentFinder,
)
from roottrail_domain.ports.repositories import (
    AlertRepository,
    InvestigationRepository,
    ServiceCatalog,
)

__all__ = [
    "AcknowledgementRecorder",
    "AlertRepository",
    "GradeRecorder",
    "InvestigationOutcomeSink",
    "InvestigationRepository",
    "NoOpAcknowledgementRecorder",
    "NoOpInvestigationOutcomeSink",
    "NoOpSimilarIncidentFinder",
    "RcaPublisher",
    "RoleOnlyServiceAccessPolicy",
    "ServiceAccessPolicy",
    "ServiceCatalog",
    "ShadowAccuracySource",
    "SilenceSource",
    "SimilarIncidentFinder",
]
