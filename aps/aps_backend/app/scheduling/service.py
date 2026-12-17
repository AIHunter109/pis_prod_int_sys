"""Scheduling use case orchestration."""

import logging
from datetime import datetime

from app.domain.enums import SolverStatus
from app.domain.errors import DomainError, InfeasibleSchedule
from app.domain.scheduling import Schedule, SchedulingPolicy, SolveResult

from .loader import load_snapshot
from .ports import RunLogPort, ScheduleDataPort, ScheduleStorePort, SolverPort
from .problem_builder import build_problem

logger = logging.getLogger(__name__)

_SOLVABLE_STATUSES = frozenset({SolverStatus.OPTIMAL, SolverStatus.FEASIBLE})


class SchedulingService:
    """Orchestrates load -> build problem -> solve -> persist.

    The service owns no database or solver details; adapters provide those.
    """

    def __init__(
        self,
        data_port: ScheduleDataPort,
        solver_port: SolverPort,
        store_port: ScheduleStorePort,
        run_log_port: RunLogPort,
    ):
        self.data_port = data_port
        self.solver_port = solver_port
        self.store_port = store_port
        self.run_log_port = run_log_port

    def run(
        self,
        run_id: int | None = None,
        policy: SchedulingPolicy | None = None,
    ) -> Schedule:
        """Execute one scheduling run and return the persistable schedule."""
        policy = policy or SchedulingPolicy()

        if run_id is None:
            run_id = self.run_log_port.start(
                "Optimization workflow initiated by the scheduling service."
            )

        try:
            snapshot = load_snapshot(self.data_port, run_id, policy)
            problem = build_problem(snapshot, policy)
            result = self.solver_port.solve(problem, policy)
            schedule = self._schedule_from_result(run_id, result)
            self.store_port.persist(run_id, schedule)
            self.run_log_port.finish(
                run_id,
                f"Scheduled {len(schedule.assignments)} operations "
                f"with makespan {schedule.makespan_minutes} minutes.",
            )
            return schedule
        except DomainError as exc:
            logger.error("Scheduling run %s failed: %s", run_id, exc)
            self.run_log_port.fail(run_id, str(exc))
            raise

    @staticmethod
    def _schedule_from_result(run_id: int, result: SolveResult) -> Schedule:
        if result.status not in _SOLVABLE_STATUSES:
            raise InfeasibleSchedule(
                f"Solver returned status {result.status.value}; no schedule produced."
            )

        assignments = tuple(result.assignments)
        makespan = max(
            (assignment.end_minute for assignment in assignments),
            default=0,
        )
        return Schedule(
            run_id=run_id,
            assignments=assignments,
            makespan_minutes=makespan,
            planning_start=datetime.now(),
            solver_status=result.status,
        )


__all__ = ["SchedulingService"]
