"""Pure persistence projections for a completed schedule."""

from datetime import timedelta

from app.domain.enums import OperationStatus, WorkOrderStatus
from app.domain.scheduling import Schedule


def scheduled_task_rows(schedule: Schedule) -> list[dict]:
    """Rows for the `scheduled_tasks` snapshot table."""
    rows = []
    for assignment in schedule.assignments:
        rows.append(
            {
                "run_id": schedule.run_id,
                "operation_id": assignment.operation_id,
                "optimized_start_minute": assignment.start_minute,
                "optimized_end_minute": assignment.end_minute,
                "scheduled_start_time": schedule.planning_start
                + timedelta(minutes=assignment.start_minute),
                "scheduled_end_time": schedule.planning_start
                + timedelta(minutes=assignment.end_minute),
            }
        )
    return rows


def operation_status_updates(schedule: Schedule) -> list[dict]:
    """Operation status rows for scheduled allocations."""
    return [
        {
            "id": assignment.operation_id,
            "status": OperationStatus.SCHEDULED.value,
        }
        for assignment in schedule.assignments
    ]


def work_order_status_updates(schedule: Schedule) -> list[dict]:
    """Deduplicated work-order status rows for scheduled allocations."""
    work_order_ids = {
        assignment.work_order_id
        for assignment in schedule.assignments
        if assignment.work_order_id
    }
    return [
        {"id": work_order_id, "status": WorkOrderStatus.SCHEDULED.value}
        for work_order_id in sorted(work_order_ids)
    ]
