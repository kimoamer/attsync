"""Verify the source-normalizer boundary, without a live Frappe database."""
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch
from attsync import api


class TestSourceNormalizer(TestCase):
    @patch("attsync.api.frappe")
    def test_calls_the_single_registered_owner(self, f):
        f.get_hooks.return_value = ["hris.normalize"]
        f.get_attr.return_value.return_value = {"base_status": "Present"}
        record = {"employeeNo": "100"}
        self.assertEqual(api._normalize_source("EMP", "2026-11-23", "DAY", record),
                         {"base_status": "Present"})
        f.get_attr.return_value.assert_called_once_with("EMP", "2026-11-23", "DAY", record)

    @patch("attsync.api.frappe")
    def test_older_hris_cannot_fall_back_to_device_calculations(self, f):
        f.get_hooks.return_value = []
        f.get_installed_apps.return_value = ["frappe", "hris", "attsync"]
        f.throw.side_effect = ValueError
        with self.assertRaises(ValueError):
            api._normalize_source("EMP", "2026-11-23", "DAY", {})

    @patch("attsync.api.frappe")
    def test_standalone_remains_supported(self, f):
        f.get_hooks.return_value = []
        f.get_installed_apps.return_value = ["frappe", "attsync"]
        self.assertIsNone(api._normalize_source("EMP", "2026-11-23", "DAY", {}))

    @patch("attsync.api.frappe")
    def test_multiple_policy_owners_are_rejected(self, f):
        f.get_hooks.return_value = ["hris.normalize", "another.normalize"]
        f.throw.side_effect = ValueError
        with self.assertRaises(ValueError):
            api._normalize_source("EMP", "2026-11-23", "DAY", {})
        f.get_attr.assert_not_called()


class TestNormalizedWrite(TestCase):
    def setUp(self):
        self.record = {"employeeNo": "100", "workDate": "2026-11-23",
                       "recordId": "R1", "clockIn": "2026-11-23 07:25:00",
                       "clockOut": "2026-11-23 16:00:00",
                       "lateMinutes": 500, "overtimeMinutes": 999,
                       "exception": "Leave: unapproved text"}
        self.normalized = {
            "shift_type": "ERP-DAY", "base_status": "Present", "working_hours": 8.58,
            "before_shift_in_minutes": 35, "after_shift_in_minutes": 0,
            "holiday_list": "H", "is_flexible_shift": 0,
            "indicators": {"in_status": "", "out_status": "",
                           "late_entry": False, "early_exit": False,
                           "late_entry_in_minutes": 0, "early_exit_in_minutes": 0},
        }

    @patch("attsync.api._get_employee_by_number", return_value="EMP")
    @patch("attsync.api._get_shift_type", return_value=None)
    @patch("attsync.api._normalize_source")
    @patch("attsync.api._require_open_period")
    @patch("attsync.api._run_attendance_integrations")
    @patch("attsync.api._derive_status", side_effect=AssertionError("legacy status"))
    @patch("attsync.api.frappe")
    def test_hris_metrics_replace_client_values(self, f, legacy, integrate, period,
                                                 normalize, shift, employee):
        normalize.return_value = self.normalized
        f.db.get_value.return_value = SimpleNamespace(name="EMP", company="A", attendance_device_id="100")
        f.db.get_values.return_value = []
        f._dict.side_effect = lambda data: data
        attendance = f.new_doc.return_value
        attendance.meta.has_field.return_value = True
        result = api._create_or_update_attendance(self.record)
        self.assertEqual(result["status"], "created")
        attendance.set.assert_any_call("status", "Present")
        attendance.set.assert_any_call("shift", "ERP-DAY")
        attendance.set.assert_any_call("working_hours", 8.58)
        attendance.set.assert_any_call("before_shift_in_minutes", 35)
        attendance.set.assert_any_call("after_shift_in_minutes", 0)
        attendance.set.assert_any_call("overtime_in_minutes", 35)
        attendance.set.assert_any_call("late_entry_in_minutes", 0)
        attendance.set.assert_any_call("exception", "Leave: unapproved text")
        period.assert_called_once_with("EMP", "2026-11-23")
        self.assertEqual(integrate.call_args_list[0].args[1]["normalized_source"], self.normalized)
        legacy.assert_not_called()

    @patch("attsync.api._get_employee_by_number", return_value="EMP")
    @patch("attsync.api._get_shift_type", return_value=None)
    @patch("attsync.api._normalize_source", return_value={"skip_reason": "Employee exempt from punching"})
    @patch("attsync.api._require_open_period")
    @patch("attsync.api.frappe")
    def test_exempt_employee_no_document_or_payroll_change(self, f, period, normalize, shift, employee):
        f.db.get_value.return_value = SimpleNamespace(name="EMP", company="A", attendance_device_id="100")
        f.db.get_values.return_value = []
        result = api._create_or_update_attendance(self.record)
        self.assertEqual(result["reason"], "Employee exempt from punching")
        self.assertTrue(api._is_successful_record_result(result))
        f.new_doc.assert_not_called()
        period.assert_not_called()

    @patch("attsync.api._get_employee_by_number", return_value="EMP")
    @patch("attsync.api._get_shift_type", return_value=None)
    @patch("attsync.api._normalize_source", return_value={"skip_reason": "Approved leave requires HR review"})
    @patch("attsync.api.frappe")
    def test_leave_is_not_counted_as_successful_write(self, f, normalize, shift, employee):
        f.db.get_value.return_value = SimpleNamespace(name="EMP", company="A", attendance_device_id="100")
        f.db.get_values.return_value = []
        result = api._create_or_update_attendance(self.record)
        self.assertFalse(api._is_successful_record_result(result))
        f.new_doc.assert_not_called()

    @patch("attsync.api._get_employee_by_number", return_value="EMP")
    @patch("attsync.api._get_shift_type", return_value="ERP-DAY")
    @patch("attsync.api._normalize_source", return_value={"skip_reason": "Holiday with no check-in/out"})
    @patch("attsync.api.frappe")
    def test_missing_holiday_punches_do_not_erase_prior_work(self, f, normalize, shift, employee):
        f.db.get_value.return_value = SimpleNamespace(name="EMP", company="A", attendance_device_id="100")
        f.db.get_values.return_value = ["ATT-1"]
        attendance = f.get_doc.return_value
        attendance.docstatus = 1
        attendance.status = "Present"
        attendance.meta.has_field.return_value = True
        attendance.get.side_effect = {
            "atsync_record_id": "R1", "in_time": "2026-11-23 08:00:00",
            "out_time": "2026-11-23 16:00:00",
        }.get
        result = api._create_or_update_attendance(self.record)
        self.assertFalse(api._is_successful_record_result(result))
        attendance.set.assert_not_called()
        attendance.save.assert_not_called()
