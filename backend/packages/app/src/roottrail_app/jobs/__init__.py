"""One-shot commands run as `roottrail-worker job <name>`.

`migrate` (Helm migration Job), `onboard` (local/test only: onboard a service from a file) and
`content-audit` (content-audit CronJob), and for dev, test and
operator use `retention`, `kpi-snapshot` and `assist-waiver-expiry`, register a `Job` in `JOBS` in
the tasks that implement them (T025, T186a, ...).
"""

from collections.abc import Mapping

from roottrail_app.jobs.assist_waiver_expiry import ASSIST_WAIVER_EXPIRY_JOB
from roottrail_app.jobs.base import Job
from roottrail_app.jobs.content_audit import CONTENT_AUDIT_JOB
from roottrail_app.jobs.kpi_snapshot import KPI_SNAPSHOT_JOB
from roottrail_app.jobs.memory_promotion import MEMORY_PROMOTION_JOB
from roottrail_app.jobs.migrate import MIGRATE_JOB
from roottrail_app.jobs.onboard import ONBOARD_JOB
from roottrail_app.jobs.reembed import REEMBED_JOB
from roottrail_app.jobs.retention import RETENTION_JOB

__all__ = ["JOBS", "Job"]

JOBS: Mapping[str, Job] = {
    job.name: job
    for job in (
        MIGRATE_JOB,
        ONBOARD_JOB,
        KPI_SNAPSHOT_JOB,
        ASSIST_WAIVER_EXPIRY_JOB,
        MEMORY_PROMOTION_JOB,
        REEMBED_JOB,
        CONTENT_AUDIT_JOB,
        RETENTION_JOB,
    )
}
