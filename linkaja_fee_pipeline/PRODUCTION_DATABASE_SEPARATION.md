# LinkAja Production Database Separation Plan

## Status

**The reconciliation audit and gross daily fee update are implemented in this
worktree; neither is deployed.**
The authorized isolated replay on 2026-11-26 rewrote the shared LinkAja
worksheet, but its values matched the pre-run digest and its tab was retained.
No production deployment was performed by this change. The user-reported
2026-12-01 failure occurred before the persistence transaction committed; the
workflow runs schema migrations separately before persistence, so any pending
migration from that run must be checked independently.

## Production Configuration Check (2026-12-01)

The `prod` SSH profile reached the production host for read-only inspection.
Secret values were not printed or copied.

- The remote daily workflow source references `LINKAJA_DB_*` and the intended
  shared LinkAja spreadsheet.
- A sanitized check found the five `SECRET_LINKAJA_DB_*` names and
  `SECRET_GCP_SA_KEY`; the encoded database-name value matches `linkaja`.
- The registered Kestra flow revision, decoded connection values, live
  `current_database()`, database catalog, applied schema version, grants, and
  backup/restore state were not verified.

## 2026-12-01 Cell Fee Reconciliation Failure

The reported error was for cluster `422180`, report date `24/10/2026`, metric
`DIGIPOS B2B TRANSFER IN CLUSTER FEE`. The persistence code compared the cell sum
with the cluster total and failed before `connection.commit()`. The current raw
replacement and audit inserts in that transaction therefore roll back; the
downstream Sheet task does not run for that execution. Because the flow runs
migrations first, check the migration ledger before concluding that the entire
execution made no database changes.

At the time of the 2026-12-01 investigation, the failed data directory was not
available in this worktree or under the production project path, so the exact
transactions and amount delta could not be examined. The files later became
available locally and were replayed on 2026-12-02, as recorded below. The new
migration and non-blocking `UNRECONCILED` behavior in this worktree have not
been applied to production.

A fresh tmpfs-only PostgreSQL integration test reproduces the same mismatch
shape (cluster total 20, cell total 0, difference -20) for `422180` on
2026-10-24. It verifies that raw persistence and the `UNRECONCILED` audit row
commit together. It is synthetic, does not touch Google Sheets, and is not a
replay of the production CSV.

## Exact Failed-Run CSV Replay (2026-12-02)

This is historical evidence from the pre-gross daily formula. The exact three
manifest inputs were replayed twice through a temporary Kestra
`v1.3.26` clone using only the validation and PostgreSQL persistence tasks. The
replay database was `linkaja_replay_test_20261202`, separate from both the
existing `linkaja` database and the integration-test database. All six
executions succeeded; the first pass applied migration 014 and the follow-up
pass applied migration 015. The database is now at schema 15 with 135,233
current raw rows, three current loads, and three superseded loads. The audit
table retains 108 rows across both passes; its current view exposes 54 rows (48
`RECONCILED`, 6 `UNRECONCILED`/`TOTAL_MISMATCH`). All stored file SHA-256 values
matched the failed-run manifest. The six mismatches, including the reported
`422180` / 2026-10-24 case, are listed in the canonical
[LinkAja README](README.md#exact-failed-run-csv-replay-2026-12-02).

The analysis traced the 20 missing cell counts under the old formula to active completed in-cluster
transactions with one source row each: `Fee` is absent, `Parent Organization`
is the cluster, and `Organization` identifies the child cell. The old cluster
calculation counted the scenario at Rp20 per active transaction, while the old
cell query required positive `Fee` and mapped via `Parent Organization`. The
gross daily implementation recorded in the README replaces that formula; this
historical test database still contains the old replay results.

| Cluster | Source rows | SHA-256 |
|---|---:|---|
| 422040 | 40,981 | `ac6a50c95b81175484dc0b65dda4a7216e399820260ca825e0bf94a5acf9ed90` |
| 422140 | 26,806 | `f58b0ac754125330011c01217a49b61b04be973b268fa3cff36bd7ec022c47c4` |
| 422180 | 67,446 | `c9971f297a49e75cda57d111f82b4a68ccaa63f8a06b876dd7edc4c98e3f8764` |

The temporary flow omitted the Google Sheets task and did not call Google APIs.
The full LinkAja suite passed 108 tests with zero skips against the separate
`linkaja_integration_test_20261202` database. Both test databases remain on the
local replay PostgreSQL service. The runtime dependency manifest was unchanged;
the current package source was overlaid on the cached runtime because the full
Dockerfile build was not completed with network access disabled.

This is local behavior evidence only. The registered production revision, live
`linkaja` catalog/schema, grants, and backup state remain unverified. No
production migration or deployment occurred.

## Gross Daily Fee Validation (2026-12-05)

The current worktree calculates daily Rp200 gross expected fees from completed
original transactions whose aggregated Purchase Account credit is positive and in-cluster amounts
as the sum of recorded Fee values on completed original source rows. Daily
results do not deduct reversals; the monthly calculation is unchanged. Blank
in-cluster fees are not imputed and the execution result reports original
transactions with no recorded Fee. No schema migration was needed.

All 32 October files, including 1,414,227 source rows, were loaded into the
dedicated local database `linkaja_oct_gross_test_20261205` using the current
PostgreSQL persistence function. The current calculations matched all 248
cluster-date totals and the full cell layout in the local October Excel
reference: Rp49,512,000 gross expected out-cluster and Rp8,438,820 recorded
in-cluster; 20 originals had no recorded in-cluster Fee. Current audit results
were reconciled for both fee metrics, and no monthly snapshots were written.
This was not a Kestra server execution and made no Google Sheets calls or
writes. The full LinkAja suite passed 110 tests with zero skips; checked-in
flows validated with Kestra 1.3.26. Production remains untouched.

## Isolated Two-Pass Replay Evidence (2026-11-26)

- The retained local Kestra/PostgreSQL volumes were used with the isolated
  `linkaja_test` database at schema version 13. Eight cluster CSVs covering
  2026-10-01 through 2026-10-10 were each run twice; all 16 daily executions
  completed validation, persistence, and Sheet writing successfully.
- Current raw storage remained at 462,430 ledger rows and 297,113 distinct
  `(cluster_id, transaction_id)` identities; the current view had no duplicate
  identities. The monthly snapshot and refresh audit remained empty.
- Append-only history grew by 918,178 ledger-version rows and 589,808 impact
  rows, as expected for two new source generations. Each input file had one
  current generation afterward.
- The existing shared workbook retained both `LinkAja` and `Sheet75`; its 180
  cell/date keys had no duplicates and the value digest was unchanged.

This verifies identical-file replay against an isolated database, not production
database selection, secret provisioning, full-month source completeness,
corrected-file deletion semantics, or monthly finalization. It is not a
production canary and does not establish that the `linkaja` database is ready.

## Target Architecture

Keep one PostgreSQL instance and existing Postgres volume. FinPay remains in
`finpay`; LinkAja targets a separate logical database named `linkaja`. The current
worktree's daily and monthly workflows use `LINKAJA_DB_*`; deploying that change
will move the LinkAja workflow off `finpay`. Schema migrations create tables only
inside the database selected by the workflow DSN.

This preserves instance-level resources but not cross-database data continuity.
Per the latest direction, the initial rollout provisions the LinkAja schema only;
it does not copy rows from `finpay`. Existing LinkAja history, if present in
`finpay`, remains there, and `linkaja` reporting starts with post-cutover loads.
The live catalog is unverified. If historical continuity is required instead,
stop and approve a separate transfer/replay plan before switching the writer.

## Production Preflight (Read-Only)

Before deploying the current LinkAja workflow/image, verify the database selected
by the **registered Kestra flow revision**. The latest remote source file
references `LINKAJA_DB_*`, but do not infer the registered revision or active
database from the file or `.env_encoded` alone.

```sql
BEGIN READ ONLY;
SELECT current_database(), current_user, current_setting('server_version');
SELECT to_regclass('public.linkaja_schema_migrations') AS migrations_table,
       to_regclass('public.linkaja_raw_transactions') AS raw_table,
       to_regclass('public.linkaja_transactions_current_v') AS current_view,
       to_regclass('public.linkaja_daily_fee_reconciliations') AS fee_reconciliation_table,
       to_regclass('public.linkaja_daily_fee_reconciliation_current_v') AS fee_reconciliation_view;
ROLLBACK;
```

If the migration table exists, separately read its latest version and bounded
aggregate row counts. Production catalog checks are still pending because the
SSH policy denied container execution and host `psql` is unavailable. Do not
claim the `linkaja` database exists or contains data until these checks are
recorded.

## Cutover Plan

1. Confirm the SSH host and Compose project are the intended production
   environment. The observed project name contains `local`, and a `dev`-tagged
   FinPay task container was present.
2. Run the read-only preflight through the registered LinkAja flow's actual DSN.
   Confirm the current database identity, LinkAja relations, migration version,
   and aggregate row counts.
3. Treat this rollout as schema-only/fresh-start per the current direction. Record
   the cutover date and history boundary; do not claim prior `finpay` reports are
   present in `linkaja`.
4. Take an external, checksum-verified backup and test its restore before any
   production data or role change.
5. If `linkaja` and its role already exist, do not run the shared provisioner;
   apply only the LinkAja schema migrations after the target is verified. The
   current Compose project has no LinkAja-only provisioner. If the database or
   role is missing, obtain a scoped DBA operation or add and review a dedicated
   provisioner. Do not run `finpay-db-provision` for a LinkAja-only change: it
   reapplies passwords and ownership for FinPay and other databases too.
6. Verify the decoded `LINKAJA_DB_*` Kestra secret values and the target
   pipeline role's connection and schema privileges. The sanitized 2026-12-01
   check confirmed secret names and the `linkaja` database-name value, but not
   the connection, role grants, or actual database state. Never print secret
   values; the Kestra password must match the Docker secret used by the
   provisioner.
7. No history transfer is included in this schema-only rollout. If that scope
   changes, inventory exact LinkAja relations, dependencies, owners, grants, and
   sequences; take a custom-format backup and test a reviewed restore/replay in
   a disposable clone. Do not use the former wildcard `pg_dump | psql` example;
   it was not tested and is removed.
8. Build/publish the reviewed image and update only the LinkAja flow definitions.
   The Compose `finpay-reporting-flow-deploy` service updates both FinPay and
   LinkAja namespaces; do not use it for a LinkAja-only release unless the
   FinPay flow update is also intended.
9. Run a dry-run canary and then one approved database/Sheets canary. Compare
   schema version, source-load/current row counts, dates, fee totals, and the
   persisted reconciliation status. Keep the currently registered flow active
   until the canary passes.

## Current Worktree Status

- The worktree DSN helper and daily/monthly flows use `LINKAJA_DB_*`.
- Migration 014 records daily cell-versus-cluster totals and status. A mismatch
  is non-blocking; raw persistence and its reconciliation audit commit together.
  The Sheet renderer and layout are unchanged; daily values follow the gross
  raw-fee calculation.
- Migration 015 makes the current audit view follow the latest audit write when
  an existing load is reprocessed. A runtime used after either migration must
  recognize all migration versions recorded in the database.
- The isolated two-pass replay is recorded above. The production configuration
  check on 2026-12-01 confirmed secret names and the encoded database name only;
  it did not verify credentials, database contents, grants, migration version,
  registered Kestra revision, backup, or cutover.
- The exact failed-run inputs were replayed locally on 2026-12-02; see the
  section above. No production migration or deployment of this update was
  performed, and no production Google Sheet task was run.

## Rollback

Keep the currently registered LinkAja flow revision and its verified database
target intact until the schema-15 canary passes. A runtime restored after a
migration must include the complete migration history through the database's
current version; a pre-014 or pre-015 image will reject an unknown applied
version. If the canary fails after migration, keep a schema-compatible runtime
and the audit data. Do not automatically fall back to `finpay`, run an
unreviewed down-migration, or remove/overwrite source data. Returning to an
older schema requires a separately approved, verified backup-restore plan.
