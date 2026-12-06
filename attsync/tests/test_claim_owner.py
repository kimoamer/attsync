from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from attsync import api


class Request(dict):
    def __getattr__(self, name):
        return self.get(name)


class Checks(TestCase):
    @patch("attsync.api.frappe")
    def test_authenticated_owner_and_old_terminal_receipts(self, f):
        f.session.user = "zk-a"
        f.throw.side_effect = lambda msg: (_ for _ in ()).throw(ValueError(msg))
        api._require_claim_owner(Request(status="In Progress", claimed_by="zk-a"))
        api._require_claim_owner(Request(status="Completed"))
        with self.assertRaisesRegex(ValueError, "another authenticated client"):
            api._require_claim_owner(Request(status="In Progress", claimed_by="zk-b"))
        with self.assertRaisesRegex(ValueError, "no authenticated claim"):
            api._require_claim_owner(Request(status="In Progress"))
        with self.assertRaisesRegex(ValueError, "Claim it first"):
            api._require_claim_owner(Request(status="Ready"))
        api._require_claim_owner(Request(status="Ready"), status_only=True)

    @patch("attsync.api.frappe")
    @patch("attsync.api._require_request_access")
    def test_other_user_cannot_upload_finalize_or_read_owned_receipt(self, access, f):
        f.session.user = "zk-b"
        f.throw.side_effect = lambda msg: (_ for _ in ()).throw(ValueError(msg))
        access.return_value = Request(status="In Progress", claimed_by="zk-a")
        for payload in (
            {"requestId": "R", "records": [{"employeeNo": "1"}], "batchId": "B"},
            {"requestId": "R", "finalize": True, "expectedBatches": 0},
            {"requestId": "R", "statusOnly": True},
        ):
            with self.assertRaisesRegex(ValueError, "another authenticated client"):
                api.sync_attendance_records(payload)
            access.assert_called_with("R", lock=True)
        f.db.set_value.assert_not_called()
        f.enqueue.assert_not_called()
