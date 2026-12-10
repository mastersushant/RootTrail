"""The trace phase in force for the current task (set by the pipeline around each phase)."""

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar

from roottrail_domain.model import TracePhase

__all__ = ["current_phase", "phase_scope"]

_PHASE: ContextVar[TracePhase] = ContextVar("roottrail_trace_phase", default=TracePhase.GATHER)


def current_phase() -> TracePhase:
    return _PHASE.get()


@contextmanager
def phase_scope(phase: TracePhase) -> Generator[None]:
    token = _PHASE.set(phase)
    try:
        yield
    finally:
        _PHASE.reset(token)
