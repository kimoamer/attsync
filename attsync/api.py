import hashlib
import json

import frappe
from erpnext.setup.doctype.employee.employee import get_holiday_list_for_employee
from erpnext.setup.doctype.holiday_list.holiday_list import is_holiday as is_holiday_in_list
from frappe.utils import flt, get_datetime, get_time, getdate, now_datetime

REQUEST_DOCTYPE = "Attendance Sync Request"
REQUEST_EMPLOYEE_DOCTYPE = "Attendance Sync Employee"
REQUEST_BATCH_DOCTYPE = "Attendance Sync Batch"


def _require_sync_access():
    # Claim/status/finalize all change request state. A read-only role cannot sync.
    frappe.has_permission(REQUEST_DOCTYPE, "write", throw=True)


def _require_request_access(request_id, *, lock=False):
    request = frappe.get_doc(REQUEST_DOCTYPE, request_id, for_update=lock)
    request.check_permission("write")
    frappe.has_permission("Company", "read", doc=request.company, throw=True)
    return request


def _require_claim_owner(request, *, status_only=False):
    """Bind claims to an authenticated service identity, not a client payload."""
    owner = request.get("claimed_by")
    if owner and owner != frappe.session.user:
        frappe.throw("This sync request belongs to another authenticated client. Use its original API user.")
    if not owner:
        # Old terminal receipts are still readable; never invent an owner for
        # an in-flight legacy claim. Drain old workers before this migration.
        if request.status in {"Completed", "Partial", "Failed"}:
            return
        if status_only and request.status == "Ready":
            return
        frappe.throw("This sync request has no authenticated claim. Claim it first or ask HR to review/reset the legacy request.")


def _request_scope(request):
    """Resolve the approved request's employees, never a global device-ID lookup."""
    selected = {}
    for row in request.employees:
        if not row.include_in_sync or not row.attendance_device_id:
            continue
        number = str(row.attendance_device_id)
        if number in selected:
            frappe.throw("Duplicate Attendance Device ID in this sync request")
        frappe.has_permission("Employee", "read", doc=row.employee, throw=True)
        current = frappe.db.get_value(
            "Employee", row.employee, ["company", "attendance_device_id"], as_dict=True
        )
        if not current or current.company != request.company or str(current.attendance_device_id) != number:
            frappe.throw("Selected employee or Attendance Device ID no longer matches the request")
        selected[number] = row.employee
    return {
        "company": request.company,
        "from_date": getdate(request.from_date),
        "to_date": getdate(request.to_date),
        "employees": selected,
    }


def _resolve_request_employee(scope, employee_number, attendance_date):
    if not scope["from_date"] <= getdate(attendance_date) <= scope["to_date"]:
        frappe.throw("Attendance date is outside the approved sync request")
    employee = scope["employees"].get(str(employee_number))
    if not employee:
        frappe.throw("Employee is not selected in this sync request")
    return employee


@frappe.whitelist(methods=["GET"])
def health():
    """Authenticated, read-only capability check; never claims a request."""
    _require_sync_access()
    return {"ok": True, "service": "attsync", "protocol": 2}


def _batch_digest(records):
    return hashlib.sha256(json.dumps(
        records, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")).hexdigest()


def _verify_batch_payload(batch, records):
    if batch.payload_digest and batch.payload_digest != _batch_digest(records):
        frappe.throw("Batch ID was already used for a different payload. Create a new resync request.")
    if not batch.payload_digest and int(batch.records_received or 0) != len(records):
        frappe.throw("Legacy batch ID was already used for a different record count.")


@frappe.whitelist(methods=["GET"])
def get_sync_attendance_employees() -> dict:
    _require_sync_access()
    sync_request = _claim_next_sync_request()
    if not sync_request:
        frappe.response.update({"employeeNumbers": [], "dateRanges": []})
        return None

    employee_rows = _get_request_employee_rows(sync_request.name)
    employee_numbers = [row.attendance_device_id for row in employee_rows if row.attendance_device_id]

    if not employee_numbers:
        frappe.db.set_value(
            REQUEST_DOCTYPE,
            sync_request.name,
            {"status": "Failed", "last_error": "No selected employees with attendance device IDs."},
            update_modified=False,
        )
        frappe.local.flags.commit = True
        frappe.response.update({"employeeNumbers": [], "dateRanges": []})
        return None

    from_date = str(getdate(sync_request.from_date))
    to_date = str(getdate(sync_request.to_date))

    frappe.response.update(
        {
            "requestId": sync_request.name,
            "company": sync_request.company,
            "employeeNumbers": employee_numbers,
            "fromDate": from_date,
            "toDate": to_date,
            "dateRanges": [from_date, to_date],
        }
    )
    return None


@frappe.whitelist(methods=["POST"])
def sync_attendance_records(data: dict | str | None = None) -> dict:
    _require_sync_access()
    payload = _get_payload(data)
    request_id = payload.get("requestId") or payload.get("request_id")
    if request_id:
        request = _require_request_access(request_id, lock=True)
        _require_claim_owner(request, status_only=bool(payload.get("statusOnly")))

    if payload.get("statusOnly"):
        if not request_id:
            frappe.throw("requestId is required for a status check")
        return _get_sync_request_status(request_id)

    if payload.get("finalize"):
        return _finalize_sync_request(payload, request_id)

    records = payload.get("records") or []
    if not isinstance(records, list):
        frappe.throw("records must be an array")
    if not records:
        return {"batchId": payload.get("batchId"), "results": []}

    if not request_id:
        open_requests = frappe.get_all(
            REQUEST_DOCTYPE,
            filters={"status": ["in", ["Ready", "In Progress"]]},
            fields=["name", "status"],
            order_by="creation asc",
            limit_page_length=1,
        )
        if open_requests:
            open_request = open_requests[0]
            frappe.throw(
                f"Attendance upload is missing requestId while Attendance Sync Request "
                f"{open_request.name} is {open_request.status}. Use a request-aware sync client "
                "or complete/reset the open request before using legacy sync."
            )

        job = frappe.enqueue(
            _process_attendance_records,
            queue="long",
            timeout=6000,
            payload=payload,
        )
        return {
            "batchId": payload.get("batchId"),
            "queued": True,
            "jobId": getattr(job, "id", None) or getattr(job, "get_id", lambda: None)(),
        }

    batch_id = payload.get("batchId")
    if not batch_id:
        frappe.throw("batchId is required when requestId is supplied")

    # Serialize batch registration for this request. Saving the parent document
    # rewrites all child rows and can silently undo another worker's progress.
    frappe.db.sql(
        f"SELECT name FROM `tab{REQUEST_DOCTYPE}` WHERE name = %s FOR UPDATE",
        (request_id,),
    )
    existing_batch = frappe.db.get_value(
        REQUEST_BATCH_DOCTYPE,
        {"parent": request_id, "parenttype": REQUEST_DOCTYPE, "batch_id": batch_id},
        ["name", "status", "job_id", "payload_digest", "records_received"],
        as_dict=True, for_update=True,
    )
    if existing_batch:
        _verify_batch_payload(existing_batch, records)
        return {
            "batchId": batch_id,
            "queued": existing_batch.status in {"Queued", "Processing"},
            "status": existing_batch.status,
            "jobId": existing_batch.job_id,
            "duplicate": True,
        }

    # A completed request still acknowledges an exact retry above, but may
    # never accept a new batch.
    _validate_request_for_upload(request_id)
    next_idx = frappe.db.sql(
        f"SELECT COALESCE(MAX(idx), 0) + 1 FROM `tab{REQUEST_BATCH_DOCTYPE}` "
        "WHERE parent = %s AND parenttype = %s AND parentfield = 'batches'",
        (request_id, REQUEST_DOCTYPE),
    )[0][0]
    batch_row = frappe.get_doc(
        {
            "doctype": REQUEST_BATCH_DOCTYPE,
            "parent": request_id,
            "parenttype": REQUEST_DOCTYPE,
            "parentfield": "batches",
            "idx": next_idx,
            "batch_id": batch_id,
            "status": "Queued",
            "records_received": len(records),
            "payload_digest": _batch_digest(records),
        }
    )
    batch_row.db_insert()
    frappe.db.set_value(
        REQUEST_DOCTYPE,
        request_id,
        {"status": "In Progress", "last_sync_attempt": now_datetime()},
        update_modified=False,
    )

    job = frappe.enqueue(
        _process_attendance_records,
        queue="long",
        timeout=6000,
        payload=payload,
        enqueue_after_commit=True,
    )
    job_id = getattr(job, "id", None) or getattr(job, "get_id", lambda: None)()
    if job_id:
        frappe.db.set_value(REQUEST_BATCH_DOCTYPE, batch_row.name, "job_id", job_id, update_modified=False)

    return {"batchId": batch_id, "queued": True, "jobId": job_id}


def _claim_next_sync_request():
    # Use the permission-aware query before locking. Never claim a request from
    # a different company simply because it is first in the global queue.
    candidates = frappe.get_list(
        REQUEST_DOCTYPE, filters={"status": "Ready"}, pluck="name",
        order_by="creation asc", limit_page_length=0,
    )
    for name in candidates:
        request_doc = frappe.get_doc(REQUEST_DOCTYPE, name)
        if not frappe.has_permission(REQUEST_DOCTYPE, "write", doc=request_doc):
            continue
        if not frappe.has_permission("Company", "read", doc=request_doc.company):
            continue
        rows = frappe.db.sql(
            f"SELECT name FROM `tab{REQUEST_DOCTYPE}` WHERE name = %s AND status = 'Ready' FOR UPDATE",
            (name,), as_dict=True,
        )
        if not rows:
            continue
        request_doc = _require_request_access(name, lock=True)
        _request_scope(request_doc)
        values = {
            "status": "In Progress", "claimed_by": frappe.session.user,
            "claimed_at": now_datetime(), "last_sync_attempt": now_datetime(),
            "last_error": None,
        }
        # Do not rewrite the selected employees or child batch rows.
        frappe.db.set_value(REQUEST_DOCTYPE, name, values, update_modified=False)
        request_doc.update(values)
        frappe.local.flags.commit = True
        return request_doc
    return None


def _get_request_employee_rows(request_id: str) -> list:
    return frappe.get_all(
        REQUEST_EMPLOYEE_DOCTYPE,
        filters={
            "parent": request_id,
            "parenttype": REQUEST_DOCTYPE,
            "parentfield": "employees",
            "include_in_sync": 1,
        },
        fields=["name", "employee", "employee_name", "attendance_device_id"],
        order_by="idx asc",
    )


def _validate_request_for_upload(request_id: str) -> None:
    if not frappe.db.exists(REQUEST_DOCTYPE, request_id):
        frappe.throw(f"Attendance Sync Request {request_id} does not exist")

    status = frappe.db.get_value(REQUEST_DOCTYPE, request_id, "status")
    if status != "In Progress":
        frappe.throw(f"Attendance Sync Request {request_id} is not open for upload (status: {status})")


def _finalize_sync_request(payload: dict, request_id: str | None) -> dict:
    if not request_id:
        return {"finalized": False, "reason": "requestId is required"}

    if not frappe.db.exists(REQUEST_DOCTYPE, request_id):
        frappe.throw(f"Attendance Sync Request {request_id} does not exist")

    request_doc = frappe.get_doc(REQUEST_DOCTYPE, request_id, for_update=True)

    if request_doc.status in {"Completed", "Partial", "Failed"}:
        return {"requestId": request_id, "finalized": True, "status": request_doc.status}

    if payload.get("dryRun"):
        if request_doc.batches:
            frappe.throw("Cannot reset a dry-run request after attendance batches have been queued")
        frappe.db.set_value(
            REQUEST_DOCTYPE,
            request_id,
            {
                "status": "Ready", "claimed_by": None, "claimed_at": None, "last_sync_attempt": now_datetime(),
                "finalize_received": 0, "expected_batches": 0, "last_error": None,
            },
            update_modified=False,
        )
        return {"requestId": request_id, "finalized": True, "status": "Ready", "dryRun": True}

    expected_batches = int(payload.get("expectedBatches") or 0)
    if expected_batches < 0 or expected_batches < len(request_doc.batches):
        frappe.throw("expectedBatches cannot be smaller than the number of received batches")

    # Direct DB updates avoid replacing in-flight batch and employee child rows.
    frappe.db.set_value(
        REQUEST_DOCTYPE,
        request_id,
        {
            "finalize_received": 1,
            "expected_batches": expected_batches,
            "last_sync_attempt": now_datetime(),
        },
        update_modified=False,
    )
    for employee_number in {
        str(value) for value in (payload.get("failedEmployees") or [])
        if value not in (None, "")
    }:
        _mark_request_employee_failed(
            request_id, employee_number,
            "Attendance query or upload failed on the sync client.",
        )

    status = _refresh_request_status(request_id)
    return {"requestId": request_id, "finalized": True, "status": status}



def _get_sync_request_status(request_id: str) -> dict:
    """Report server-side processing, not merely HTTP acceptance of a queued batch."""
    if not frappe.db.exists(REQUEST_DOCTYPE, request_id):
        frappe.throw(f"Attendance Sync Request {request_id} does not exist")

    request_doc = frappe.get_doc(REQUEST_DOCTYPE, request_id)
    if request_doc.finalize_received and request_doc.status == "In Progress":
        _refresh_request_status(request_id)
        request_doc = frappe.get_doc(REQUEST_DOCTYPE, request_id)

    batches = list(request_doc.batches or [])
    return {
        "requestId": request_id,
        "status": request_doc.status,
        "expectedBatches": int(request_doc.expected_batches or 0),
        "receivedBatches": len(batches),
        "pendingBatches": sum(row.status in {"Queued", "Processing"} for row in batches),
        "failedBatches": sum(row.status in {"Failed", "Partial"} for row in batches),
        "recordsSynced": sum(int(row.records_synced or 0) for row in batches),
        "recordsFailed": sum(int(row.records_failed or 0) for row in batches),
        "lastError": request_doc.last_error,
    }

def _get_payload(data: dict | str | None) -> dict:
    if data:
        return frappe.parse_json(data) if isinstance(data, str) else data

    if frappe.request:
        payload = frappe.request.get_json(silent=True)
        if payload:
            return payload

        raw = frappe.request.get_data()
        if raw:
            return frappe.parse_json(raw)

    return frappe.local.form_dict or {}


def _require_open_period(employee, attendance_date):
    """Use the installed policy owner's closed-period service when available."""
    guards = frappe.get_hooks("attsync_attendance_period_guard") or []
    if guards:
        for method in guards:
            frappe.get_attr(method)(employee, attendance_date)
        return

    # A mixed-version HRIS site must not silently bypass its attendance cycle
    # and financial reconciliation rules. Standalone AttSync remains supported.
    if "hris" in frappe.get_installed_apps():
        frappe.throw("Upgrade HRIS together with AttSync before synchronizing attendance.")
    if frappe.db.exists("DocType", "Salary Slip"):
        slip = frappe.db.get_value("Salary Slip", {
            "employee": employee, "docstatus": 1,
            "start_date": ["<=", attendance_date],
            "end_date": [">=", attendance_date],
        }, "name")
        if slip:
            frappe.throw("Attendance period is closed by a submitted Salary Slip. Review the correction with HR.")


def _normalize_source(employee, attendance_date, shift_hint, record):
    """HRIS is the only policy owner when installed; standalone keeps its API."""
    methods = frappe.get_hooks("attsync_attendance_source_normalizer") or []
    if not methods:
        if "hris" in frappe.get_installed_apps():
            frappe.throw("Upgrade HRIS with AttSync: shared attendance source normalizer is required.")
        return None
    if len(methods) != 1:
        frappe.throw("Exactly one attendance source normalizer must be configured.")
    result = frappe.get_attr(methods[0])(employee, attendance_date, shift_hint, record)
    if not isinstance(result, dict) or not result:
        frappe.throw("Attendance source normalizer returned no valid result.")
    return result


def _lock_attendance_target(employee, attendance_date, employee_number, request_scope):
    """Serialize sync writers even when the Attendance row does not exist yet.

    The Employee row is a stable lock target across requests. Use a locking
    read for Attendance as well, rather than a transaction's earlier snapshot.
    A summary is not sufficient to choose between multiple active shifts.
    """
    current = frappe.db.get_value("Employee", employee,
        ["name", "company", "attendance_device_id"], as_dict=True, for_update=True)
    if not current:
        frappe.throw("Employee no longer exists")
    if request_scope:
        if current.company != request_scope["company"] or str(current.attendance_device_id) != str(employee_number):
            frappe.throw("Employee company or device ID changed during sync")
    elif str(current.attendance_device_id) != str(employee_number) and current.name != str(employee_number):
        frappe.throw("Employee device mapping changed during sync")

    rows = frappe.db.get_values("Attendance", {
        "employee": employee, "attendance_date": attendance_date, "docstatus": ["!=", 2],
    }, "name", for_update=True, pluck=True, limit=2, order_by="name")
    if len(rows) > 1:
        frappe.throw("Multiple active Attendance records exist for this employee and day. Review the shift records before summary sync.")
    return rows[0] if rows else None


def _create_or_update_attendance(record: dict, request_id: str | None = None, request_scope=None) -> dict:
    employee_number = record.get("employeeNo")
    attendance_date = record.get("workDate")
    record_id = record.get("recordId")
    if not employee_number or not attendance_date:
        return {
            "status": "skipped",
            "reason": "Missing employeeNo or workDate",
            "recordId": record_id,
        }

    if request_id:
        if request_scope is None:
            request_doc = _require_request_access(request_id, lock=True)
            _require_claim_owner(request_doc)
            _validate_request_for_upload(request_id)
            request_scope = _request_scope(request_doc)
        employee = _resolve_request_employee(request_scope, employee_number, attendance_date)
    else:
        employee = _get_employee_by_number(employee_number)
    if not employee:
        return {
            "status": "skipped",
            "reason": "Employee not found",
            "employeeNo": employee_number,
            "recordId": record_id,
        }

    # Background jobs run under the enqueuing user on Frappe v15.
    # Check employee access again at write time (including legacy uploads).
    frappe.has_permission("Employee", "read", doc=employee, throw=True)

    # The lock also protects first creation against another AttSync request.
    existing_attendance = _lock_attendance_target(employee, attendance_date, employee_number, request_scope)

    shift_type = _get_shift_type(record)
    clock_in = record.get("clockIn")
    clock_out = record.get("clockOut")
    exception = record.get("exception")

    attendance = None
    if existing_attendance:
        attendance = frappe.get_doc("Attendance", existing_attendance, for_update=True)
        attendance.check_permission("write")
        if attendance.docstatus == 2:
            frappe.throw("Attendance was cancelled during sync; retry the record.")
        if request_scope and attendance.company != request_scope["company"]:
            frappe.throw("Existing Attendance belongs to another company")
        existing_status = (attendance.status or "").strip()
        existing_record_id = None
        if attendance.meta.has_field("atsync_record_id"):
            existing_record_id = attendance.get("atsync_record_id")
        owned_by_attsync = bool(record_id and existing_record_id and existing_record_id == record_id)
        if existing_record_id and not owned_by_attsync:
            return {
                "status": "skipped",
                "reason": "Conflicting device record identity for existing attendance; review the shift mapping.",
                "attendance": attendance.name,
                "employee": employee,
                "recordId": record_id,
            }
        if _should_protect_existing_attendance(existing_status, owned_by_attsync, attendance.get("leave_application")):
            return {
                "status": "skipped",
                "reason": f"Existing attendance status is protected: {existing_status or 'Unknown'}",
                "attendance": attendance.name,
                "employee": employee,
                "existingStatus": existing_status,
                "recordId": record_id,
            }
        shift_type = shift_type or attendance.get("shift")

    normalized = _normalize_source(employee, attendance_date, shift_type, record)
    skip_reason = normalized.get("skip_reason") if normalized else None
    if skip_reason:
        # A no-punch holiday may not silently erase prior worked attendance.
        # Flag it for HR review rather than reporting a successful correction.
        if attendance is not None and skip_reason == "Holiday with no check-in/out" and (
            attendance.get("in_time") or attendance.get("out_time")
        ):
            skip_reason = "Existing attendance requires review: Holiday with no check-in/out"
        return {
            "status": "skipped",
            "reason": skip_reason,
            "employee": employee,
            "recordId": record_id,
        }

    if normalized is None and not existing_attendance and (
        _is_holiday_for_employee(employee, attendance_date, shift_type)
        and not clock_in and not clock_out and not exception
    ):
        return {
            "status": "skipped",
            "reason": "Holiday with no check-in/out",
            "employee": employee,
            "recordId": record_id,
        }

    # No document or financial effect is created or changed before the guard.
    _require_open_period(employee, attendance_date)
    if normalized is not None:
        shift_type = normalized["shift_type"]
        base_status = normalized["base_status"]
        attendance_indicators = normalized["indicators"]
    else:
        base_status = _derive_status(record, employee, shift_type)
        attendance_indicators = _get_attendance_indicators(record)

    status = "updated" if attendance is not None else "created"
    if attendance is None:
        attendance = frappe.new_doc("Attendance")
        attendance.employee = employee
        attendance.attendance_date = attendance_date
        if request_scope:
            attendance.company = request_scope["company"]

    original_state = _standalone_state(attendance) if status == "updated" and attendance.docstatus == 1 and record_id and normalized is None and not (frappe.get_hooks("attsync_attendance_integration") or []) else None

    _set_if_field(attendance, "status", base_status)
    _set_if_field(attendance, "shift", shift_type)
    _set_if_field(attendance, "in_time", _get_datetime_value(clock_in), allow_empty=True)
    _set_if_field(attendance, "out_time", _get_datetime_value(clock_out), allow_empty=True)
    _set_if_field(attendance, "late_entry", attendance_indicators["late_entry"], allow_empty=True)
    _set_if_field(attendance, "early_exit", attendance_indicators["early_exit"], allow_empty=True)
    _set_if_field(
        attendance,
        "late_entry_in_minutes",
        attendance_indicators["late_entry_in_minutes"],
        allow_empty=True,
    )
    _set_if_field(
        attendance,
        "early_exit_in_minutes",
        attendance_indicators["early_exit_in_minutes"],
        allow_empty=True,
    )
    _set_if_field(attendance, "in_status", attendance_indicators["in_status"], allow_empty=True)
    _set_if_field(attendance, "out_status", attendance_indicators["out_status"], allow_empty=True)
    _set_if_field(attendance, "exception", exception, allow_empty=True)
    if normalized is not None:
        for fieldname in ("working_hours", "before_shift_in_minutes", "after_shift_in_minutes"):
            _set_if_field(attendance, fieldname, normalized[fieldname], allow_empty=True)
        _set_if_field(
            attendance, "overtime_in_minutes",
            normalized["before_shift_in_minutes"] + normalized["after_shift_in_minutes"],
            allow_empty=True,
        )
    else:
        _set_if_field(attendance, "overtime_in_minutes", _get_overtime_minutes(record))
    _set_if_field(attendance, "atsync_record_id", record_id)

    integration_context = frappe._dict(
        {
            "employee": employee,
            "attendance_date": attendance_date,
            "shift_type": shift_type,
            "base_status": base_status,
            **attendance_indicators,
            "request_id": request_id,
            "record": record,
            "normalized_source": normalized,
        }
    )

    # A policy integration must still run: identical punches alone do not
    # prove identical HRIS policy or payroll effects.
    if original_state is not None and original_state == _standalone_state(attendance):
        return {"status": "unchanged", "attendance": attendance.name,
                "employee": employee, "employeeNo": employee_number, "recordId": record_id}

    # Normal document create/write/submit permissions remain in force.
    if status == "created":
        attendance.check_permission("create")
        frappe.has_permission("Attendance", "submit", doc=attendance, throw=True)
        _run_attendance_integrations(attendance, integration_context, "before_insert")
        attendance.insert()
        attendance.submit()
        _run_attendance_integrations(attendance, integration_context, "after_submit")
    else:
        _run_attendance_integrations(attendance, integration_context, "before_update")
        if attendance.docstatus == 1:
            attendance.flags.ignore_validate_update_after_submit = True
        attendance.save()
        _run_attendance_integrations(attendance, integration_context, "after_update")

    return {
        "status": status,
        "attendance": attendance.name,
        "employee": employee,
        "employeeNo": employee_number,
        "recordId": record_id,
    }


def _standalone_state(doc):
    """Only fields the standalone importer can change, normalized by type."""
    numeric = {"late_entry", "early_exit", "late_entry_in_minutes",
               "early_exit_in_minutes", "overtime_in_minutes"}
    fields = ("status", "shift", "in_time", "out_time", "late_entry",
              "early_exit", "late_entry_in_minutes", "early_exit_in_minutes",
              "in_status", "out_status", "exception", "overtime_in_minutes", "atsync_record_id")
    state = {}
    for field in fields:
        if not doc.meta.has_field(field):
            continue
        value = doc.get(field)
        if field in numeric:
            value = flt(value)
        elif field in ("in_time", "out_time"):
            value = get_datetime(value) if value else None
        else:
            value = str(value) if value not in (None, "") else None
        state[field] = value
    return state


def _run_attendance_integrations(attendance, context, event):
    methods = frappe.get_hooks("attsync_attendance_integration") or []
    for method in methods:
        frappe.get_attr(method)(attendance=attendance, context=context, event=event)


def _get_employee_by_number(employee_number: str) -> str | None:
    employees = frappe.get_all(
        "Employee", filters={"attendance_device_id": employee_number},
        pluck="name", limit_page_length=2,
    )
    if len(employees) > 1:
        frappe.throw("Attendance Device ID is ambiguous; use a company-specific sync request")
    if employees:
        return employees[0]
    return frappe.db.get_value("Employee", {"name": employee_number}, "name")


def _process_attendance_records(payload: dict) -> dict:
    records = payload.get("records") or []
    request_id = payload.get("requestId") or payload.get("request_id")
    batch_id = payload.get("batchId")

    results = []
    authorized_batch = False
    try:
        _require_sync_access()
        request_scope = None
        if request_id:
            # Frappe v15 runs the worker as the enqueuing API user.
            request_doc = _require_request_access(request_id, lock=True)
            _require_claim_owner(request_doc)
            if not batch_id:
                frappe.throw("Batch ID is required")
            batch = frappe.db.get_value(
                REQUEST_BATCH_DOCTYPE,
                {"parent": request_id, "parenttype": REQUEST_DOCTYPE, "batch_id": batch_id},
                ["name", "status", "payload_digest", "records_received"],
                as_dict=True, for_update=True,
            )
            if not batch:
                frappe.throw("Attendance batch was not registered")
            _verify_batch_payload(batch, records)
            if batch.status in {"Completed", "Partial", "Failed"}:
                return {"batchId": batch_id, "results": [], "duplicate": True}
            _validate_request_for_upload(request_id)
            request_scope = _request_scope(request_doc)
            authorized_batch = True
            _set_batch_status(request_id, batch_id, "Processing")
        for record in records:
            # A cancelled document or invalid record must not roll back the
            # successful attendance changes for the other 499 records.
            frappe.db.savepoint("atsync_record")
            try:
                results.append(_create_or_update_attendance(record, request_id=request_id, request_scope=request_scope))
            except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
                # A deadlock can invalidate the whole database transaction.
                # Let the outer handler roll it back and report the batch.
                raise
            except Exception as exc:
                frappe.db.rollback(save_point="atsync_record")
                safe_record = record if isinstance(record, dict) else {}
                results.append(
                    {
                        "status": "failed",
                        "reason": str(exc)[:1000],
                        "employeeNo": safe_record.get("employeeNo"),
                        "recordId": safe_record.get("recordId"),
                    }
                )

        if request_id and batch_id:
            _record_batch_success(request_id, batch_id, records, results)
            _refresh_request_status(request_id)

        return {"batchId": batch_id, "results": results}
    except Exception as exc:
        frappe.db.rollback()
        if authorized_batch:
            # Reacquire the request after rollback; don't overwrite a terminal
            # receipt if a concurrently retried worker finished meanwhile.
            frappe.get_doc(REQUEST_DOCTYPE, request_id, for_update=True)
            status = frappe.db.get_value(REQUEST_BATCH_DOCTYPE, {
                "parent": request_id, "parenttype": REQUEST_DOCTYPE, "batch_id": batch_id,
            }, "status", for_update=True)
            if status in {"Queued", "Processing"}:
                failed_employee_numbers = [
                    record.get("employeeNo") for record in records
                    if isinstance(record, dict) and record.get("employeeNo")
                ]
                _record_batch_failure(request_id, batch_id, failed_employee_numbers, str(exc))
                _refresh_request_status(request_id)
                frappe.db.commit()
        raise


def _set_batch_status(request_id: str, batch_id: str, status: str) -> None:
    batch_name = frappe.db.get_value(
        REQUEST_BATCH_DOCTYPE,
        {"parent": request_id, "parenttype": REQUEST_DOCTYPE, "batch_id": batch_id},
        "name",
    )
    if batch_name:
        frappe.db.set_value(REQUEST_BATCH_DOCTYPE, batch_name, "status", status, update_modified=False)


def _record_batch_success(request_id: str, batch_id: str, records: list, results: list) -> None:
    batch_name = frappe.db.get_value(
        REQUEST_BATCH_DOCTYPE,
        {"parent": request_id, "parenttype": REQUEST_DOCTYPE, "batch_id": batch_id},
        "name",
    )
    if not batch_name:
        return

    synced_count = 0
    failed_count = 0
    per_employee: dict[str, dict[str, int | str]] = {}

    for record, result in zip(records, results, strict=False):
        applied = _is_successful_record_result(result)
        if applied:
            synced_count += 1
        else:
            failed_count += 1

        employee_number = str(record.get("employeeNo") or "") if isinstance(record, dict) else ""
        if not employee_number:
            continue

        bucket = per_employee.setdefault(employee_number, {"found": 0, "synced": 0, "failed": 0, "error": ""})
        bucket["found"] += 1
        if applied:
            bucket["synced"] += 1
        else:
            bucket["failed"] += 1
            bucket["error"] = result.get("reason") or "Attendance record was not applied."

    for employee_number, counts in per_employee.items():
        row_name = _get_request_employee_row_name(request_id, employee_number)
        if not row_name:
            continue

        current = frappe.db.get_value(
            REQUEST_EMPLOYEE_DOCTYPE,
            row_name,
            ["records_found", "records_synced"],
            as_dict=True,
        )
        values = {
            "records_found": int((current.records_found if current else 0) or 0) + int(counts["found"]),
            "records_synced": int((current.records_synced if current else 0) or 0) + int(counts["synced"]),
        }
        if counts["failed"]:
            values.update({"failed": 1, "error_message": counts["error"]})
        frappe.db.set_value(REQUEST_EMPLOYEE_DOCTYPE, row_name, values, update_modified=False)

    frappe.db.set_value(
        REQUEST_BATCH_DOCTYPE,
        batch_name,
        {
            "status": "Completed" if not failed_count else ("Partial" if synced_count else "Failed"),
            "records_synced": synced_count,
            "records_failed": failed_count,
            "error_message": None if not failed_count else next(
                (result.get("reason", "")[:1000] for result in results if not _is_successful_record_result(result)),
                "One or more attendance records were not applied.",
            ),
        },
        update_modified=False,
    )


def _record_batch_failure(request_id: str, batch_id: str, employee_numbers: list[str], error: str) -> None:
    batch_name = frappe.db.get_value(
        REQUEST_BATCH_DOCTYPE,
        {"parent": request_id, "parenttype": REQUEST_DOCTYPE, "batch_id": batch_id},
        "name",
    )
    if batch_name:
        frappe.db.set_value(
            REQUEST_BATCH_DOCTYPE,
            batch_name,
            {"status": "Failed", "error_message": error[:1000]},
            update_modified=False,
        )

    for employee_number in set(employee_numbers):
        _mark_request_employee_failed(request_id, employee_number, error)

    frappe.db.set_value(REQUEST_DOCTYPE, request_id, "last_error", error[:1000], update_modified=False)


def _is_successful_record_result(result: dict) -> bool:
    if result.get("status") in {"created", "updated", "unchanged"}:
        return True
    if result.get("status") != "skipped":
        return False

    reason = result.get("reason") or ""
    return (
        reason in {"Holiday with no check-in/out", "Employee exempt from punching"}
        or reason.startswith("Existing attendance status is protected:")
    )


def _get_request_employee_row_name(request_id: str, employee_number: str) -> str | None:
    return frappe.db.get_value(
        REQUEST_EMPLOYEE_DOCTYPE,
        {
            "parent": request_id,
            "parenttype": REQUEST_DOCTYPE,
            "parentfield": "employees",
            "attendance_device_id": employee_number,
            "include_in_sync": 1,
        },
        "name",
    )


def _mark_request_employee_failed(request_id: str, employee_number: str, error: str) -> None:
    row_name = _get_request_employee_row_name(request_id, str(employee_number))
    if not row_name:
        return
    frappe.db.set_value(
        REQUEST_EMPLOYEE_DOCTYPE,
        row_name,
        {"failed": 1, "synced": 0, "error_message": (error or "Sync failed")[:1000]},
        update_modified=False,
    )


def _refresh_request_status(request_id: str) -> str:
    request_doc = frappe.get_doc(REQUEST_DOCTYPE, request_id)
    if request_doc.status in {"Completed", "Partial", "Failed"}:
        return request_doc.status
    selected_rows = [row for row in request_doc.employees if row.include_in_sync]
    batch_rows = list(request_doc.batches or [])

    if not request_doc.finalize_received:
        status = "In Progress"
    else:
        expected_batches = int(request_doc.expected_batches or 0)
        active_batches = [row for row in batch_rows if row.status in {"Queued", "Processing"}]
        if active_batches or len(batch_rows) < expected_batches:
            status = "In Progress"
        else:
            now = now_datetime()
            failed_rows = [row for row in selected_rows if row.failed]
            for row in selected_rows:
                if row.failed:
                    if row.synced:
                        frappe.db.set_value(REQUEST_EMPLOYEE_DOCTYPE, row.name, "synced", 0, update_modified=False)
                    continue
                frappe.db.set_value(
                    REQUEST_EMPLOYEE_DOCTYPE,
                    row.name,
                    {"synced": 1, "last_synced_at": now, "error_message": None},
                    update_modified=False,
                )

            failed_batches = [row for row in batch_rows if row.status in {"Failed", "Partial"}]
            if failed_rows and len(failed_rows) == len(selected_rows):
                status = "Failed"
            elif failed_rows:
                status = "Partial"
            elif failed_batches:
                # Even an unassigned/malformed record failure is not success.
                status = "Partial" if any(row.records_synced for row in batch_rows) else "Failed"
            else:
                status = "Completed"

    frappe.db.set_value(
        REQUEST_DOCTYPE,
        request_id,
        {
            "status": status,
            "completed_at": now_datetime() if status in {"Completed", "Partial", "Failed"} else None,
        },
        update_modified=False,
    )
    _update_request_counts(request_id)
    return status


def _update_request_counts(request_id: str) -> None:
    rows = frappe.get_all(
        REQUEST_EMPLOYEE_DOCTYPE,
        filters={"parent": request_id, "parenttype": REQUEST_DOCTYPE, "parentfield": "employees", "include_in_sync": 1},
        fields=["synced", "failed"],
    )
    total = len(rows)
    synced = sum(1 for row in rows if row.synced)
    failed = sum(1 for row in rows if row.failed)
    frappe.db.set_value(
        REQUEST_DOCTYPE,
        request_id,
        {
            "total_employees": total,
            "synced_employees": synced,
            "failed_employees": failed,
            "pending_employees": max(0, total - synced - failed),
        },
        update_modified=False,
    )


def _should_protect_existing_attendance(
    existing_status: str,
    owned_by_attsync: bool,
    leave_application: str | None = None,
) -> bool:
    """Keep HR-controlled leave states authoritative over device sync data."""
    if existing_status == "On Leave":
        return True
    if existing_status == "Half Day" and leave_application:
        return True
    return existing_status != "Absent" and not owned_by_attsync


def _set_if_field(doc, fieldname: str, value, allow_empty: bool = False) -> None:
    if not allow_empty and value in (None, ""):
        return
    if doc.meta.has_field(fieldname):
        doc.set(fieldname, value)


def _get_attendance_indicators(record: dict) -> dict:
    """Return HRIS-compatible punch status and late/early indicators.

    The sync client calculates the minute values from the device schedule. The
    server owns the Attendance semantics: a missing punch is explicit, and a
    late/early flag can only be true when its corresponding punch exists.
    """
    clock_in = record.get("clockIn")
    clock_out = record.get("clockOut")
    late_entry_in_minutes = max(flt(record.get("lateMinutes") or 0), 0)
    early_exit_in_minutes = max(flt(record.get("earlyMinutes") or 0), 0)

    return {
        "in_status": "" if clock_in else "Missing",
        "out_status": "" if clock_out else "Missing",
        "late_entry": bool(clock_in and late_entry_in_minutes > 0),
        "early_exit": bool(clock_out and early_exit_in_minutes > 0),
        "late_entry_in_minutes": late_entry_in_minutes,
        "early_exit_in_minutes": early_exit_in_minutes,
    }


def _get_datetime_value(value):
    if not value:
        return None
    return get_datetime(value)


def _get_time_value(value):
    if not value:
        return None
    return get_time(value)


def _get_overtime_minutes(record: dict) -> int | None:
    # Zero is an explicit correction, not a missing value. Preserve alias order.
    for key in ("overtimeMinutes", "overtime_minutes", "overtime_in_minutes", "overtimeInMinutes"):
        value = record.get(key)
        if value not in (None, ""):
            return value
    return None


def _get_shift_type(record: dict) -> str | None:
    shift_id = record.get("shiftId")
    if shift_id is not None:
        shift_name = frappe.db.get_value("Shift Type", {"shift_id": shift_id}, "name")
        if shift_name:
            return shift_name
    return record.get("shiftName")


def _derive_status(record: dict, employee: str | None, shift_type: str | None) -> str:
    exception = record.get("exception")
    if isinstance(exception, str) and "leave" in exception.lower():
        return "On Leave"

    attendance_date = record.get("workDate")
    clock_in = record.get("clockIn")
    clock_out = record.get("clockOut")
    if (
        employee
        and attendance_date
        and _is_holiday_for_employee(employee, attendance_date, shift_type)
        and not clock_in
        and not clock_out
        and not exception
    ):
        return _get_holiday_status()

    if not clock_in and not clock_out and not exception:
        return "Absent"
    return "Present"


def _is_holiday_for_employee(employee: str, attendance_date, shift_type: str | None) -> bool:
    date_value = getdate(attendance_date)
    holiday_lists = set()
    try:
        employee_list = get_holiday_list_for_employee(employee, raise_exception=False)
    except TypeError:
        employee_list = get_holiday_list_for_employee(employee, False)

    if employee_list:
        holiday_lists.add(employee_list)

    if shift_type and frappe.get_meta("Shift Type").has_field("holiday_list"):
        shift_list = frappe.db.get_value("Shift Type", shift_type, "holiday_list")
        if shift_list:
            holiday_lists.add(shift_list)

    return any(is_holiday_in_list(holiday_list, date_value) for holiday_list in holiday_lists)


def _get_holiday_status() -> str:
    status_field = frappe.get_meta("Attendance").get_field("status")
    if status_field and status_field.options:
        options = [option.strip() for option in status_field.options.split("\n") if option.strip()]
        if "Holiday" in options:
            return "Holiday"
    return "Present"
