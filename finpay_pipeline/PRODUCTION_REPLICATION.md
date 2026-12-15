# FinPay Production Replication

This package-level path remains as a compatibility index. Current release
instructions are grouped by project:

- [Cell-format build, commissioning, and recovery](finpay_cluster_cell/docs/production-replication.md).
- [Legacy v5 release notes](finpay_cluster/docs/production-replication.md).
- [Legacy reversal/monthly plan](finpay_cluster/docs/reversal-monthly-implementation-plan.md).

The historical records below are retained for existing references. They document
past approvals only; they do not authorize current or future live actions. Apply
the current [security and data-safety rules](../docs/security.md) to every new
operation. Section numbers mentioned inside the historical record refer to the
original procedure edition.

## 6. Canary And Acceptance

### 6.1 One-Time Development Reset Exception

Historical record only. This section preserves the approval, safeguards, scope,
and no-backup instruction for one development-state disposal. The approval and
instruction applied only to that operation; this record grants no present or
future authorization and establishes no current no-backup instruction or waiver.
The details below describe historical approved conditions, not an execution
procedure. Any new operation requires fresh, explicit current-user authorization
under the current rules, with any no-backup exception expressly included.

At the time, the user explicitly approved this one-time exception, including
removal of the existing `UNKNOWN` operation and publication/source history. It
overrode only the development-test restrictions in Sections 1, 4.2, and 6; it was
not a production canary, release, or reusable reset authorization.

The documented operation was a controlled disposal of one development test state,
not an application recovery path. Normal source-generation/ledger append-only and
publication recovery rules remain unchanged for application behavior and every
other target.
For that disposal, the user also explicitly instructed that no new development
data backups be created. This historical instruction waived the backup/restore
prerequisites in Section 4 step 3, the pre-provisioning backup in Section 1 step 5,
and the linked security guide only for that exact confirmed development state. It
is not a no-backup instruction for any later operation. The discarded state was
not guaranteed recoverable. Existing backups made before that instruction were
not removed by the exception. Production and all other resets remained subject to
their backup and evidence-retention requirements.

- Database scope and guard: The approval covered `finpay`, schema `public`, only
  after connection preflight established that the endpoint was the intended
  development instance and not production. Each destructive SQL transaction was
  required to abort unless `current_database() = 'finpay'` and the selected schema
  was `public`; application preflight did not replace this SQL guard. The approval
  excluded `finpay_txn`, `linkaja`, and `kestra`.
- Workbook scope: The approval required the exact user-approved ID to be supplied
  from the private, mode-restricted execution profile and verified by live
  metadata. Before any Sheet write, the procedure required independent evidence
  from a trusted environment inventory or explicit owner confirmation that the
  workbook was a non-production development/test copy. Without that evidence, or
  if the file was the production workbook, the run was to stop; production writes
  remained subject to ordinary production-canary approval and gates. The
  non-production copy was also required to match `Monitoring Finpay (MMPP & GMM)`;
  a title mismatch blocked the run. The ID was not to be stored in this tracked
  document or public logs.
- Data scope: The approval covered daily cell reporting for `2026-10-01` through
  `2026-10-25` inclusive, for all eight configured clusters (`412110`, `422010`,
  `422040`, `422090`, `422100`, `422140`, `422180`, and `422220`).
- Deletion controls: Before deletion, the procedure required an in-memory allowlist
  of exact source-generation and calculation IDs, cluster/cell/date keys, source
  fingerprints, and selected current rows. For every selected publication epoch,
  it required recording the exact `(cluster_id, target_id, epoch)`, range, status,
  error, confirmed chunks, `snapshot_fingerprint`, and canonical snapshot hash.
  The live key sets and recorded values had to match in the guarded transaction;
  deletion was limited to those exact rows and their FK children. Any extra or
  missing row, changed fingerprint/status, unexpected status, or `IN_FLIGHT` state
  would have blocked the reset. The procedure prohibited persisting this dev data
  as a new receipt or backup and prohibited date-only predicates from widening
  deletion beyond the in-memory allowlist.
- Data removal scope: The approval covered possible removal of only the selected
  cell source generations, ledger, calculations, current selections, dirty dates,
  publication snapshots/date rows, and manual-reset records for the selected
  clusters and inclusive date range. Configuration provenance was to remain unless
  reset preflight proved replacement necessary. A selected publication epoch
  starting before October 1 or ending after October 25 would have blocked the
  reset; partial removal of an out-of-range publication snapshot was excluded.
- Target-operation scope: The target-operation table had no date key. Removal was
  limited to a row for the approved workbook ID with exactly
  `cluster_id=422180`, `status=UNKNOWN`, `error_class=APIError`, and the captured
  `operation_id` and `started_at`, provided the in-memory preflight found exactly
  one such row. This was the only target-operation row in scope. Any mismatch,
  additional row, or `IN_FLIGHT` state would have blocked the reset; its complete
  row fingerprint was to be compared in memory.
- Worksheet and data boundaries: The approval permitted creation of at most 32
  expected alias-named role tabs confirmed missing at preflight. It excluded
  deletion or rewriting of pre-existing worksheets, workbook-sharing changes, and
  modifications to non-cell tables, other schemas, other destinations, or records
  outside the stated clusters/date range.

The historical procedure required all writers and active executions to be
quiescent; database, host/instance, role, and schema checks were to be completed
without printing credentials, and exact before-state counts and target identities
were to be compared in memory. The contemporaneous no-backup instruction
prohibited a new database dump, workbook snapshot, data archive, or backup fixture
for that run. Retention was limited to normal workflow operational records/artifacts
and sanitized counts/status needed to report execution. Pre-existing worksheet
state and sharing were to be compared in memory and remained outside the mutation
scope. Failed or ambiguous publication was to be retained for reconciliation,
not blindly retried or rolled back; restoration of the discarded state required
separate approval.

The historical procedure specified a transactionally guarded reset with exact
target predicates, FK-safe delete order, and asserted before/after counts. It
prohibited blanket `TRUNCATE`, deletion of other targets, and continuation after
unexpected state. The image scope was limited to uniquely tagged local test images
from the reviewed source snapshot; release tags were not to be overwritten and
images were not to be published. The approved procedure called for one run of the
full inclusive range. A failed or ambiguous stage would have stopped the run;
only normal workflow outputs and sanitized execution status were to be retained,
not a new receipt, archive, or backup. Another reset or destructive retry required
fresh approval. The prescribed independent verification covered all 200
cluster/date cohorts and 450 cell-days, database source/current/calculation
consistency, four-tab values and evaluated formulas, publication markers and
fingerprints, protections, and unchanged pre-existing worksheet metadata/content
and workbook sharing. The historical approval did not authorize a scheduler,
production deployment, commit, push, or registry publication.

### 6.2 One-Time 2026-11-15 Development Reset Authorization

The full historical record is retained in the
[cell-format production guide](finpay_cluster_cell/docs/production-replication.md#62-one-time-2026-11-15-development-reset-authorization).
It was limited to the confirmed non-production stack and workbook and authorizes
no later reset or live operation.

## Local Bulk Canary Result

Historical evidence is retained in the
[cell-format production guide](finpay_cluster_cell/docs/production-replication.md#local-bulk-canary-result).
It is not production approval or authorization for a new live Sheet mutation.
