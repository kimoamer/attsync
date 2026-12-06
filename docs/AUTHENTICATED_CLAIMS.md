# Authenticated request ownership

A newly claimed Attendance Sync Request is bound to the API user that
claimed it, not a caller-supplied user name. Registration, finalization,
receipt polling and queued workers check the owner under the request lock.
Use a dedicated API user/token for each ZK installation with its own
Company/Employee permissions. Shared credentials represent one identity;
this does not cryptographically identify physical devices. Unclaimed Ready
requests cannot accept request-aware uploads. Existing unowned terminal
receipts remain compatible; drain old workers before migration and review
unowned In Progress requests instead of guessing their owner. Reset without
batches clears ownership. Saved request actions reload the database record;
normal form saves cannot rewrite approved scope or receipts. No change to
the ZK payload or dependency on HRIS. Real MariaDB and role tests still
required, including old queue migration and dedicated device identities.
