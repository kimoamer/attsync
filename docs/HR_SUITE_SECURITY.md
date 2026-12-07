# HR Suite: initial sync authorization boundary

The request API requires write permission on Attendance Sync Request; claims use
permission-aware request discovery, and status, upload and finalize require access
to the specific request/company. Workers recheck the request under the enqueueing
user (Frappe v15 background job behavior). Request uploads resolve only selected
employee/device IDs within the approved dates and company. Ambiguous legacy device
IDs are rejected. Attendance writes no longer bypass document permissions.

Existing ZK clients keep the same API paths, methods, response shapes and legacy
upload option. Configure their API user with only the required company, employee,
request and Attendance permissions. A read-only health endpoint, per-device claim
ownership, request immutability, paid-period guards, source normalization and
actual ZK/Windows/Bench acceptance remain separate work. A request with invalid
employee selections must be corrected/reset by authorized HR rather than silently
syncing other staff. No payroll formula or attendance status rule changed.

CI runs isolated API tests using dependency stubs; Frappe permission enforcement
and the database/worker concurrency behavior still need integration tests.
