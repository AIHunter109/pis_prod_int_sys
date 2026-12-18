"""Unit tests for the opt-in due-date/tardiness objective in APSEngine.

The default (no deadlines) behaviour must stay makespan-only — the
golden-schedule regression covers that end to end; these tests pin the
objective switch itself at engine level.
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from classes.APSEngine import APSEngine
from classes.ProcessNode import ProcessNode
from classes.ResourceNode import ResourceNode


def _competing_work_orders():
    """Two 60-minute operations of different work orders on one machine."""
    resource = ResourceNode("MCH-1", "Machine")
    op_a = ProcessNode("op_a", 60, job_id="WO-A")
    op_b = ProcessNode("op_b", 60, job_id="WO-B")
    op_a.add_compatible_resource(resource)
    op_b.add_compatible_resource(resource)
    return [op_a, op_b], [resource]


def test_deadline_reorders_competing_work_orders():
    """WO-A (due minute 30) must beat WO-B (due minute 2000) on shared capacity.

    Makespan is 120 either way, but A-first totals 30 tardy minutes vs 90
    A-second — the objective must prefer it deterministically.
    """
    ops, resources = _competing_work_orders()
    engine = APSEngine(horizon_days=1)

    status = engine.build_and_solve(ops, resources, work_order_deadlines={"WO-A": 30, "WO-B": 2000})

    assert status == "SUCCESS"
    by_id = {op.id: op for op in ops}
    # The urgent work order completes within its deadline (or as early as possible).
    assert by_id["op_a"].optimized_end == 60
    # The other one yields the machine until A is done.
    assert by_id["op_b"].optimized_start == 60


def test_no_deadlines_keeps_makespan_objective():
    """Without deadlines the legacy objective applies (order is a free choice)."""
    ops, resources = _competing_work_orders()
    engine = APSEngine(horizon_days=1)

    status = engine.build_and_solve(ops, resources)

    assert status == "SUCCESS"
    assert max(op.optimized_end for op in ops) == 120
    # One machine, two 60-minute ops: they cannot overlap.
    assert min(op.optimized_end for op in ops) == 60


def test_work_orders_without_deadline_entry_stay_unconstrained():
    """Only listed work orders contribute tardiness terms."""
    ops, resources = _competing_work_orders()
    engine = APSEngine(horizon_days=1)

    status = engine.build_and_solve(ops, resources, work_order_deadlines={"WO-A": 30})

    assert status == "SUCCESS"
    by_id = {op.id: op for op in ops}
    assert by_id["op_a"].optimized_end == 60  # urgent one still first


def test_past_due_deadline_remains_feasible():
    """A deadline already past at planning start (negative minutes) is handled."""
    ops, resources = _competing_work_orders()
    engine = APSEngine(horizon_days=1)

    status = engine.build_and_solve(ops, resources, work_order_deadlines={"WO-A": -100})

    assert status == "SUCCESS"
    assert max(op.optimized_end for op in ops) == 120


if __name__ == "__main__":
    import unittest

    unittest.main()