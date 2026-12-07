# Receipt integrity and read-only health

The authenticated GET /api/method/attsync.api.health checks sync permission
without claiming or modifying an attendance request. New batch rows contain a
SHA-256 digest of the record array. Exact retries receive the original receipt
even when the request is closed; changed content under the same ID is rejected.
Legacy batches have only a count check, not proof of identity. Request workers
serialize on the request row and do not reapply terminal batches. This also
reduces lost counter updates. Actual cross-request same-day reconciliation,
multi-device claim ownership, MariaDB concurrency and old queued jobs are not
certified by isolated tests. Migrate schema before new workers; drain old
queues before deployment. No new DocType.
