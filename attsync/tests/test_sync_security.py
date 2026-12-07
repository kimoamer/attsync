from datetime import date
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from attsync import api


class TestSyncAuthorization(TestCase):
    @patch("attsync.api.frappe")
    def test_both_rpc_endpoints_require_write_before_access(self, f):
        f.has_permission.side_effect = PermissionError
        for method, args in ((api.get_sync_attendance_employees, ()),
                             (api.sync_attendance_records, ({"requestId": "R"},))):
            with self.assertRaises(PermissionError):
                method(*args)
        f.get_doc.assert_not_called()
        f.get_list.assert_not_called()
        f.enqueue.assert_not_called()

    @patch("attsync.api.frappe")
    def test_status_and_finalize_cannot_cross_request_scope(self, f):
        f.get_doc.return_value.check_permission.side_effect = PermissionError
        for payload in ({"requestId": "R", "statusOnly": True},
                        {"requestId": "R", "finalize": True},
                        {"requestId": "R", "records": [{"employeeNo": "1"}]}):
            with self.assertRaises(PermissionError):
                api.sync_attendance_records(payload)
        f.db.set_value.assert_not_called()
        f.enqueue.assert_not_called()

    @patch("attsync.api.frappe")
    def test_claim_ignores_inaccessible_requests(self, f):
        f.get_list.return_value = ["OTHER", "MINE"]
        claimed = MagicMock(company="A", employees=[], from_date="2026-12-01", to_date="2026-12-05")
        def update(values):
            for k, v in values.items():
                setattr(claimed, k, v)
        claimed.update.side_effect = update
        f.session.user = "zk-a@example.test"
        f.get_doc.side_effect = [SimpleNamespace(company="B"), MagicMock(company="A"), claimed]
        f.has_permission.side_effect = [False, True, True, True]
        f.db.sql.return_value = [{"name": "MINE"}]
        result = api._claim_next_sync_request()
        self.assertEqual(result.status, "In Progress")
        self.assertEqual(result.claimed_by, "zk-a@example.test")
        result.save.assert_not_called()
        f.db.sql.assert_called_once()
        self.assertEqual(f.db.sql.call_args.args[1], ("MINE",))
        result.check_permission.assert_called_once_with("write")

    @patch("attsync.api.frappe")
    def test_scope_rejects_employee_moved_to_another_company(self, f):
        f.throw.side_effect = ValueError
        req = SimpleNamespace(company="A", from_date="2026-12-01", to_date="2026-12-05",
                              employees=[SimpleNamespace(include_in_sync=1, attendance_device_id="100",
                                                         employee="EMP-A")])
        f.db.get_value.return_value = SimpleNamespace(company="B", attendance_device_id="100")
        with self.assertRaises(ValueError):
            api._request_scope(req)

    @patch("attsync.api.frappe")
    def test_scope_rejects_duplicate_device_id(self, f):
        f.throw.side_effect = ValueError
        row = SimpleNamespace(include_in_sync=1, attendance_device_id="100", employee="A")
        req = SimpleNamespace(company="A", employees=[row, row])
        f.db.get_value.return_value = SimpleNamespace(company="A", attendance_device_id="100")
        with self.assertRaises(ValueError):
            api._request_scope(req)

    @patch("attsync.api.frappe")
    def test_request_uses_selected_employee_and_inclusive_dates(self, f):
        f.throw.side_effect = ValueError
        scope = {"company": "A", "from_date": date(2026, 12, 1),
                 "to_date": date(2026, 12, 5), "employees": {"100": "EMP-A"}}
        self.assertEqual(api._resolve_request_employee(scope, 100, "2026-12-01"), "EMP-A")
        self.assertEqual(api._resolve_request_employee(scope, "100", "2026-12-05"), "EMP-A")
        for number, day in (("101", "2026-12-01"), ("100", "2026-11-30"), ("100", "2026-12-06")):
            with self.assertRaises(ValueError):
                api._resolve_request_employee(scope, number, day)

    @patch("attsync.api.frappe")
    def test_out_of_scope_row_does_not_touch_attendance(self, f):
        f.throw.side_effect = ValueError
        scope = {"company": "A", "from_date": date(2026, 12, 1),
                 "to_date": date(2026, 12, 5), "employees": {"100": "EMP-A"}}
        with self.assertRaises(ValueError):
            api._create_or_update_attendance(
                {"employeeNo": "101", "workDate": "2026-12-01"}, "R", scope)
        f.new_doc.assert_not_called()
        f.db.get_value.assert_not_called()

    @patch("attsync.api.frappe")
    def test_legacy_ambiguous_mapping_is_rejected(self, f):
        f.throw.side_effect = ValueError
        f.get_all.return_value = ["A", "B"]
        with self.assertRaises(ValueError):
            api._get_employee_by_number("100")
        f.db.get_value.assert_not_called()
