"""Translate a loaded scheduling snapshot into a solver-ready problem."""

from app.domain.enums import OperationStatus
from app.domain.scheduling import (
    SchedulingPolicy,
    SchedulingProblem,
    SchedulingSnapshot,
)


def build_problem(
    snapshot: SchedulingSnapshot,
    policy: SchedulingPolicy,
) -> SchedulingProblem:
    """Build the pure problem description in relative minutes.

    Calendar blackouts are intentionally empty until the Phase 3 resource
    calendar constraint is implemented; the snapshot still carries shifts and
    holidays so that adapter can consume them.
    """
    active_resources = tuple(
        resource for resource in snapshot.resources if resource.is_active
    )
    operations = tuple(
        operation
        for operation in snapshot.operations
        if operation.status is not OperationStatus.DONE
    )
    operation_ids = {operation.id for operation in operations}

    precedence = tuple(
        dependency
        for dependency in snapshot.dependencies
        if dependency.upstream_op_id in operation_ids
        and dependency.downstream_op_id in operation_ids
    )

    materials_by_id = {material.id: material for material in snapshot.materials}
    material_ready_minutes: dict[str, int] = {}
    for requirement in snapshot.operation_materials:
        if requirement.operation_id not in operation_ids:
            continue
        material = materials_by_id.get(requirement.material_id)
        if material is None:
            continue
        current = material_ready_minutes.get(requirement.operation_id, 0)
        material_ready_minutes[requirement.operation_id] = max(
            current, material.available_date_minutes
        )

    return SchedulingProblem(
        operations=operations,
        resources=active_resources,
        precedence=precedence,
        material_ready_minutes=material_ready_minutes,
        resource_blackouts={},
        horizon_minutes=policy.horizon_days * 1440,
    )
