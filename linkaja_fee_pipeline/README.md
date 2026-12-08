# LinkAja Workflow and Calculation Guide

This document is the user-facing operational reference for the LinkAja
pipeline. It explains how the current daily and monthly workflows load CSV
exports, build PostgreSQL facts, calculate fees, handle reversals, expose
database-backed report results, and freeze a monthly close.

The approved read-only Taipy architecture, complete column lineage, report
contracts, schema suitability assessment, and delivery sequence are in
[`docs/dashboard-plan.md`](docs/dashboard-plan.md).

The reproducible July source-bundle result and finance-readiness assessment are
in [`docs/evidence/july-2026-workflow-replay.md`](docs/evidence/july-2026-workflow-replay.md).

The forward-looking daily-evidence and monthly-finalization hardening plan is in
[`LINKAJA_DAILY_MONTHLY_REVERSAL_PLAN.md`](LINKAJA_DAILY_MONTHLY_REVERSAL_PLAN.md).

The source export is an account ledger, not one row per business transaction.
One transaction can have one or more ledger rows because LinkAja reports the
movement of each affected account. All calculations therefore start by
preserving ledger rows and then aggregating to transaction grain.

Do not expect a simple grouping by `Finalized Date` and `Transaction Scenario`
to reproduce the next withdrawal amount. Withdrawals follow their own posting
time and may span weekends, adjustments, late postings, and reversals.

## Workflow Inventory

| Workflow | Kestra ID | Purpose |
|---|---|---|
| `workflows/linkaja_fee_pipeline.yml` | `linkaja_fee_pipeline_v1` | Daily CSV ingestion, live database calculation, and downloadable Kestra result artifact. |
| `workflows/linkaja_monthly_materialization.yml` | `linkaja_monthly_materialization_v1` | Manual preview/publication of one frozen cluster-month snapshot plus downloadable daily raw and unresolved-reversal analysis. |

Both workflows run the `linkaja-fee-pipeline:3.11` image and import their
public functions from the `linkaja_fee_pipeline` package. The package-local
`linkaja_pipeline.py` facade remains for compatibility callers.

The `dbt/` directory is an isolated learning project over the existing
PostgreSQL relations. It currently builds only a staging view and tests; it is
not called by either Kestra workflow. Follow `dbt/README.md` without changing
the production workflow until dbt output parity is established.

## Daily Workflow

### Inputs and side effects

The daily workflow accepts one CSV export for one cluster. A new Telkomsel
export may contain that cluster's child cells in the same CSV. PostgreSQL keeps
the cluster transaction grain while the daily fee result also includes one row
per cell for the shared monitoring spreadsheet. This flow publishes the fee
summary only; it does not calculate or write the cluster detail worksheet.

Daily evidence is retained independently of the compatibility current-state
table. `linkaja_source_loads` tracks exact file generations, while
`linkaja_ledger_versions` is append-only source-row history. The compatibility
`linkaja_raw_transactions` table remains the current fact state. Reprocessing a
file with the same logical filename and date range supersedes that manifest
generation. A merely overlapping date range does not deactivate another file
generation. Historical ledger versions remain available for backfills and
monthly reversal analysis.

| Input | Meaning |
|---|---|
| `source_file` | Required LinkAja CSV for one top-level cluster; a Telkomsel export can contain several child cells. |
| `source_filename` | Optional original basename for API uploads where Kestra stores the FILE under a temporary `.upl` handle. When the basename is not `laporan-<cluster_id>-...`, the source `Top Organization` must consistently identify the cluster. |
| `dry_run` | `true` validates and normalizes only. It does not run migrations or write PostgreSQL rows. |
| `write_gsheet` | Defaults to `true`. When `false`, PostgreSQL persists normally but Google Sheets writes are skipped. |

Cluster identity is the numeric prefix of `Top Organization`, checked against
the filename when it contains a cluster ID. Current codes are `422040`
(BOLMONG), `422140` (KOTAMOBAGU), `422220` (TNT), `422100` (TDR), `422090`
(MRT), `422010` (BGI), `422180` (MRW), and `412110` (PKY). Historical rows
may retain the prior IDs `421306` (MRT), `421307` (TDR), `411311` (PKY),
`421315` (BGI), `421318` (MRW), and `421320` (TNT). These IDs are preserved
as stored; they are not translated to current codes. The text `cluster_id`
contract requires no schema migration for this code change.

For `dry_run=false`, the workflow does the following in order:

```text
source CSV
-> validate_and_normalize_linkaja_csv
-> normalized_linkaja.csv + linkaja_manifest.json
-> persist_and_summarize_linkaja
    -> apply pending schema migrations
    -> replace affected raw transaction IDs atomically
    -> calculate daily cluster and cell fee rows
-> linkaja_database_result.json
-> write_linkaja_daily_sheets (when enabled)
    -> shared `LinkAja` fee summary only
    -> linkaja_google_write_result.json
```

The detail writer remains in the package but is intentionally outside this
fee-first flow. The daily fee workflow neither writes nor deletes detail tabs;
any pre-existing detail tabs are left untouched and may contain older data.
Remove them only through a separately authorized workbook cleanup. No separate
daily detail Kestra workflow is registered. When a current code shares a display
label with a legacy ID, its detail worksheet title includes the current ID;
legacy worksheet titles remain stable.

Google writes use the existing Kestra `GCP_SA_KEY` secret and target
`Salinan dari Salinan dari Monitoring Finpay & LinkAja`. Sheet tasks execute after database
commit; a Google failure therefore leaves the database current but the sheet
stale until the same file is retried. The writer is idempotent by report date,
cluster, and cell. The summary uses a three-row header: cluster, cells for
multi-cell clusters (or the cluster block for legacy clusters), then metric
headings. A multi-cell cluster has one shared report-date column and the
expected/in-cluster fee columns per cell. The cell-aware daily layout has no
blank columns between cells or cluster groups; medium borders separate cells
and heavier borders separate clusters. The legacy static writer retains its old
layout only when called without cell rows. The aggregate cluster fee is
reconciled against the cells before commit but is not published as a separate
block. No cluster or cell `TOTAL FEE` column is shown.
When historical aggregate rows have no cell attribution, the writer preserves
their original cluster ID in a `CLUSTER` group with the same date and two fee
columns; it does not assign those rows to a current cell.

The monthly settlement workflow remains a separate legacy output targeting
`Salinan dari Monitoring Finpay & LinkAja` (one `Salinan` prefix); this daily
fee-summary release does not redirect it.

Retry scope includes historical posting dates and prior original IDs retained in
the immutable ledger for the incoming transaction IDs. A committed correction
followed by a failed Sheet render can therefore refresh the old day again,
including when a reversal's original ID was changed. Amounts are recalculated
from current facts, never summed from historical versions. If the old evidence
was not retained, a rerun cannot reconstruct it; review coverage before release.

### CSV validation and normalization

The CSV must have the exact LinkAja export header and column order:

```text
No, Top Organization, Parent Organization, Organization, Transaction ID,
Original Transaction ID, Partner Reference Number, Invoice ID, Finalized Date,
Finalized Time, Initiate Date, Initiate Time, Transaction Type,
Transaction Scenario, Transaction Status, Transaction Statement, Account,
Counter Party, Debit, Credit, Balance, Fee
```

The normalizer enforces these rules:

- The input must be a CSV and `load_id` must be present.
- The cluster ID is read from the filename when possible and checked against
  the numeric prefix of `Top Organization` on every row.
- `Transaction ID`, `Transaction Scenario`, `Finalized Date`, and
  `Finalized Time` are required.
- Dates are parsed as `DD/MM/YYYY`; source timestamps are local business time
  in `Asia/Makassar` (WITA), with no automatic timezone conversion.
- Debit and credit are normalized as decimal values, with blank values treated
  as zero movement. Blank optional Balance and Fee values remain null so
  unknown evidence is not converted into a verified zero.
- Non-finite tokens such as `NaN` and `Infinity` are rejected by strict CSV
  normalization; an unknown fee must not become a verified zero.
- A manifest records cluster ID, source file, row count, posting dates,
  scenario counts, and the Kestra execution ID used as `load_id`.

The normalized artifact has database column names and is the only file copied
into PostgreSQL. The original CSV is never modified.

## Data Grain and Account Rules

Use both levels of the source deliberately:

| Level | Meaning |
|---|---|
| Ledger-row level | What changed in one named account. |
| Transaction level | One completed business event grouped by `cluster_id + transaction_id`. |

The company-side purchase account must contain
`Organization MFS Purchase Account`. For the legacy export, its organization
must equal `Top Organization`. In the new cell export, `Parent Organization`
must have the same cluster prefix as `Top Organization`; the `Organization`
value can then identify the owning cell.

Cell fee ownership is scenario-specific because the export contains both sides
of a transfer:

- Out-cluster expected fees use the cell on the company Purchase Account row.
- In-cluster fees use the cell on the fee-bearing `Parent Organization` row.
- Reversal state is still resolved at `cluster_id + transaction_id`. Cell-versus-
  cluster fee totals and their status are persisted in
  `linkaja_daily_fee_reconciliations` in the same database transaction.
- A fee-total mismatch is non-blocking and records `UNRECONCILED`; cell fee rows
  and the Google Sheet layout are unchanged. Missing/unmapped cell hierarchies
  and missing/orphan cell dates remain hard failures.
- The cell roster includes append-only source versions so a transaction
  corrected from one cell to another writes zeroes for the old cell/date instead
  of leaving stale Google Sheets values.
- If a distinct child `Parent Organization` is detected but cannot be mapped to
  a cell, the load fails before commit rather than publishing cluster-only fees.

Do not hard-code an account number. Account numbers can vary between clusters.
Do not combine the company Purchase Account with a retailer or agent General
Account: they may be the two sides of the same internal transfer. A transaction
that touches two cells may have two cell identifiers across its ledger rows;
assign each fee from its own account side rather than assigning the whole
transaction to both cells.

At transaction grain, the ledger signed amount is:

```text
signed_amount = ledger_debit_total - ledger_credit_total
```

This is an all-ledger measure, not a company Purchase Account measure. A
balanced two-sided internal transfer has `signed_amount = 0`. Company balance
reconciliation continues to use the account-side credit-minus-debit rule below.

For a chronological balance check on one account:

```text
closing balance = opening balance + sum(credit) - sum(debit)
```

`Balance` is an after-posting balance for one account. It is evidence for a
balance reconciliation, not an amount to sum.

## PostgreSQL Relations

| Relation | Type | Grain and responsibility |
|---|---|---|
| `linkaja_schema_migrations` | Table | Applied schema version, migration name, checksum, and timestamp. |
| `linkaja_raw_stage` | Temporary table | One normalized upload staged for validation and atomic replacement; dropped at commit. |
| `linkaja_raw_transactions` | Table | One normalized source ledger row. It retains both sides of internal transfers. |
| `linkaja_source_loads` | Table | Exact source-file generations, coverage, and current/superseded state. |
| `linkaja_ledger_versions` | Table | Append-only normalized ledger-row evidence retained across reruns. |
| `linkaja_transaction_base_v` | View | One completed transaction fact before current reversal enrichment. |
| `linkaja_transactions_current_v` | View | Current transaction fact with reversal, transfer-scope, and unusual-state columns. Daily SQL reads this view. |
| `linkaja_transactions` | Table | Physical, immutable-in-practice monthly snapshot for a cluster and report month at a selected cutoff. Daily ingestion does not write it. |
| `linkaja_monthly_refreshes` | Table | Audit row for a successful monthly publication. |
| `linkaja_monthly_fee_summary_v` | View | Monthly Digipos and PPOB fee release summary calculated from the published snapshot. |
| `linkaja_daily_fee_reconciliations` | Table | Per-load, per-cluster/date/metric cell-versus-cluster totals, difference, status, and reason. |
| `linkaja_daily_fee_reconciliation_current_v` | View | Latest reconciliation result for each cluster/date/metric across overlapping source loads. |

The daily fee flow does not persist a full fee-summary fact table. It persists
source ledger rows, load history, and a per-load cell-versus-cluster
reconciliation audit, then derives the published cluster/cell fee rows from
the current views and fee-bearing source rows for affected dates. The physical
`linkaja_transactions` table is the monthly snapshot and is not written by this
daily flow.

Query the latest stored cell reconciliation status without reading transaction
rows:

```sql
SELECT cluster_id, report_date, fee_metric, cluster_total, cell_total,
       difference, status, reason_code
FROM linkaja_daily_fee_reconciliation_current_v
WHERE status = 'UNRECONCILED'
ORDER BY report_date, cluster_id, fee_metric;
```

### Raw ledger table

`linkaja_raw_transactions` contains source identity and provenance
(`source_file`, `source_row_number`, `load_id`, `ingested_at`), the original
organization/account fields, transaction references, source timestamps,
scenario/status fields, and the `debit`, `credit`, `balance`, and `fee`
values.

Its physical primary key is `load_id + source_row_number`. Its business
replacement identity is `cluster_id + transaction_id`:

- Before inserting an uploaded transaction ID, existing raw rows for that
  cluster and transaction ID are deleted.
- Every staged ledger row for the uploaded transaction is then inserted.
- Corrected files can therefore replace an old posting date. Both the old and
  new dates become affected daily report dates.

### Transaction fact columns

The base and current transaction facts retain these important groups of data:

| Group | Columns and meaning |
|---|---|
| Identity and time | `cluster_id`, `transaction_id`, `report_date`, `finalized_at_local`, references, scenario, and status. |
| Source aggregation | `source_ledger_row_count`, `ledger_debit_total`, `ledger_credit_total`, `source_fee`, `source_fee_value_count`, and `source_files`; the current view and monthly snapshot also expose ledger-level `signed_amount`. |
| Company movement | Purchase-account organization/account, `company_debit`, `company_credit`, `company_balance`, and `balance_before`. |
| Transfer and reversals | `transfer_scope`, `is_reversal`, original scenario/resolution, `reversal_count`, reversal IDs, and first/latest reversal timestamps. |
| Exception state | `reversal_resolution_status`, `is_unusual`, and `unusual_reason_codes`. |
| Snapshot provenance | On `linkaja_transactions` only: `report_month`, `calculation_cutoff`, `materialization_id`, and `materialized_at`. |

The physical monthly table has generated or constrained fields for purchase
account presence, signed amount, balance before, reversal status, unusual
state, month validity, and cutoff validity. It accepts only completed
transaction facts.

### Live transaction views

`linkaja_transaction_base_v` filters raw rows to `Completed` and groups a
transaction's ledger rows. It preserves the source row count and sums all
ledger debit/credit values while separately summing only the company Purchase
Account movement.

`linkaja_transactions_current_v` adds current reversal enrichment from all
available completed raw data in the same cluster:

- `NOT_REVERSAL`: the transaction has no `Original Transaction ID`.
- `COMPLETE`: the transaction refers to exactly one completed original
  scenario.
- `UNRESOLVED`: no completed original is available. The transaction is unusual
  and receives `{UNRESOLVED_REVERSAL}`.

For an original transaction, `is_reversed` becomes true when one or more
completed reversal transaction IDs reference it. The original remains on its
own posting date; the reversal remains on its actual later posting date.

## Daily Persistence and Rerun Behavior

The persistence task uses one database transaction and an advisory lock for
the target cluster.

The daily persistence task must join the Docker network that contains the
PostgreSQL service so the configured `postgres` hostname resolves. The
`linkaja_database_network` flow variable currently defaults to
`kestra-mmpp-local-20261020_mmpp-finance-network`; set it to the actual
`<COMPOSE_PROJECT_NAME>_mmpp-finance-network` when deploying under another
Compose project. If persistence logs report `Name or service not known`, verify
this task network and the PostgreSQL service alias before changing the DB host
or Docker daemon. This database route is separate from the Google Sheets task,
which retains host networking.

```text
create temporary raw stage
-> COPY normalized rows
-> validate one coherent set of attributes per transaction ID
-> build affected transaction IDs and reversal-linked IDs
-> capture old affected dates
-> replace raw transaction IDs
-> expand reversal-linked IDs again
-> capture new affected dates
-> query current views for only the affected dates
-> persist cell-versus-cluster reconciliation totals and status
-> commit
```

The stage rejects a transaction ID whose source rows disagree on posting date
or time, scenario, status, transaction type, original transaction ID, non-null
fee value, or company Purchase Account. This prevents silently aggregating an
ambiguous business event.

Daily reruns are idempotent at transaction identity. They replace the uploaded
raw transaction groups and return recalculated results for only the affected
report dates. The live views immediately expose the complete current state.
Daily ingestion does not alter an already published monthly snapshot.

## Daily Fee Calculations

The daily fee report is a gross posting-date calculation from the current raw
ledger. It has two parts:

```text
expected recharge / out-cluster fee
    = count(completed original Digipos B2B Transfer transactions whose
            aggregated company Purchase Account credit is positive) * 200

in-cluster fee
    = sum(recorded Fee values on completed original Digipos B2B Transfer In Cluster rows)

daily total fee
    = expected recharge / out-cluster fee + in-cluster fee
```

The Rp200 estimate is at transaction grain, not source-row grain. A two-row
internal transfer produces one qualifying transaction, never two estimates.
The in-cluster amount uses source `Fee` values; there is no fixed Rp20
substitution. Explicit zero and signed source values are summed as recorded.
Blank in-cluster `Fee` rows contribute zero. The execution result counts
original transactions whose in-cluster fee rows are all blank in
`IN-CLUSTER MISSING FEE TRANSACTION COUNT`.

Daily fees are gross: a completed reversal row does not deduct its original.
Reversals remain visible in their own posting-date detail measures. Monthly
settlement is separate and retains its existing cutoff/reversal rules.

The expected out-cluster fee is derived monitoring information; it is not proof
that a 200 fee was posted, invoiced, or paid. The in-cluster fee is recorded
source value, not a fixed expected charge.

The daily fee SQL also returns source-row count and source-file provenance for
each report date.

### Daily report surfaces for Taipy

`linkaja_database_result.json` contains execution-scoped fee results for the
affected dates. Its `fee_rows` expose report date, cluster, expected out-cluster
fee, recorded in-cluster fee, the count of original transactions with no
recorded in-cluster Fee, total fee, source-row count, and source-file provenance.
Its `cell_fee_rows` expose expected, recorded, and total fees for each
recognized cell. The fee-only daily flow leaves
`detail_rows` empty; transaction and reversal details remain queryable through
the separate detail surfaces.

For a dashboard, use PostgreSQL as the canonical query source rather than
accumulating execution JSON files:

- `linkaja_transactions_current_v` for transaction detail and reversal state;
- `queries/linkaja_daily_fee_report.sql` for daily expected fee totals;
- `queries/linkaja_daily_detail_measures.sql` for reversal-aware diagnostic
  scenario measures, not the central daily fee totals; and
- `queries/linkaja_unresolved_reversals.sql` for the exception queue.

Daily fee-report values are gross and do not deduct reversal-linked originals.
The separate daily detail measures remain reversal-aware evidence; they are not
the central daily fee output. Monthly settlement retains its independent
reversal and cutoff calculation.

## Scenario-Specific Interpretation

### `Digipos B2B Transfer In Cluster`

This is usually a two-row internal transfer: company Purchase Account credit
and merchant General Account debit. Count it once for company principal
movement. The daily in-cluster fee is the sum of recorded `Fee` values on its
completed original ledger rows. A blank value is not replaced with Rp20; its
original-transaction count is exposed separately. Monthly settlement applies its own
cutoff and reversal rules.

### `Digipos B2B Transfer`

This usually represents an out-cluster company Purchase Account credit. A
transaction qualifies for the gross daily expected fee when it is a completed
original whose aggregated company Purchase Account credit is positive. The
result is `1 * 200` per qualifying transaction, without deducting a later
reversal. It is an expected fee, not the
posted `Digipos B2B Transfer Fee` amount; monthly settlement is separate.

### `Digipos B2B Transfer Fee`

This is commonly two source rows: company Purchase Account credit and merchant
General Account debit, often with a source Fee of 200. It is posted-fee
evidence, not the daily expected out-cluster formula. Do not add the company
credit, merchant debit, and source Fee together: they describe one fee event
from different perspectives. The monthly Digipos settlement rule remains
separate and requires its own eligibility/reversal calculation.

### `General to Purchase B2B Transfer Agent Telco`

This PPOB-like event can have no company Purchase Account row. The daily
DETAIL row shows its transaction-grain `source_fee` in DEBET only when the fee
is present; missing fees are counted as exceptions rather than treated as
zero. This scenario is excluded from the central daily fee total but is a
monthly release target.

### `Buy Goods Reversal for General Merchant`

Resolve it only through `Original Transaction ID`. A resolved reversal keeps
its own posting timestamp and is labeled `Complete Reversal - <original
scenario>` in the daily detail report. Do not infer a relationship from amount,
date, organization, or counterparty.

Do not move a late reversal back to the original date. Its company debit
belongs to the withdrawal interval in which it actually posts.

### Withdrawals and other scenarios

`Organization Withdraw of Funds with Next Working Day Payment` is a real
company Purchase Account debit at its own timestamp. Reconcile it between
actual withdrawal timestamps and account balances, not by adding a prior
calendar day's scenarios.

Other known and future scenarios remain available in the views and snapshot.
They are scenario-agnostic facts and are displayed in `OTHER` unless an
explicit business rule places them elsewhere.

## Monthly Materialization

Monthly close is manual. The daily workflow does not populate
`linkaja_transactions`.

Use `workflows/linkaja_monthly_materialization.yml` for one cluster and one month:

| Input | Rule |
|---|---|
| `cluster_id` | Required cluster ID. |
| `report_month` | `YYYY-MM` or the first day of the month. |
| `calculation_cutoff` | Required exclusive local WITA timestamp without a UTC offset. It must be on or after the first day of the following month. |
| `publish` | `false` previews only. `true` atomically replaces that cluster-month snapshot. |

The month-close flow is:

```text
apply and verify schema migrations
-> select completed base facts posted in the requested month
-> keep facts finalized before the exclusive cutoff
-> enrich originals and reversals using only completed raw data before cutoff
-> create temporary month snapshot stage
-> calculate daily raw rows, monthly fee rows, and unresolved-reversal detail
-> preview: return result only
-> publish: delete old cluster-month facts, insert stage, record audit row
```

The cutoff allows a deliberate late-reversal window. A reversal loaded in the
following month changes the monthly snapshot only when it was finalized before
the selected cutoff and the month is explicitly republished. Later daily CSV
uploads never silently change a frozen monthly snapshot.

### Daily raw and unresolved-reversal artifacts

Every monthly preview or publication writes three Kestra output files:

| Artifact | Contents |
|---|---|
| `linkaja_monthly_result.json` | Complete machine-readable result, including daily rows, monthly fee rows, and unresolved-reversal details. |
| `linkaja_daily_raw_calculation.csv` | Report-month totals grouped by actual posting date and reversal-aware transaction scenario. |
| `linkaja_unresolved_reversals.csv` | Closing-window reversal facts whose `Original Transaction ID` does not resolve before the selected cutoff. |

The daily raw calculation comes from the same temporary cutoff-consistent
snapshot used by the monthly preview. It exposes transaction and source-ledger
row counts; ledger debit, credit, and signed amount; company debit and credit;
source Fee; missing PPOB Fee counts; reversed-original counts; and complete or
unresolved reversal counts.

Original transactions remain on their original posting dates. Reversal rows
remain on their actual posting dates and are labeled `Complete Reversal -
<original scenario>` only when `Original Transaction ID` resolves in the same
cluster before the cutoff. An unresolved reversal is labeled separately and is
also written at transaction detail grain to the unresolved CSV. The calculation
does not look up a later withdrawal or build a MANDIRI or Cash settlement. The
monthly workflow renders its cutoff-bound fee and unresolved-reversal result to
a dedicated `LINKAJA MONTHLY <cluster> <month>` worksheet using the protected
monitoring palette. Preview worksheets are marked `PREVIEW - NOT FINAL` and
retain unresolved reversal evidence.

### Monthly fee release calculation

The monthly release report has two categories and is intentionally different
from the daily expected/in-cluster fee monitor:

```text
PPOB fee
    = sum(source_fee)
      for active original General to Purchase B2B Transfer Agent Telco facts

Digipos fee
    = count(active original Digipos B2B Transfer Fee facts
            whose transaction-grain source_fee is exactly 200) * 200
```

Only original transaction facts are targets. The report keeps gross totals,
then excludes `is_reversed` facts from active, net, and payable totals.
The reversal event itself contributes no fee. This cancellation applies only
to the directly referenced original transaction; a separately posted fee is
not linked or cancelled by amount, date, organization, or counterparty.

For each category, the result includes:

```text
REPORT MONTH
CLUSTER ID
FEE CATEGORY
GROSS TRANSACTION COUNT
REVERSED TRANSACTION COUNT
ACTIVE TRANSACTION COUNT
GROSS FEE
REVERSED FEE
NET FEE
MONTHLY PAYABLE FEE
GROSS MISSING FEE COUNT
REVERSED MISSING FEE COUNT
ACTIVE MISSING FEE COUNT
CALCULATION STATUS
```

For `Digipos B2B Transfer Fee`, a transaction must have `source_fee = 200` to
be eligible. Gross, reversed, net, and payable values all use this Rp200 source
Fee. Company `DEBIT` and `KREDIT` remain transaction evidence but never affect
the Digipos eligibility or payable amount. Rows with another or missing Fee are
from outside this calculation and are excluded.

For PPOB, all original `General to Purchase B2B Transfer Agent Telco` facts are
targets and their source Fee is the fee amount. If an active PPOB target has no
Fee, `NET FEE` and `MONTHLY PAYABLE FEE` are null rather than silently converted
to zero. Missing counts are populated and `CALCULATION STATUS` becomes
`INCOMPLETE_MISSING_FEE`. A verified zero remains different from missing data.
The monthly result artifact and Kestra outputs expose `incomplete_fee_rows` and
`monthly_payable_complete` so this condition is visible before release.
Missing Fee on a reversed PPOB original remains visible in gross and reversed
missing counts but does not make the active calculation incomplete.

Both approved fee categories are always returned for a preview and for the
latest published cluster-month. A category with no qualifying transactions has
zero counts, zero fee values, and `CALCULATION STATUS = COMPLETE`; this makes a
verified empty category different from a missing result row.

Unresolved reversals are counted separately for the closing window and are not
assigned to PPOB or Digipos monthly fee categories until their originals are
available.

### Monthly publication and reporting

`publish=false` creates no snapshot and no audit row. It returns a preview in
the Kestra output artifact.

`publish=true` is atomic for the selected `cluster_id + report_month`:

1. Delete the existing cluster-month rows from `linkaja_transactions`.
2. Insert the newly staged facts with report month, cutoff, and execution
   materialization ID.
3. Insert or update the corresponding `linkaja_monthly_refreshes` audit row.

After PostgreSQL calculation, the monthly task optionally writes summary and
exception output to the shared spreadsheet. With `publish=false` this is a
preview worksheet and no monthly snapshot is changed. With `publish=true`,
PostgreSQL commits before Google rendering; inspect the Kestra task state if the
sheet write fails. After publication, run
`queries/linkaja_monthly_fee_summary.sql` in pgAdmin or another PostgreSQL
client. Update only the report month and optional cluster; the report reads each
publication's recorded cutoff. Its fee result comes from
`linkaja_monthly_fee_summary_v`. The unresolved-reversal section is live so a
late original can disappear from the exception list, but the frozen snapshot
changes only after explicit republication.

The whole monthly flow queues at concurrency limit one, holding its slot through
calculation, Google rendering, and status recording. A failed requested Sheet
write raises and activates retries even for a preview. Published failures record
`FAILED` inside the writer before raising; the existing following task records
`COMPLETE` after a successful retry. Preview failures add no database audit row.
The writer uses the LinkAja-specific `LINKAJA_DB_*` secret mappings and inherits the
finance task network; that network needs PostgreSQL access and Google HTTPS
egress. A database outage can prevent failure auditing, but the task still fails.

Monthly unresolved-reversal artifacts expose the typed edge reason, such as
`UNRESOLVED_MISSING_ORIGINAL`; the generic live/snapshot unusual flag
`UNRESOLVED_REVERSAL` is not a substitute for that detailed artifact reason.

Run `queries/linkaja_monthly_refresh_candidates.sql` after any later daily
uploads. A returned cluster-month may have changed facts or reversal resolution.
Preview and republish it atomically, normally with the same cutoff. Extend the
cutoff only when the close window itself is deliberately extended.

### Local regression verification (2026-10-08)

All 82 LinkAja tests passed with zero skips against an isolated tmpfs PostgreSQL
18.4 database guarded by the exact disposable database name. Tests cover
non-finite fees, posting-date corrections, reversal-reference corrections and
same/new-execution reruns, retained source history, frozen snapshots, and monthly
failure auditing. No migration or financial formula was changed by these fixes.

Both synthetic daily dry runs succeeded on Kestra `v1.3.26` with persistence and
Sheet tasks skipped. A probe of the actual monthly writer script propagated the
missing-key error after three real Kestra attempts. The initial LinkAja audit was
independent; follow-up review reached the subagent usage limit. Final fixes,
including the remaining reversal-reference case, were self-reviewed and tested
by the lead, not independently approved. See [shared verification evidence](../docs/validation.md#local-verification-2026-10-08)
for remaining operational limitations.

### Isolated two-pass daily replay (2026-11-26)

The retained isolated Kestra `v1.3.26` stack replayed the same eight cluster
CSVs for 2026-10-01 through 2026-10-10 twice. All 16 executions completed CSV
validation, PostgreSQL persistence, and the daily Google Sheet write. This used
the isolated `linkaja_test` database at schema version 13, not production.

| Check | Before | After both passes |
|---|---:|---:|
| `linkaja_raw_transactions` rows | 462,430 | 462,430 |
| Distinct `(cluster_id, transaction_id)` identities | 297,113 | 297,113 |
| Duplicate identities in `linkaja_transactions_current_v` | 0 | 0 |
| Current source loads | 9 | 9 |
| `linkaja_transactions` / `linkaja_monthly_refreshes` rows | 0 / 0 | 0 / 0 |

Append-only `linkaja_ledger_versions` grew by 918,178 rows and
`linkaja_monthly_impacts` by 589,808 rows across the two passes; this is source
and impact history, not duplicate current facts. Each of the eight logical
source files had four generations afterward, with one current. The existing
shared workbook kept its `LinkAja` and `Sheet75` tabs, retained 180 cell/date
keys with no duplicates, and had the same value digest before and after the
replay. The monthly workflow was not run. This validates repeated identical
files against an isolated database, not production configuration, a full-month
coverage claim, or corrected files that omit previously stored transaction IDs.

### Non-blocking cell-fee mismatch fixture (2026-12-01)

All 18 guarded PostgreSQL integration tests passed on a fresh tmpfs-only
database. One uses a synthetic `422180` transaction for 2026-10-24 with a
cluster in-cluster fee of 20 and a cell fee sum of 0. With migration 014, the
daily persistence function commits the raw rows and an `UNRECONCILED` audit row
with a difference of -20; the expected-recharge metric remains `RECONCILED`.
The current reconciliation view and result JSON expose the audit. The Sheet
writer still consumes the same fee and cell rows and publishes no status banner.
The fixture exercises the persistence function used by the Kestra task, not a
Kestra server execution, and does not call the Sheet writer. The production
CSV/artifact was unavailable during this 2026-12-01 fixture, so it reproduced
the reported mismatch shape rather than the exact failed transactions. The
exact failed-run CSV replay is recorded below.

### Exact failed-run CSV replay (2026-12-02)

Historical evidence under the previous active-fee formula; its amounts below
are not the current gross daily calculation.

All three manifest-identified inputs were replayed twice through a temporary
Kestra `v1.3.26` clone against the dedicated local database
`linkaja_replay_test_20261202`. The clone used the current LinkAja package and
contained only CSV validation and PostgreSQL persistence tasks; it had no Sheet
writer or Google secret mapping. All six executions succeeded through both
tasks. The first pass applied migration 014; the follow-up pass applied
migration 015. The database is now at schema 15 with 135,233 current source
rows, three current loads, and three superseded loads. The audit table retains
108 rows across both passes; the current view exposes 54 rows: 48 `RECONCILED`
and 6 `UNRECONCILED` (`TOTAL_MISMATCH`). All stored file SHA-256 values matched
the failed-run manifest. The full LinkAja suite passed 108 tests with zero skips
against the separate guarded integration-test database.

The exact mismatches were persisted without blocking raw data or fee
calculation:

| Cluster | Report date | Cluster total | Cell total | Difference |
|---|---|---:|---:|---:|
| 422040 | 2026-10-27 | 25,300.00 | 25,280.00 | -20.00 |
| 422040 | 2026-10-28 | 23,240.00 | 23,120.00 | -120.00 |
| 422040 | 2026-10-29 | 24,220.00 | 24,180.00 | -40.00 |
| 422040 | 2026-10-30 | 22,180.00 | 22,020.00 | -160.00 |
| 422140 | 2026-10-31 | 16,220.00 | 16,180.00 | -40.00 |
| 422180 | 2026-10-24 | 36,580.00 | 36,560.00 | -20.00 |

The six differences under the previous formula represented 20 active
`Completed` in-cluster transactions.
Each has one source ledger row, a blank/`NULL` source `Fee`, a cluster-level
`Parent Organization`, and an `Organization` that identifies a child cell
through the `Organization MFS Purchase Account` row. The cluster calculation
counts each active in-cluster scenario at Rp20 without requiring a source Fee;
the cell calculation requires `raw.fee > 0` and assigns the cell using only
`raw.parent_organization`. These rows therefore contribute to the cluster
total but not the cell total under that previous formula. They are not duplicate
transactions, reversals, date mismatches, or unmapped cells. The gross daily
calculation below now uses recorded source Fee values, so it does not impute
Rp20 for these blank rows.

The missing transaction counts by cluster/date are 1, 6, 2, 8, 2, and 1,
respectively, for the six mismatch rows above (20 total).

This was local test evidence only. It did not migrate the production `linkaja`
database, deploy a flow or image, or access/write Google Sheets. The replay used
the current package overlaid on cached runtime dependencies. The full Dockerfile
build was not completed because its uncached builder layer required Debian
packages while network access was disabled; the LinkAja dependency manifest was
unchanged.

### Gross October Implementation Validation (2026-12-05)

The current daily calculation reads the current raw ledger directly. It counts
one completed original out-cluster transaction per positive company Purchase
Account credit at Rp200, and sums the recorded `Fee` values on completed
original in-cluster ledger rows. It does not use reversal state to deduct the
original fee. Blank in-cluster fees add no amount; the execution result counts
original transactions whose in-cluster Fee values are all blank. Monthly SQL
and settlement state were not changed.

All 32 October source files (including the raw sibling for the `412110`
October 1-10 pivot) were persisted in the dedicated local database
`linkaja_oct_gross_test_20261205`: 1,414,227 ledger rows across eight clusters
and all 31 October dates. The new calculation matched all 248 cluster-date
totals and every cell value in the local `LinkAja_2026-10_Finance_Gross.xlsx`
reference. The totals are Rp49,512,000 for gross expected out-cluster fees and
Rp8,438,820 for recorded in-cluster fees; 20 original transactions have no
recorded in-cluster Fee. All 248 current reconciliation rows for each metric
were `RECONCILED`; the test database contains no monthly snapshot rows.

The full LinkAja suite passed 110 tests with zero skips on the dedicated guarded
integration database. Both checked-in flows validated with Kestra 1.3.26. The
full Dockerfile build was not completed offline; checks used cached runtime
dependencies with the current source mounted. The full data comparison used the
existing PostgreSQL persistence function directly, not a Kestra execution. No
Google Sheet writer ran, and production remains untouched.

## Schema Migration Process

Schema DDL belongs only in the immutable SQL files under
`linkaja_fee_pipeline/migrations/`.

| Version | Migration | Result |
|---:|---|---|
| 001 | `initial_schema` | Creates raw ledger storage and the original derived transaction table. |
| 002 | `all_completed_transaction_facts` | Moves to transaction-grain completed facts with source-row and company-account invariants. |
| 003 | `reversal_resolution_and_unusual` | Adds explicit reversal resolution, unusual state, and reason codes. |
| 004 | `live_views_and_monthly_snapshots` | Splits live daily views from the physical monthly snapshot and adds the monthly audit table. |
| 005 | `monthly_fee_summary_view` | Adds the canonical PostgreSQL monthly Digipos/PPOB fee summary view. |
| 006 | `ledger_signed_amount` | Redefines `signed_amount` as total ledger debit minus total ledger credit and places it beside those totals in the live view. |
| 007 | `monthly_fee_category_stability` | Returns stable Digipos/PPOB rows and bases fee completeness on missing active fees, while retaining reversed evidence. |
| 008 | `dashboard_reconciliation_views` | Adds daily four-category fee evidence, actual-withdrawal Mandiri cycles, exception rows, and source-load freshness for read-only dashboard consumers. |
| 009 | `versioned_source_and_impacts` | Keeps append-only source versions and records the transaction/date impact of replacements. |
| 010 | `reversal_edge_states` | Persists reversal-edge status and preserves complete versus unresolved reversal evidence. |
| 011 | `monthly_google_status` | Audits monthly Google Sheets publication status. |
| 012 | `row_scoped_source_current` | Scopes source currentness to exact file identity and transaction rows. |
| 013 | `cell_purchase_account_scope` | Recognizes cell-owned Purchase Accounts under the cluster organization without changing transaction grain. |
| 014 | `daily_fee_reconciliation_audit` | Stores per-load cell-versus-cluster fee totals and `RECONCILED` / `UNRECONCILED` status without blocking total mismatches. |
| 015 | `daily_fee_reconciliation_view_recency` | Selects the most recently recorded audit result when an existing load is reprocessed. |

The migration runner:

1. Reads contiguous numbered migration files.
2. Hashes each migration file.
3. Acquires a schema advisory lock.
4. Creates or checks `linkaja_schema_migrations`.
5. Rejects unknown versions or checksum/name drift.
6. Applies missing migrations in order and records their checksums.
7. Verifies the current tables, views, primary keys, indexes, and constraints
   before any persistence or materialization proceeds.

Never edit an applied migration file. Add a new numbered migration for any
schema change. Do not create a competing schema through ad hoc SQL in a Kestra
task.

After migration 014 or 015 is applied, do not roll back to an application image
that does not include the matching migration history. The migration runner
rejects database versions unknown to that image; keep a schema-compatible
runtime or use a separately approved, verified backup restore. Do not drop or
rewrite the reconciliation audit as an automatic rollback.

Migration 013 changes only the live transaction-base view. To roll it back,
restore the prior `linkaja_transaction_base_v` definition from migration 004,
including its original `Organization = Top Organization` Purchase Account
predicate, through the normal DBA-approved migration process. Do not remove or
rewrite raw cell rows or edit either migration file.

## Reconciliation Read Models

Migration 008 provides PostgreSQL read models for daily fee evidence, LinkAja
withdrawals, actual-withdrawal settlement cycles, normalized exceptions, and
successful-load freshness. These relations are presentation-neutral: a future
dashboard may query them, but no Taipy runtime is part of the accepted data
model checkpoint.

The July 1 through August 9 disposable replay loaded all 43 source files through
the unchanged daily Kestra workflow. It retained 1,560,180 raw ledger rows and
produced 999,898 current transaction facts. All 228 withdrawals mapped to one
closed cycle, each Purchase Account retained one open cycle, no cycle ID was
duplicated, and the daily workflow left the frozen monthly relations empty.

The model deliberately exposes unresolved or incomplete evidence. The replay
contains 588 unresolved reversals, 27 invalid or missing posted-Digipos fee
rows, and one active missing PPOB Fee. These remain review exceptions; the
model does not infer missing originals or fees.

The attempted Taipy prototype rendered a blank browser page and its full-range
query path was too slow for interactive use. Dashboard architecture and
implementation are deferred to a separate change. See
`docs/dashboard-plan.md` for the model contract, validation evidence, and open
presentation work.

## Operating Procedure

### Daily CSV run

1. Confirm the file is a single-cluster LinkAja CSV with the expected header.
2. Run with `dry_run=true` when validating a new file shape.
3. Run with `dry_run=false` to migrate, replace raw transaction IDs, and
   calculate the affected daily dates.
4. Check task output for raw row count, impacted transaction IDs, current
   transaction rows, affected dates, and ledger measure rows; download
   `linkaja_database_result.json` when an execution artifact is required.
5. Review unresolved reversal measures before treating a daily result as
   complete.

### Monthly close

1. Ensure all source files for the month and the agreed late-reversal window
   have completed daily ingestion.
2. Run the monthly flow with `publish=false`.
3. Review `linkaja_daily_raw_calculation.csv`,
   `linkaja_unresolved_reversals.csv`, the transaction row count, missing
   amounts, monthly fee rows, and cutoff.
4. Run again with `publish=true` only after approval.
5. Run the published-snapshot SQL report and confirm every payable category has
   `CALCULATION STATUS = COMPLETE`.
6. After later daily uploads, run the refresh-candidate query and explicitly
   preview/republish any returned cluster-month before release approval.

A publication is a fresh calculation, not a promotion of the saved preview.
If raw data changes between preview and publication, the result can change.

## Verification Queries

The read-only, pgAdmin-ready files under `queries/` are:

| Query | Purpose |
|---|---|
| `linkaja_monthly_fee_summary.sql` | Official report from a published snapshot plus closing-window unresolved reversals. |
| `linkaja_monthly_refresh_candidates.sql` | Published cluster-months that may need republication after late raw ingestion. |
| `linkaja_daily_fee_report.sql` | Daily expected out-cluster and in-cluster values for database/dashboard reporting. |
| `linkaja_daily_detail_measures.sql` | Reversal-aware daily scenario and ledger measures. |
| `linkaja_live_transactions.sql` | Transaction-level live investigation. |
| `linkaja_unresolved_reversals.sql` | Current unresolved reversal exceptions. |
| `linkaja_monthly_snapshot_audit.sql` | Monthly publication history and snapshot counts. |
| `linkaja_relation_counts.sql` | Raw, live-view, and snapshot row counts. |

Edit only the parameter CTEs before running these reports. Transactional
replacement SQL remains in `sql.py`, while schema DDL remains in
`migrations/`.

Use the following queries for routine inspection. Set `cluster_id`, dates, and
month to the required values.

```sql
-- Raw rows, live facts, and published monthly facts.
SELECT 'raw' AS relation, COUNT(*) FROM linkaja_raw_transactions
UNION ALL
SELECT 'base view', COUNT(*) FROM linkaja_transaction_base_v
UNION ALL
SELECT 'current view', COUNT(*) FROM linkaja_transactions_current_v
UNION ALL
SELECT 'monthly snapshot', COUNT(*) FROM linkaja_transactions;

-- Live daily scenario and company-movement summary.
SELECT
    report_date,
    transaction_scenario,
    COUNT(*) AS transaction_count,
    SUM(company_debit) AS company_debit,
    SUM(company_credit) AS company_credit,
    SUM(source_fee) AS source_fee
FROM linkaja_transactions_current_v
WHERE cluster_id = '411311'
GROUP BY report_date, transaction_scenario
ORDER BY report_date, transaction_scenario;

-- Current unresolved reversals.
SELECT
    report_date,
    finalized_at_local,
    transaction_id AS reversal_transaction_id,
    original_transaction_id,
    company_debit,
    unusual_reason_codes
FROM linkaja_transactions_current_v
WHERE cluster_id = '411311'
  AND reversal_resolution_status = 'UNRESOLVED'
ORDER BY finalized_at_local, transaction_id;

-- Published snapshot audit.
SELECT *
FROM linkaja_monthly_refreshes
WHERE cluster_id = '411311'
ORDER BY report_month, refreshed_at DESC;
```

## Production Database Setup

The target deployment uses a dedicated `linkaja` database on the existing
PostgreSQL instance; it does not add another container or volume. On
2026-12-01, the remote workflow source read from the production host referenced
`LINKAJA_DB_*`; a sanitized environment check found the required secret names
and a database-name value matching `linkaja`. The registered Kestra revision,
decoded connection values, live database catalog/schema version, privileges,
and backup state remain unverified. The reported 2026-12-01 production run
reached cell-fee reconciliation and failed before the persistence transaction
committed. The reconciliation migrations and gross daily calculation described
here are still only in this worktree, not deployed.

### Database Provisioning

The Compose provisioner (`docker/provision/01-provision-databases.sh`) creates missing databases and roles:

- Database: `${LINKAJA_DB_NAME}` (default: `linkaja`)
- Role: `${LINKAJA_DB_USER}` (default: `linkaja`)
- Password: from Docker secret `/run/secrets/linkaja_db_password`

The provisioner also reapplies role passwords and database ownership for all
configured databases. Since production FinPay is already provisioned, do not
run this shared service solely for LinkAja. If `linkaja` and its role already
exist, the workflow migration runner creates the schema after connecting. If
either is absent, the current Compose project has no LinkAja-only provisioner;
use an approved DBA action or add a targeted provisioner rather than invoking
the shared service.

### Kestra Secret Configuration

The LinkAja workflows read these Kestra secrets (namespace: `finance.linkaja`):

| Secret | Purpose |
|---|---|
| `LINKAJA_DB_HOST` | PostgreSQL host |
| `LINKAJA_DB_PORT` | PostgreSQL port (5432) |
| `LINKAJA_DB_NAME` | Database name (`linkaja`) |
| `LINKAJA_DB_USER` | Database role (`linkaja`) |
| `LINKAJA_DB_PASSWORD` | Role password |

The daily workflow `linkaja_fee_pipeline_v1` and monthly workflow `linkaja_monthly_materialization_v1` both use these secrets.
With the Compose `env` secret provider, configure them as base64 `SECRET_LINKAJA_DB_*` variables in the protected `.env_encoded` file. The 2026-12-01 sanitized check confirmed the key names and the `linkaja` database-name value, but did not verify the decoded values or connection. The Kestra password and Docker secret `/run/secrets/linkaja_db_password` must decode to the same value.

### Connection Helper

`linkaja_fee_pipeline.database.linkaja_postgres_dsn_from_env()` builds the DSN from `LINKAJA_DB_*` environment variables with sensible defaults:

```python
dsn = linkaja_postgres_dsn_from_env()  # uses LINKAJA_DB_* prefix
```

Tests use a dedicated disposable `LINKAJA_TEST_DSN`; they must not use the production `linkaja` or `finpay` database.

### Cutover from FinPay Database

The latest production workflow source read from disk references `LINKAJA_DB_*`,
but the registered Kestra revision and target relation presence were not
queried. The requested initial rollout is schema-only: existing LinkAja history,
if present in `finpay`, remains there and the new `linkaja` database starts its
reporting history at cutover. Historical continuity is not included; if it
becomes a requirement, stop and approve a separate inventory, backup, and
transfer/replay plan. Do not use an untested wildcard `pg_dump | psql` pipeline.

After the target is verified and any approved migration is complete, configure `LINKAJA_DB_*`, deploy only the LinkAja flows, run a dry-run and one full canary, then reconcile database fees against Google Sheets. Do not switch or disable the currently registered LinkAja flow until the canary passes.

### Verification

Run a read-only preflight using the exact connection mapping of the active flow. The first query must identify the current production target before inspecting schema or data:

```sql
BEGIN READ ONLY;
SELECT current_database(), current_user, current_setting('server_version');

SELECT to_regclass('public.linkaja_schema_migrations') AS migrations_table,
       to_regclass('public.linkaja_raw_transactions') AS raw_table,
       to_regclass('public.linkaja_source_loads') AS source_loads_table,
       to_regclass('public.linkaja_transactions_current_v') AS current_view;
ROLLBACK;
```

Only if the migration table exists, read its latest version and the required aggregate counts. No production catalog query or row-count check has been completed from this worktree. After cutover, the workflow DSN must resolve to `linkaja`, not `finpay`.

## Validation and Testing

Run these checks after changing LinkAja code, SQL, or workflow structure:

```bash
python3 -m compileall -q linkaja_fee_pipeline
python3 -m unittest discover -s tests
git diff --check
docker build -f linkaja_fee_pipeline/Dockerfile -t linkaja-fee-pipeline:3.11 .
```

The PostgreSQL integration tests require `LINKAJA_TEST_DSN` to point to a
dedicated disposable database and `LINKAJA_TEST_DATABASE_GUARD` to equal that
database's exact `current_database()` value. They truncate LinkAja business and
audit tables; never target production or a shared development database.

## Non-Negotiable Rules

Do not:

- count CSV rows as transactions;
- sum both sides of an internal transfer as company movement;
- sum the `Balance` column;
- treat `Fee` as universally additive to debit or credit;
- infer reversal links by equal amount or date when `Original Transaction ID`
  exists;
- move a reversal to the original transaction date;
- calculate withdrawal settlement from a fixed D-to-D+1 calendar rule;
- treat expected out-cluster fees and posted Digipos fee credits as the same
  measure;
- use company DEBIT or KREDIT to calculate the monthly Digipos fee;
- convert a missing active PPOB Fee to zero;
- make daily ingestion rewrite `linkaja_transactions`; or
- edit a committed migration file after it has been applied.

When a reconciliation does not match, report the evidence: timing/cutoff,
missing history, unresolved reversal, duplicate, status, adjustment, account
scope, or another identifiable exception. Do not change a calculation merely
to force a sample day's totals to equal a withdrawal.
