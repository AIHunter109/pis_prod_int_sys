# tests/test_schedule_creator.py
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

# Force path resolution base to the project root directory
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# Import the run module targeting its real file location inside classes/
from classes.ScheduleCreator import run as schedule_creator_run


class TestScheduleCreatorPipeline(unittest.TestCase):

    def setUp(self):
        """Initializes reusable mock patches for clean, isolated test states."""
        self.mock_config_patch = patch('classes.ScheduleCreator.DatabaseConfig')
        self.mock_conn_patch = patch('classes.ScheduleCreator.ConnectionManager')
        self.mock_repo_patch = patch('classes.ScheduleCreator.Repository')
        
        self.mock_config_patch.start()
        self.mock_conn_patch.start()
        self.mock_repo_class = self.mock_repo_patch.start()
        
    def tearDown(self):
        """Clean up active mock patches after each test execution."""
        patch.stopall()

    def _configure_mock_repository(self, resources=None, materials=None, operations=None, dependencies=None, material_reqs=None, shifts=None, holidays=None, work_orders=None, shift_calendar=None, shift_breaks=None):
        """Helper to inject isolated data tables into the repository factory."""
        repo_instances = {}
        
        def mock_repo_side_effect(table_name, connection_manager=None):
            mock_repo = MagicMock()
            mock_repo.table_name = table_name
            
            mapping = {
                "resources": resources or [],
                "materials": materials or [],
                "operations": operations or [],
                "operation_dependencies": dependencies or [],
                "operation_materials": material_reqs or [],
                "factory_shifts": shifts or [],
                "factory_holidays": holidays or [],
                "scheduled_tasks": [], # Support decoupled tables
                "work_orders": work_orders or [],
                "scheduling_runs": [],  # Support logging runs
                "shift_calendar": shift_calendar or [],
                "shift_breaks": shift_breaks or [],
            }
            mock_repo.fetch_all.return_value = mapping.get(table_name, [])
            repo_instances[table_name] = mock_repo
            return mock_repo

        self.mock_repo_class.side_effect = mock_repo_side_effect
        return repo_instances


    # =====================================================================
    # TEST CASE 1: SEQUENTIAL ERPNEXT GRAPH CONSTRAINTS
    # =====================================================================
    def test_erpnext_sequential_dependency_execution(self):
        """Verifies that subsequent tasks execute only after their upstream parents finish."""
        mock_resources = [
            {"id": "Cutting Station Alpha", "name": "CNC Cutting Station Alpha", "resource_type": "Machine", "is_active": True}
        ]
        mock_operations = [
            {"id": "row_hash_op101", "work_order_id": "MFG-WO-2026-00001", "sequence_number": 1, "duration_minutes": 45, "assigned_resource_id": "Cutting Station Alpha", "status": "Pending"},
            {"id": "row_hash_op102", "work_order_id": "MFG-WO-2026-00001", "sequence_number": 2, "duration_minutes": 30, "assigned_resource_id": "Cutting Station Alpha", "status": "Pending"}
        ]
        mock_dependencies = [
            {"upstream_op_id": "row_hash_op101", "downstream_op_id": "row_hash_op102"}
        ]

        self._configure_mock_repository(resources=mock_resources, operations=mock_operations, dependencies=mock_dependencies)
        summary = schedule_creator_run()

        # Op 102 must start precisely at minute 45 when Op 101 finishes
        self.assertEqual(summary["row_hash_op101"]["start_minute"], 0)
        self.assertEqual(summary["row_hash_op101"]["end_minute"], 45)
        self.assertEqual(summary["row_hash_op102"]["start_minute"], 45)


    # =====================================================================
    # TEST CASE 2: ERPNEXT MATERIAL CONSTRAINT ENFORCEMENT
    # =====================================================================
    def test_erpnext_material_availability_hold(self):
        """Verifies that an operation is held back if its raw materials arrive late."""
        mock_resources = [
            {"id": "Assembly Line Beta", "name": "Manual Assembly Line Beta", "resource_type": "Machine", "is_active": True}
        ]
        mock_operations = [
            {"id": "row_hash_op103", "work_order_id": "MFG-WO-2026-00001", "sequence_number": 1, "duration_minutes": 60, "assigned_resource_id": "Assembly Line Beta", "status": "Pending"}
        ]
        mock_materials = [
            {"id": "COMP-CTRL-BOARD-V2", "name": "Control Board Assembly V2", "quantity_available": 0.0, "available_date_minutes": 120}
        ]
        mock_material_reqs = [
            {"operation_id": "row_hash_op103", "material_id": "COMP-CTRL-BOARD-V2", "quantity_required": 1.0}
        ]

        self._configure_mock_repository(
            resources=mock_resources, 
            operations=mock_operations, 
            materials=mock_materials, 
            material_reqs=mock_material_reqs
        )
        summary = schedule_creator_run()

        # Task must wait until minute 120 for material delivery
        self.assertEqual(summary["row_hash_op103"]["start_minute"], 120)


    # =====================================================================
    # TEST CASE 3: WRITEBACK DATA STRUCTURE & STATUS VERIFICATION
    # =====================================================================
    def test_database_writeback_payload_structure(self):
        """Verifies that results are stored in scheduled_tasks and parent work_orders are marked scheduled."""
        mock_resources = [{"id": "Cutting Station Alpha", "resource_type": "Machine", "is_active": True}]
        mock_operations = [{"id": "row_hash_op101", "work_order_id": "MFG-WO-2026-00001", "sequence_number": 1, "duration_minutes": 45, "assigned_resource_id": "Cutting Station Alpha", "status": "Pending"}]

        repos = self._configure_mock_repository(resources=mock_resources, operations=mock_operations)
        schedule_creator_run()

        # 1. Assert snapshots were successfully saved to 'scheduled_tasks' instead of operations
        tasks_repo_mock = repos["scheduled_tasks"]
        tasks_repo_mock.batch_add.assert_called_once()

        # Extract snapshot records passed to scheduled_tasks
        called_args, called_kwargs = tasks_repo_mock.batch_add.call_args
        passed_batch = called_args[0] if called_args else called_kwargs.get("data_list", called_kwargs.get("records", []))

        for record in passed_batch:
            self.assertEqual(record["operation_id"], "row_hash_op101")
            self.assertIn("optimized_start_minute", record)
            self.assertIn("optimized_end_minute", record)
            self.assertIn("scheduled_start_time", record)
            self.assertIn("scheduled_end_time", record)

        # 2. Assert parent work orders were updated to "Scheduled" status
        wo_repo_mock = repos["work_orders"]
        wo_repo_mock.batch_update.assert_called_once()

        wo_args, wo_kwargs = wo_repo_mock.batch_update.call_args
        wo_batch = wo_args[0] if wo_args else wo_kwargs.get("updates", wo_kwargs.get("records", []))

        for wo_record in wo_batch:
            self.assertEqual(wo_record["id"], "MFG-WO-2026-00001")
            self.assertEqual(wo_record["status"], "Scheduled")


    # =====================================================================
    # TEST CASE 4: SCHEDULING RUN TRACKING LOG ENTRY
    # =====================================================================
    def test_scheduling_run_initialization_log(self):
        """Verifies that the engine logs the workflow run execution with valid tracking statuses."""
        mock_resources = [{"id": "Cutting Station Alpha", "resource_type": "Machine", "is_active": True}]
        mock_operations = [{"id": "row_hash_op101", "work_order_id": "MFG-WO-2026-00001", "sequence_number": 1, "duration_minutes": 45, "assigned_resource_id": "Cutting Station Alpha", "status": "Pending"}]

        repos = self._configure_mock_repository(resources=mock_resources, operations=mock_operations)
        schedule_creator_run()

        # Assert that scheduling track entry was created
        runs_repo_mock = repos["scheduling_runs"]
        runs_repo_mock.add.assert_called_once()

        called_args, called_kwargs = runs_repo_mock.add.call_args
        log_payload = called_args[0] if called_args else called_kwargs.get("data", called_kwargs)

        # Confirm the payload supports the runtime lifecycle states
        self.assertIn(log_payload["run_status"], ["Success", "Running"])


    # =====================================================================
    # TEST CASE 5: UNASSIGNED / INVALID RESOURCE ASSIGNMENTS FAIL LOUDLY
    # =====================================================================
    def test_operation_without_resource_assignment_fails_run(self):
        """An operation with NULL assigned_resource_id must not be solved.

        Regression guard: such an operation joins no NoOverlap set, so the
        solver used to place it freely and report success for a plan that is
        infeasible on the shop floor.
        """
        mock_resources = [{"id": "Cutting Station Alpha", "resource_type": "Machine", "is_active": True}]
        mock_operations = [
            {"id": "row_hash_op101", "work_order_id": "MFG-WO-2026-00001", "sequence_number": 1, "duration_minutes": 45, "assigned_resource_id": None, "status": "Pending"}
        ]

        repos = self._configure_mock_repository(resources=mock_resources, operations=mock_operations)

        with self.assertRaises(ValueError) as ctx:
            schedule_creator_run()

        self.assertIn("row_hash_op101", str(ctx.exception))
        self.assertIn("assigned_resource_id", str(ctx.exception))
        # Nothing may be written back for a rejected graph.
        repos["scheduled_tasks"].batch_add.assert_not_called()

    def test_operation_with_unknown_resource_fails_run(self):
        """An assignment pointing at a nonexistent resource fails the run."""
        mock_resources = [{"id": "Cutting Station Alpha", "resource_type": "Machine", "is_active": True}]
        mock_operations = [
            {"id": "row_hash_op101", "work_order_id": "MFG-WO-2026-00001", "sequence_number": 1, "duration_minutes": 45, "assigned_resource_id": "Ghost Station", "status": "Pending"}
        ]

        repos = self._configure_mock_repository(resources=mock_resources, operations=mock_operations)

        with self.assertRaises(ValueError) as ctx:
            schedule_creator_run()

        self.assertIn("row_hash_op101", str(ctx.exception))
        self.assertIn("Ghost Station", str(ctx.exception))
        repos["scheduled_tasks"].batch_add.assert_not_called()

    def test_operation_with_inactive_resource_fails_run(self):
        """An assignment pointing at an inactive resource fails the run."""
        mock_resources = [{"id": "Retired Station", "resource_type": "Machine", "is_active": False}]
        mock_operations = [
            {"id": "row_hash_op101", "work_order_id": "MFG-WO-2026-00001", "sequence_number": 1, "duration_minutes": 45, "assigned_resource_id": "Retired Station", "status": "Pending"}
        ]

        repos = self._configure_mock_repository(resources=mock_resources, operations=mock_operations)

        with self.assertRaises(ValueError) as ctx:
            schedule_creator_run()

        self.assertIn("Retired Station", str(ctx.exception))
        repos["scheduled_tasks"].batch_add.assert_not_called()


    # =====================================================================
    # TEST CASE 6: FACTORY CALENDAR POLICY (OPT-IN)
    # =====================================================================
    def _calendar_fixtures(self):
        """Mon-Fri 08:00-17:00 shift on one machine; one 60-minute operation."""
        from datetime import time as dtime

        mock_resources = [{"id": "Shifted Machine", "resource_type": "Machine", "is_active": True}]
        mock_operations = [
            {"id": "op_cal_1", "work_order_id": "WO-CAL-001", "sequence_number": 1, "duration_minutes": 60, "assigned_resource_id": "Shifted Machine", "status": "Pending"}
        ]
        mock_shifts = [
            {
                "resource_id": "Shifted Machine",
                "day_of_week": day,
                "start_time": dtime(8),
                "end_time": dtime(17),
            }
            for day in range(1, 6)  # Monday..Friday
        ]
        return mock_resources, mock_operations, mock_shifts

    def test_default_policy_schedules_over_weekends_247(self):
        """With INCLUDE_CALENDARS unset, shift rows must be ignored (legacy 24/7)."""
        # Saturday anchor: under a calendar policy the work would wait for Monday.
        saturday = datetime(2026, 12, 26)
        mock_resources, mock_operations, mock_shifts = self._calendar_fixtures()
        self._configure_mock_repository(
            resources=mock_resources, operations=mock_operations, shifts=mock_shifts
        )

        summary = schedule_creator_run(planning_start=saturday)

        self.assertEqual(summary["op_cal_1"]["start_minute"], 0)

    def test_calendar_policy_defers_work_to_next_shift_window(self):
        """With INCLUDE_CALENDARS=true, work cannot span non-working time."""
        from app.config import Settings

        saturday = datetime(2026, 12, 26)
        mock_resources, mock_operations, mock_shifts = self._calendar_fixtures()
        self._configure_mock_repository(
            resources=mock_resources, operations=mock_operations, shifts=mock_shifts
        )

        with patch("classes.ScheduleCreator.get_settings",
                   return_value=Settings(include_calendars=True)):
            summary = schedule_creator_run(planning_start=saturday)

        # Saturday 00:00 + first working window (Monday 08:00) = 2*1440 + 480.
        self.assertEqual(summary["op_cal_1"]["start_minute"], 2 * 1440 + 480)
        self.assertEqual(summary["op_cal_1"]["end_minute"], 2 * 1440 + 540)

    def test_calendar_policy_holiday_blocks_shift_day(self):
        """A holiday on the next working day pushes work a full day further."""
        from datetime import date

        from app.config import Settings

        saturday = datetime(2026, 12, 26)
        mock_resources, mock_operations, mock_shifts = self._calendar_fixtures()
        mock_holidays = [{"holiday_date": date(2026, 12, 28)}]  # Monday closure

        self._configure_mock_repository(
            resources=mock_resources,
            operations=mock_operations,
            shifts=mock_shifts,
            holidays=mock_holidays,
        )

        with patch("classes.ScheduleCreator.get_settings",
                   return_value=Settings(include_calendars=True)):
            summary = schedule_creator_run(planning_start=saturday)

        # Monday closed -> first window is Tuesday 08:00 = 3*1440 + 480.
        self.assertEqual(summary["op_cal_1"]["start_minute"], 3 * 1440 + 480)


    # =====================================================================
    # TEST CASE 7: WORK-ORDER DUE-DATE POLICY (OPT-IN)
    # =====================================================================
    def test_due_date_policy_prioritises_urgent_work_order(self):
        """With INCLUDE_DUE_DATES=true, tight deadlines reorder shared capacity."""
        from app.config import Settings

        planning_start = datetime(2026, 12, 21, 0, 0)
        mock_resources = [{"id": "Shared Machine", "resource_type": "Machine", "is_active": True}]
        mock_operations = [
            {"id": "op_due_a", "work_order_id": "WO-URGENT", "sequence_number": 1, "duration_minutes": 60, "assigned_resource_id": "Shared Machine", "status": "Pending"},
            {"id": "op_due_b", "work_order_id": "WO-RELAXED", "sequence_number": 1, "duration_minutes": 60, "assigned_resource_id": "Shared Machine", "status": "Pending"},
        ]
        mock_work_orders = [
            {"id": "WO-URGENT", "due_date": planning_start + timedelta(minutes=30)},
            {"id": "WO-RELAXED", "due_date": planning_start + timedelta(minutes=2000)},
        ]
        self._configure_mock_repository(
            resources=mock_resources, operations=mock_operations, work_orders=mock_work_orders
        )

        with patch("classes.ScheduleCreator.get_settings",
                   return_value=Settings(include_due_dates=True)):
            summary = schedule_creator_run(planning_start=planning_start)

        # Urgent work order (due in 30 min) must occupy the machine first.
        self.assertEqual(summary["op_due_a"]["end_minute"], 60)
        self.assertEqual(summary["op_due_b"]["start_minute"], 60)


    def test_calendar_policy_uses_shared_factory_calendar(self):
        """The canonical factory.shift_calendar path is preferred when rows exist."""
        from app.config import Settings

        saturday = datetime(2026, 12, 26)
        mock_resources = [{"id": "Shifted Machine", "resource_type": "Machine", "is_active": True}]
        mock_operations = [
            {"id": "op_cal_1", "work_order_id": "WO-CAL-001", "sequence_number": 1,
             "duration_minutes": 60, "assigned_resource_id": "Shifted Machine",
             "status": "Pending"}
        ]
        from datetime import time as dtime
        calendar_rows = [{
            "shift_id": "A", "name": "Shift A", "days_of_week": [1, 2, 3, 4, 5],
            "start_time": dtime(8), "end_time": dtime(17), "active": True,
        }]
        self._configure_mock_repository(
            resources=mock_resources,
            operations=mock_operations,
            shift_calendar=calendar_rows,
        )

        with patch("classes.ScheduleCreator.get_settings",
                   return_value=Settings(include_calendars=True)):
            summary = schedule_creator_run(planning_start=saturday)

        # Saturday 00:00 -> first working window Monday 08:00.
        self.assertEqual(summary["op_cal_1"]["start_minute"], 2 * 1440 + 480)
        self.assertEqual(summary["op_cal_1"]["end_minute"], 2 * 1440 + 540)

if __name__ == "__main__":
    unittest.main()