from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from attsync import api


class TestReceiptIntegrity(TestCase):
    @patch("attsync.api.frappe")
    def test_health_does_not_claim_or_write(self, f):
        self.assertEqual(api.health(), {"ok": True, "service": "attsync", "protocol": 2})
        f.has_permission.assert_called_once_with(api.REQUEST_DOCTYPE, "write", throw=True)
        f.get_doc.assert_not_called()
        f.db.sql.assert_not_called()
        f.db.set_value.assert_not_called()

    @patch("attsync.api.frappe")
    def test_digest_distinguishes_changed_records(self, f):
        f.throw.side_effect = ValueError
        a = [{"employeeNo": "1", "workDate": "2026-11-23", "clockIn": "08:00"}]
        b = [{"clockIn": "08:00", "workDate": "2026-11-23", "employeeNo": "1"}]
        batch = SimpleNamespace(payload_digest=api._batch_digest(a), records_received=1)
        api._verify_batch_payload(batch, b)
        b[0]["clockIn"] = "08:01"
        with self.assertRaises(ValueError):
            api._verify_batch_payload(batch, b)

    @patch("attsync.api.frappe")
    def test_legacy_batch_count_guard(self, f):
        f.throw.side_effect = ValueError
        batch = SimpleNamespace(payload_digest=None, records_received=1)
        api._verify_batch_payload(batch, [{}])
        with self.assertRaises(ValueError):
            api._verify_batch_payload(batch, [{}, {}])

    @patch("attsync.api.frappe")
    @patch("attsync.api._require_request_access")
    def test_terminal_worker_replay_does_not_write_attendance(self, access, f):
        records = [{"employeeNo": "1"}]
        access.return_value.status = "Completed"
        access.return_value.get.return_value = None
        f.db.get_value.return_value = SimpleNamespace(
            status="Completed", payload_digest=api._batch_digest(records), records_received=1)
        result = api._process_attendance_records({"requestId": "REQ", "batchId": "B", "records": records})
        self.assertTrue(result["duplicate"])
        f.db.savepoint.assert_not_called()
        f.db.set_value.assert_not_called()
        f.db.commit.assert_not_called()
