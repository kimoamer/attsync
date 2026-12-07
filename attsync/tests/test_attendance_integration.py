"""Contract tests for the AttSync side of Phase 02A (isolated, no Bench DB)."""
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from attsync import api


class TestClosedPeriod(TestCase):
    @patch("attsync.api.frappe")
    def test_delegates_to_hris_and_does_not_use_calendar_month(self, f):
        f.get_hooks.return_value = ["hris.guard"]
        api._require_open_period("EMP", "2026-11-23")
        f.get_attr.assert_called_once_with("hris.guard")
        f.get_attr.return_value.assert_called_once_with("EMP", "2026-11-23")
        f.db.get_value.assert_not_called()

    @patch("attsync.api.frappe")
    def test_mixed_version_hris_fails_closed(self, f):
        f.get_hooks.return_value = []
        f.get_installed_apps.return_value = ["frappe", "hris", "attsync"]
        f.throw.side_effect = ValueError
        with self.assertRaises(ValueError):
            api._require_open_period("EMP", "2026-11-23")
        f.db.get_value.assert_not_called()

    @patch("attsync.api.frappe")
    def test_standalone_uses_native_salary_coverage(self, f):
        f.get_hooks.return_value = []
        f.get_installed_apps.return_value = ["frappe", "hrms", "attsync"]
        f.db.exists.return_value = True
        f.db.get_value.return_value = "SAL-1"
        f.throw.side_effect = ValueError
        with self.assertRaises(ValueError):
            api._require_open_period("EMP", "2026-11-23")
        f.db.get_value.assert_called_once_with("Salary Slip", {
            "employee": "EMP", "docstatus": 1,
            "start_date": ["<=", "2026-11-23"],
            "end_date": [">=", "2026-11-23"],
        }, "name")

    @patch("attsync.api.frappe")
    def test_site_without_payroll_can_sync(self, f):
        f.get_hooks.return_value = []
        f.get_installed_apps.return_value = ["frappe", "attsync"]
        f.db.exists.return_value = False
        api._require_open_period("EMP", "2026-11-23")
        f.db.get_value.assert_not_called()
        f.throw.assert_not_called()


class TestUpdateIntegration(TestCase):
    def setUp(self):
        self.record = {"employeeNo": "100", "workDate": "2026-11-23",
                       "recordId": "R1", "clockIn": "2026-11-23 08:00:00",
                       "clockOut": "2026-11-23 16:00:00", "overtimeMinutes": 0}
        self.doc = MagicMock(name="attendance")
        self.doc.name = "ATT-1"
        self.doc.status = "Present"
        self.doc.docstatus = 1
        self.doc.meta.has_field.return_value = True
        fields = {"atsync_record_id": "R1", "shift": "DAY", "leave_application": None}
        self.doc.get.side_effect = fields.get
        self.doc.set.side_effect = lambda field, value: fields.__setitem__(field, value)

    @patch("attsync.api._get_employee_by_number", return_value="EMP")
    @patch("attsync.api._get_shift_type", return_value=None)
    @patch("attsync.api._derive_status", return_value="Present")
    @patch("attsync.api._require_open_period")
    @patch("attsync.api._run_attendance_integrations")
    @patch("attsync.api.frappe")
    def test_update_reuses_hooks_and_preserves_explicit_zero(self, f, integrate, period,
                                                            status, shift, employee):
        f.db.get_value.return_value = SimpleNamespace(name="EMP", company="A", attendance_device_id="100")
        f.db.get_values.return_value = ["ATT-1"]
        f.get_doc.return_value = self.doc
        f.get_hooks.return_value = []
        f.get_installed_apps.return_value = ["frappe", "attsync"]
        f._dict.side_effect = lambda data: data
        order = []
        period.side_effect = lambda *a: order.append("guard")
        integrate.side_effect = lambda doc, context, event: order.append(event)
        self.doc.save.side_effect = lambda: order.append("save")
        result = api._create_or_update_attendance(self.record)
        self.assertEqual(result["status"], "updated")
        self.assertEqual(order, ["guard", "before_update", "save", "after_update"])
        f.get_doc.assert_called_once_with("Attendance", "ATT-1", for_update=True)
        self.doc.set.assert_any_call("shift", "DAY")
        self.doc.set.assert_any_call("overtime_in_minutes", 0)
        self.doc.set.assert_any_call("exception", None)
        self.doc.submit.assert_not_called()

    @patch("attsync.api._get_employee_by_number", return_value="EMP")
    @patch("attsync.api._get_shift_type", return_value="DAY")
    @patch("attsync.api._require_open_period", side_effect=ValueError("closed"))
    @patch("attsync.api._run_attendance_integrations")
    @patch("attsync.api.frappe")
    def test_closed_period_has_no_mutation(self, f, integrate, period, shift, employee):
        f.db.get_value.return_value = SimpleNamespace(name="EMP", company="A", attendance_device_id="100")
        f.db.get_values.return_value = ["ATT-1"]
        f.get_doc.return_value = self.doc
        f.get_hooks.return_value = []
        f.get_installed_apps.return_value = ["frappe", "attsync"]
        with self.assertRaisesRegex(ValueError, "closed"):
            api._create_or_update_attendance(self.record)
        self.doc.set.assert_not_called()
        self.doc.save.assert_not_called()
        integrate.assert_not_called()

    def test_overtime_zero_is_not_replaced_by_legacy_alias(self):
        self.assertEqual(api._get_overtime_minutes({"overtimeMinutes": 0, "overtime_minutes": 45}), 0)
        self.assertEqual(api._get_overtime_minutes({"overtimeMinutes": None, "overtime_minutes": 0}), 0)
        self.assertIsNone(api._get_overtime_minutes({}))
