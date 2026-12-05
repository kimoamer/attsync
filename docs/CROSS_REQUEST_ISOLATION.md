# Cross-request writer isolation

AttSync now takes an Employee row lock before the active Attendance locking
read. That makes the first insert and subsequent updates serialize across
different AttSync requests, even before an Attendance exists. It also rechecks
company/device mapping after waiting for the lock. Multiple active attendance
rows require review instead of an arbitrary update. An existing AttSync record
identity cannot be replaced by another identity, even if marked Absent.
This preserves the native unowned Absent correction path. A deadlock or lock
timeout aborts the batch transaction instead of rolling back an invalid
per-record savepoint. Drain existing workers before rollout.

This change does not certify native HRMS attendance vs AttSync races, ordering
of different employee locks in large batches, or real MariaDB concurrency.
Identical source summaries can still be reevaluated when HRIS policy has changed;
do not implement a raw-hash-only skip. Effective-state replay suppression and
per-device claim ownership remain gates. No schema or core app changes.
