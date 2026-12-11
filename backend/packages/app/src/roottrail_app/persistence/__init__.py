"""SQLAlchemy implementations of the domain, pipeline and delivery ports (role `roottrail_app`).

Used by the composition root (`roottrail_app.wiring`, worker) and, for re-delivery requests, by
`roottrail-api`. Writes to `trace_step`, `evidence_item` and `audit_event` go through
`roottrail_safety.trace` only (R21 contract 4).
"""
