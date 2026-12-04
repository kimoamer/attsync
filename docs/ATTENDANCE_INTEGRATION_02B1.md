# Phase 02B.1 — HRIS source normalizer

When HRIS is installed, AttSync requires exactly one shared source-normalizer
hook. It uses ERP shift, hours, before/after overtime, late/early and punch
indicators from that service, before the existing penalty/OT hooks. Device
exception text remains informational and device-calculated minutes cannot
override the shared policy. Standalone sites keep the original calculation
path; this is not an independent HRIS payroll engine.

No new DocType or fields. Install the paired HRIS branch before enabling the
updated AttSync worker. If a summary is inadequate (every-pair mode, conflicting
shift mapping, out-of-window punch), the worker reports the row failure via
the existing record savepoint. Exempt staff and no-punch holidays are successful
no-ops; approved leave needing review and disappearance of previously worked
holiday punches are not counted as successful writes.

Exact cross-request replay detection is still pending. Do not use raw payload
hashes alone: the same input can require new policy results after a shift,
approved time off, mission, or penalty policy changes. No merge, production
migration, or Windows/Bench acceptance is implied by these standalone tests.
