# FinPay Agent Guide

Own only `finpay_pipeline/**` and related FinPay tests. Read
[`README.md`](README.md) for current workflows, input/data contracts, and pending
features. Keep `finpay_cluster/` (previous-format) and `finpay_cluster_cell/`
(cell-format) implementation and entry points independent. Each project owns its
own copy of financial helpers; preserve their current behavior when separating them.

## Change Rules

- Keep imports project-local: implementation, tests, and workflow scripts use modules or entry points from their owning `finpay_pipeline.finpay_cluster` or `finpay_pipeline.finpay_cluster_cell` subpackage. The `finpay_pipeline/` root is namespace-only; do not add a root `__init__.py`, function exports, per-module aliases, or `pipeline.py`/`pipeline_refactored.py` wrappers. Cell-format is the active reporting project; legacy workflow completeness is not a release gate for cell-only changes. Preserve flow IDs, task artifacts, images, and secret names.
- Keep source validation and computation free of clients. Reporting dry runs must not connect to PostgreSQL, Google, or Telegram; acquisition dry runs still contact DigiPOS.
- Preserve raw labels, exact IDs, monetary values, and `Remarks`; write diagnostics to `unusual_reason`. Run unusual detection before calculation deduplication; unusual does not always mean excluded.
- Preserve effective-date family policy and the exact raw-RECHARGE standalone SELLTHRU exception described in the README. New labels or remark-dependent rules require source characterization and regression coverage; DISBURSEMENT remains label-authoritative in v5 and cell summaries.
- Keep immutable source generations and ledger rows append-only. Treat [`PRODUCTION_REPLICATION.md` Section 6.1](PRODUCTION_REPLICATION.md#61-one-time-development-reset-exception) as a historical record only; it grants no current or future authorization. Before any reset, repair, or destructive cleanup, require fresh, explicit authorization from the current user for the exact target, scope, operation, and backup plan; any no-backup exception also requires fresh, explicit current-user authorization. Current data and reports remain idempotent by cluster/cell/report date; incomplete acquisition must never clear current data.
- Keep daily, monthly, and cell migrations separate. Retain the legacy compatibility initializer; new schema changes need explicit migration, backfill, compatibility, and rollback decisions. FinPay pipeline workflows target `finpay_txn` through `FINPAY_TXN_DB_*` Kestra secrets, mapped to the package's `FINPAY_DB_*` runtime environment. `finpay` remains the shared Top-Up/Telegram database. The Compose-provisioned `finpay_txn` role is also the database owner and is reused at runtime; the grants do not remove owner-level privileges. Migrations 004/005 are historical `finpay` migrations; do not apply them to `finpay_txn`. Use the target-guarded 006 finalization migration for the fresh transaction database. Do not persist source `No` or introduce surrogate IDs.
- Bulk persistence preflights every member, uses a bounded checksummed cohort spool, and uses COPY only for new generations inside the existing per-cluster transaction. Preserve source-position order and duplicate rows.
- Cell-day and range persistence replace only selected complete date/cell cohorts while retaining prior source generations and ledger rows append-only. After all selected data is persisted, publish only requested date blocks from database history. Locate each block by `REPORT DATE` in column A and append or replace that date without rewriting other dates. Reassert the shared headers and Summary opening row from the same database-derived matrix. SALDO and MANDIRI are formulas; each cell's Cash MANDIRI DEBET formula derives from the next date's raw `CASHOUT APOLLO` KREDIT, located by its displayed `TRANSFER MASUK DARI FINPAY` row, and displays `PENDING NEXT DAY` when unavailable. Only these per-cell Cash MANDIRI Summary cells are temporarily editable by configured Finance editors; a manual Sheet edit replaces the formula and remains Sheet-only until that date is republished, when the DB-derived formula is restored. It does not alter PostgreSQL or reversal calculations. Programmatic `manual_values`/reset inputs, publication snapshots, and write-state rows remain unsupported. Bulk validates complete persisted history for calculation but publishes only the requested dates.
- Cell targets resolve by pinned spreadsheet ID or unique exact spreadsheet title. A missing pinned ID fails closed; name-only configuration creates the workbook if absent. Preflight creates missing exact account/role tabs, preserving configured worksheet IDs when supplied. A newly created workbook is shared only with the configured Finance editors; existing workbook sharing is unchanged.
- Maintain full-sheet managed protection for each computed tab. Each base alias Summary tab is the detail-facing view (not a separate `Detail` role); only each cell-code block's per-date `CASH:cash:MANDIRI` DEBET cell is Finance-editable, protected by a strict per-cell range. Keep detail/total MANDIRI calculations and every other role locked. Add strict input protections only for the requested date; on a rewrite/rerun replace only that date's protections and preserve all other dates. A valid legacy per-row MANDIRI protection on a non-target date is preserved as historical coverage; the requested date alone is migrated. Refresh protection metadata under the publication lock, validate non-target protection state before writing, and fail closed on drift or ambiguous duplicate parent protections in the date-block publisher rather than repairing history-wide. Preserve the legacy display-only writer's duplicate-parent cleanup. Update the computed protection only when its policy or exception list changes. Preserve unmanaged protections and workbook sharing.
- Keep date-block writes sequential and retain the existing API pacing, Kestra retry/backoff policies, and 30-second cohort pause. DB advisory locks are transient process exclusion only; do not persist publication state. Each workflow execution is independent and derives persistence/publication from its inputs, persisted business data, and current target metadata. Precompute and size-check every planned date batch before the first Sheet mutation; reject an oversized plan with zero writes. Each date's row mutations, values, formulas, spacer formatting, and date-scoped protection changes across the four roles share bounded `spreadsheets.batchUpdate` requests; targeted grid-data and metadata-only readbacks verify the written blocks, spacer fill, and complete protection ranges. Mutation requests are not retried by the HTTP adapter.
- Queue or reject overlapping legacy writes to the same spreadsheet/worksheet/date across entry points until a shared exclusion policy is tested. A green cell tab is not database completion confirmation.
- Keep cell publication separate from legacy targets and LinkAja calculations. Legacy invoice writing must repair the stable `LinkAja` reference worksheet before formulas use it.
- Preserve monthly cutoff, source coverage/fingerprint, exact-ID reversal, approval, and frozen-snapshot gates. A daily backfill is not monthly/Odoo publication approval.
- Keep nested runtime packages included explicitly in their owning Dockerfiles. All FinPay images share `requirements.txt`; update the [monorepo dependency matrix](../docs/dependencies.md) when it changes. Credentials remain Kestra secrets. Workbook and role-tab creation is limited to the exact configured title/aliases; sharing changes only when the workflow creates a new workbook and only for configured Finance editors. Deployment remains a separate approval.
- Keep cell target defaults empty. Resolve a destination from explicit flow variables/Kestra secrets; require writer and Finance editor identities, but no legacy workbook ID. When Sheets output is disabled, persistence remains independent of Google clients. Reporting dry runs do not connect to Google or PostgreSQL.

## Checks

Use Python 3.11 and the owning cached runtime. For cell-only changes, run the
`finpay_cluster_cell` offline suite; run legacy v5 workflow tests when changing
`finpay_cluster`. Validate changed flows with pinned Kestra `v1.3.26` when
available. Check imports against the owning subpackage, then run the focused
regressions and active cell suite plus `git diff --check`. Report actual
executed/skipped counts and unavailable lint, native execution, image-build, or
live-service checks; missing dependencies are not a pass. Keep execution-result
logs out of maintained operating docs.

Before runtime edits, checks, live data access, or builds, follow the relevant
[architecture](../docs/architecture.md), [validation](../docs/validation.md),
[security](../docs/security.md), [dependency](../docs/dependencies.md), and
[ownership](../docs/agent-lanes.md) rules. Preserve unrelated work; coordinate
root/shared infrastructure changes with the integrating owner.

For image release, CI/CD, or production commissioning, follow
[production replication](PRODUCTION_REPLICATION.md). Its procedure does not grant
authorization beyond its stated scope for deployment, resets, or sharing changes
to an existing workbook.
