"""Snapshot loading helper for the scheduling use case."""

from app.domain.errors import ValidationError
from app.domain.scheduling import SchedulingPolicy, SchedulingSnapshot

from .ports import ScheduleDataPort


def load_snapshot(
    data_port: ScheduleDataPort,
    run_id: int,
    policy: SchedulingPolicy,
) -> SchedulingSnapshot:
    """Load a snapshot and verify it belongs to the requested run."""
    snapshot = data_port.load(run_id, policy)
    if snapshot.run_id != run_id:
        raise ValidationError(
            f"Data port returned snapshot for run {snapshot.run_id}, expected {run_id}."
        )
    return snapshot
