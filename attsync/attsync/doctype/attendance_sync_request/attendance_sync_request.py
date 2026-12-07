import frappe
from frappe.model.document import Document
from frappe.utils import getdate


class AttendanceSyncRequest(Document):
    def validate(self):
        if self.from_date and self.to_date and getdate(self.from_date) > getdate(self.to_date):
            frappe.throw("From Date cannot be after To Date")
        self._validate_server_owned_state()
        self._set_counts()

    def _validate_server_owned_state(self):
        if self.is_new():
            if (self.status or "Draft") != "Draft" or self.get("claimed_by") or self.batches:
                frappe.throw("New sync requests must be unclaimed drafts.")
            return
        stored = frappe.get_doc(self.doctype, self.name, for_update=True)
        protected = ("status", "claimed_by", "claimed_at", "completed_at",
                     "last_sync_attempt", "last_error", "finalize_received", "expected_batches")
        if any(self.get(k) != stored.get(k) for k in protected):
            frappe.throw("Sync state is server managed. Use the request actions.")
        if stored.status != "Draft":
            if any(self.get(k) != stored.get(k) for k in ("company", "from_date", "to_date")):
                frappe.throw("The approved sync scope cannot be changed.")
            for field in ("employees", "batches"):
                # Compare data, excluding Frappe's housekeeping fields.
                def values(doc):
                    return [{k: v for k, v in r.as_dict().items()
                             if k not in ("modified", "modified_by", "creation", "owner", "__unsaved")}
                            for r in doc.get(field) or []]
                if values(self) != values(stored):
                    frappe.throw("Approved employees and processing receipts are server managed.")

    @frappe.whitelist()
    def fetch_employees(self):
        self.check_permission("write")
        self._ensure_draft()
        if not self.company:
            frappe.throw("Company is required before fetching employees")

        frappe.has_permission("Company", "read", doc=self.company, throw=True)
        employees = frappe.get_list(
            "Employee",
            filters=[
                ["Employee", "company", "=", self.company],
                ["Employee", "status", "=", "Active"],
                ["Employee", "attendance_device_id", "is", "set"],
            ],
            fields=["name", "employee_name", "attendance_device_id"],
            order_by="employee_name asc, name asc",
            limit_page_length=0,
        )

        self.set("employees", [])
        for employee in employees:
            self.append(
                "employees",
                {
                    "employee": employee.name,
                    "employee_name": employee.employee_name,
                    "attendance_device_id": employee.attendance_device_id,
                    "include_in_sync": 1,
                },
            )

        self._reset_progress(clear_batches=True)
        self.save()
        return {"count": len(employees)}

    @frappe.whitelist(methods=["POST"])
    def mark_ready(self):
        from attsync.api import _request_scope, _require_request_access

        saved = _require_request_access(self.name, lock=True)
        saved._ensure_draft()
        _request_scope(saved)
        selected = [row for row in saved.employees if row.include_in_sync and row.attendance_device_id]
        if not selected:
            frappe.throw("Select at least one employee with an Attendance Device ID")
        # The draft must already be saved. Never approve a forged form payload.
        saved.db_set({"status": "Ready", "claimed_by": None})
        return {"status": "Ready", "selectedEmployees": len(selected)}

    @frappe.whitelist()
    def create_resync_request(self):
        self.check_permission("read")
        if self.is_new():
            frappe.throw("Save this request before creating a resync request")

        new_doc = frappe.new_doc("Attendance Sync Request")
        new_doc.company = self.company
        new_doc.from_date = self.from_date
        new_doc.to_date = self.to_date

        for row in self.employees:
            if not row.include_in_sync:
                continue
            new_doc.append(
                "employees",
                {
                    "employee": row.employee,
                    "employee_name": row.employee_name,
                    "attendance_device_id": row.attendance_device_id,
                    "include_in_sync": 1,
                },
            )

        new_doc.insert()
        return {"name": new_doc.name}

    @frappe.whitelist(methods=["POST"])
    def reset_claim(self):
        from attsync.api import _require_request_access

        saved = _require_request_access(self.name, lock=True)
        if saved.status != "In Progress":
            frappe.throw("Only an In Progress request can have its claim reset")
        if saved.batches:
            frappe.throw("This request already has attendance batches. Create a Resync Request instead.")
        saved.db_set({"status": "Ready", "claimed_by": None, "claimed_at": None,
                      "last_error": None, "finalize_received": 0, "expected_batches": 0})
        return {"status": "Ready"}

    def _ensure_draft(self):
        if self.status not in (None, "", "Draft"):
            frappe.throw("Employees and date range can only be changed while the request is Draft")

    def _reset_progress(self, clear_batches=False):
        for row in self.employees:
            row.synced = 0
            row.failed = 0
            row.records_found = 0
            row.records_synced = 0
            row.error_message = None
            row.last_synced_at = None

        if clear_batches:
            self.set("batches", [])

        self.status = "Draft"
        self.claimed_at = None
        self.claimed_by = None
        self.completed_at = None
        self.last_sync_attempt = None
        self.last_error = None
        self.finalize_received = 0
        self.expected_batches = 0
        self._set_counts()

    def _set_counts(self):
        selected = [row for row in self.employees if row.include_in_sync]
        self.total_employees = len(selected)
        self.synced_employees = sum(1 for row in selected if row.synced)
        self.failed_employees = sum(1 for row in selected if row.failed)
        self.pending_employees = max(
            0,
            self.total_employees - self.synced_employees - self.failed_employees,
        )
