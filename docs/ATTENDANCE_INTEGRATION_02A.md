# Phase 02A — HRIS attendance integration

New events before_update / after_update supplement the existing insertion hooks.
HRIS owns approved processes, penalties and overtime reconciliation; AttSync
does not implement these business rules. The existing record savepoint covers
the complete update. Existing attendance is row-locked before modification.

The attsync_attendance_period_guard hook delegates payroll protection to HRIS.
Without HRIS, a submitted native Salary Slip covering the date blocks writes.
Sites that have HRIS but lack the new hook must upgrade both apps before sync.
Blocked records fail with a correction message rather than altering payroll.
No new DocTypes or automatic financial entries. Explicit zero overtime values
are preserved, and cleared source exceptions no longer leave stale text.

Remaining acceptance: real Frappe transactions and permissions; concurrent
salary submission; true idempotency; authoritative working-hours and before/after
overtime normalization; closed-period handling on all other input paths; ZK
Windows/SQL compatibility. This commit does not infer worked hours from only
two punches or classify new approved leaves.
