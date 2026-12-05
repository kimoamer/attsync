from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from attsync import api


class TestCrossRequest(TestCase):
    @patch("attsync.api.frappe")
    def test_employee_is_locked_before_current_attendance_read(self, f):
        f.db.get_value.return_value = SimpleNamespace(name="E", company="A", attendance_device_id="100")
        f.db.get_values.return_value = ["ATT"]
        self.assertEqual(api._lock_attendance_target("E", "2026-11-23", "100", {"company": "A"}), "ATT")
        f.db.get_value.assert_called_once_with("Employee", "E",
            ["name", "company", "attendance_device_id"], as_dict=True, for_update=True)
        f.db.get_values.assert_called_once_with("Attendance", {
            "employee": "E", "attendance_date": "2026-11-23", "docstatus": ["!=", 2],
        }, "name", for_update=True, pluck=True, limit=2, order_by="name")
        self.assertEqual([c[0] for c in f.db.method_calls], ["get_value", "get_values"])

    @patch("attsync.api.frappe")
    def test_employee_mapping_changed_after_request_validation(self, f):
        f.throw.side_effect = lambda msg: (_ for _ in ()).throw(ValueError(msg))
        f.db.get_value.return_value = SimpleNamespace(name="E", company="B", attendance_device_id="100")
        with self.assertRaisesRegex(ValueError, "changed during sync"):
            api._lock_attendance_target("E", "2026-11-23", "100", {"company": "A"})
        f.db.get_values.assert_not_called()

    @patch("attsync.api.frappe")
    def test_ambiguous_shift_attendance_is_not_chosen(self, f):
        f.throw.side_effect = lambda msg: (_ for _ in ()).throw(ValueError(msg))
        f.db.get_value.return_value = SimpleNamespace(name="E", company="A", attendance_device_id="100")
        f.db.get_values.return_value = ["ATT-1", "ATT-2"]
        with self.assertRaisesRegex(ValueError, "Multiple active Attendance"):
            api._lock_attendance_target("E", "2026-11-23", "100", None)
        f.new_doc.assert_not_called()

    @patch("attsync.api._get_employee_by_number", return_value="E")
    @patch("attsync.api._lock_attendance_target", return_value="ATT")
    @patch("attsync.api._get_shift_type", return_value="DAY")
    @patch("attsync.api._normalize_source")
    @patch("attsync.api.frappe")
    def test_conflicting_source_id_never_overwrites_existing_absence(self, f, normalize, shift, lock, employee):
        doc = f.get_doc.return_value
        doc.name = "ATT"
        doc.status = "Absent"
        doc.docstatus = 1
        doc.meta.has_field.return_value = True
        doc.get.return_value = "OLD"
        result = api._create_or_update_attendance({
            "employeeNo": "100", "workDate": "2026-11-23", "recordId": "NEW"})
        self.assertFalse(api._is_successful_record_result(result))
        self.assertIn("Conflicting device record identity", result["reason"])
        doc.set.assert_not_called()
        doc.save.assert_not_called()
        normalize.assert_not_called()
