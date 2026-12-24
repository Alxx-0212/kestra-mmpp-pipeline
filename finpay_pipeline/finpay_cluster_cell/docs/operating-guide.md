# FinPay Cell-Format Guide

This guide covers the independently runnable FinPay cell-format reporting path.
Keep its source data and date-block writer separate from the previous-format
workflow documented in the [legacy v5 guide](../../finpay_cluster/docs/operating-guide.md).
Shared infrastructure setup belongs in the [repository README](../../../README.md).
Build, CI/CD, commissioning, and recovery steps are in
[cell-format production replication](production-replication.md).

Cell implementation, workflows, migrations, and documentation are owned by
`finpay_pipeline/finpay_cluster_cell/`. The legacy v5 project owns independent copies
of its financial helpers and Sheet writers under `finpay_pipeline/finpay_cluster/`.
Import cell modules from `finpay_pipeline.finpay_cluster_cell`; the previous
package-root `cell_*` and `digipos_cells` module paths are retired. Package-level
function exports remain available. Relocating a workflow or migration does not
register it in Kestra or apply it to a database.

## Status

| Capability | State |
|---|---|
| Cell acquisition and four-tab reporting | Implemented through the compatibility flows below. |
| Monthly fee summary | Implemented as an independent, schedule-disabled Kestra flow that reads `finpay_txn` and writes one monthly block to the existing Sheet13 tab. |
| Independent subpackages, date-range acquisition, and staged cell tasks | Implemented; range inputs and task boundaries below. |
| Cell running SALDO | The database stores no cumulative balance; Sheet formulas calculate SALDO from persisted history and leave it explicitly unverified when required history is missing. The reporting boundary is October 1, 2026. |
| Cell publication targets | Configure the destination name/optional pinned ID, writer, and Finance editors through Kestra secrets or per-flow variables. Name-only targets create a missing workbook; missing alias tabs are provisioned automatically. A missing pinned ID fails closed. |
| Production commissioning and schedules | Require explicit approval; local tests/refactors do not change Kestra runtime state. |

This guide describes operating contracts, not a test-results ledger. Keep temporary
execution results out of this guide and remove scratch artifacts after review.

## Workflows

Cell-format flows use namespace `finance.finpay` and remain independent from the
legacy v5 entry points.

| Pipeline | Range entry point | Per-day processing |
|---|---|---|
| Cell format | `finpay_cell_range_v1` | `finpay_cell_day_v1` in date-scoped mode, with four explicit stages. |
| Bulk cell | `finpay_cell_bulk_v1` | Range acquisition/preprocessing, persist every selected cluster/date, then publish date blocks. |
| Monthly fee summary | `finpay_cell_monthly_fee_summary_v1` | Read-only `CopyOut` for one selected month, then replace only that month's five-table-per-company block in Sheet13. |

Daily scheduling is owned by `finpay_cell_daily_trigger_v1`, which calls the
manual date-explicit `finpay_cell_range_v1` flow.

`finpay_cell_daily_trigger_v1` owns the daily schedule at 05:00
`Asia/Makassar`. It sends static trigger inputs, then resolves `trigger.date` in
the wrapper task and calls `finpay_cell_range_v1` for the previous day and `ALL`
clusters. On the installed Kestra `v1.3.26`, `trigger.date` fails inside Schedule
trigger `inputs`; keep those inputs static and derive dates in task context. The
range flow remains the manually runnable, date-explicit range processor. Each
operational day task retains its six-attempt exponential retry schedule for
retryable work. The range expander and cohort progress logs use the same policy.
The cell publisher keeps no publication snapshots or write-state rows. Rewriting
the same date block is idempotent, while mutation retries remain disabled in the
Google HTTP transport. After a write attempt, safe failure output reaches a
no-retry verification gate; ambiguous or unverified writes stop the range rather
than replaying the publisher. After each successful live date/cluster cohort,
the range waits 30s before starting the next cohort; this also preserves spacing
when a new per-cohort Sheets client is created.
Dry runs and database-only runs skip this wait.
The checked-in daily trigger currently has `disabled: false`. Registering that
YAML as-is can enable scheduled executions; use a separately reviewed disabled
deployment artifact until schedule activation is explicitly authorized. Local
workflow edits alone do not establish the scheduler's registered state.

### Monthly Fee Summary MVP

`finpay_cell_monthly_fee_summary_v1` selects one month at a time, starting at
`2026-10`. The optional `report_month` input must use `YYYY-MM`; when omitted,
the flow selects the previous complete calendar month in `Asia/Makassar`. It
rejects months before the reporting boundary or after the previous complete
month. The SQL task reads only `public.finpay_cell_current_results_v1`; it does
not modify database tables, source generations, or daily workflow output.

The one-sheet monthly summary has five fee cases: NGRS `RECHARGEFEE`, expected
recharge-out cluster fee, ST `SELLTHRUFEE`, BAR A SLSFEE from ST transactions,
and BAR B DISBURSEMENT summary. All five fee tables for MMPP appear horizontally,
followed by all five GMM fee tables in the same strip. Each table has five columns: `CLUSTER`, `FEE SISTEM`,
`FEE TELKOMSEL`, `GAP`, and `KETERANGAN`; one spacer column separates adjacent
tables and the company groups. The month block has one `TOTAL` per table, no
combined MMPP+GMM total, and repeats vertically for each month. MMPP contains
PKY, MRT, BGI, TNT, TDR, and MRW; GMM contains BOLMONG and KOTAMOBAGU. GMM uses
two cluster rows and shows its TOTAL immediately after the second cluster. GMM
tables use the same cell borders as MMPP without spacer-column connectors. The
area below the GMM totals is merged into whitespace without
vertical borders. Fee values are gross; reversal rows are not netted.

`FEE SISTEM` for NGRS uses the recorded DB `RECHARGEFEE` amount; the Rp20
per-transaction value is a business rule, not a stored rate field. Expected
recharge-out fee uses the transaction count multiplied by Rp200; the count is
not a display column, and Rp200 is stated in the section title. ST and BAR A
SLSFEE use their recorded DB amounts. BAR B DISBURSEMENT uses the recorded
`DISBURSEMENT` `Sum_of_Kredit` amount. The supplied CMS workbook contained no
classifiable DISBURSEMENT rows, so this confirmed field mapping was not inferred
from that sample. The Finance report value is entered
manually in `FEE TELKOMSEL` for all five sections. `GAP` is a locked formula,
`FEE SISTEM - FEE TELKOMSEL`, and remains blank until its Telkomsel input is
entered. `KETERANGAN` is a locked formula on detail rows; TOTAL rows stay blank.
It is blank until a Telkomsel input exists, `SESUAI` when GAP is zero, and
otherwise shows `BELUM SESUAI, FEE FINPAY < TOTAL FEE YANG TERCATAT` or the
corresponding `>` message. Only `BELUM SESUAI` text is red; `SESUAI` stays black.
Company total rows sum each column, including partial Telkomsel and GAP inputs.

Coverage is checked for every configured cell and calendar day in every month.
Missing cell-days, malformed summary payloads, unexpected cells, or an incomplete
month fail before a Sheet request is made. Sheet13 must already exist; this flow
does not create or initialize a worksheet. Each month occupies a ten-row slot
in a 59-column A:BG block, indexed from the `2026-10` reporting boundary, with
two blank spacer rows before the next month. A full-width separator runs through
each company group in the middle of that gap; the AD company-gap column itself
has no border. Only the first block carries the MMPP/GMM company bands in Sheet
row 1; Sheet row 1 is frozen, and later blocks omit that company band while
repeating their table titles and column headers. Their first slot row stays
blank for alignment. Every fee-table title repeats the report month/year. The
old source/status metadata rows and global month title are omitted. MMPP and GMM company headers have
distinct soft colors and thick outer edges; both companies use the same cell grid borders.
The writer validates the company bands and each fee title, and refuses unmanaged
content or protections. Before replacing a detected eight-table synthetic
preview, it requires manual input cells and all following old-stride month blocks
through the latest complete month to be empty, and rejects content outside the
old grid. It also recognizes the exact prior ten-panel GMM whitespace merges;
unexpected merge or protection state fails closed. It rewrites
only the selected month's block; other months, workbook tabs, and workbook
sharing remain unchanged.

The layout follows the Finance reference's white, minimal format with Calibri
headers, centered horizontal/vertical alignment for every table cell, accounting
number formats, merged section/company titles, and hidden gridlines. Both MMPP
and GMM table cells retain the same grid borders. It removes
visible cluster IDs, per-row company labels, counts, and row-type fields. Rerunning a month rebuilds the complete block, resets that month's FEE TELKOMSEL
inputs, and recalculates its KETERANGAN formulas; this remains a stateless,
one-way Sheet view and does not preserve manual values across reruns.

One managed full-sheet protection locks Sheet13. Only FEE TELKOMSEL input ranges
are exceptions, each with a strict Finance-editor range protection; KETERANGAN
remains computed and locked.
`FINPAY_PROTECTION_EDITOR_EMAILS` is the input-cell allowlist and must be a subset
of `FINPAY_CELL_FINANCE_EMAILS`; the service-account writer can also rewrite those
inputs. Managed protection metadata is read and verified without reading cell
grids. Stale protections owned by this workflow are migrated to the new ranges;
unmanaged or duplicate protections fail closed. Protection coverage extends
through the latest complete reporting month. The flow does not change Drive-level
workbook sharing. It uses `drive.metadata.readonly` only to recognize the
spreadsheet's implicit owners when verifying protected-range editors. The Python
Script task uses the existing `finpay-pipeline:3.11` image; no new image build or
Python dependency is introduced.

The monthly schedule is `0 7 2 * *` in `Asia/Makassar` and is checked in with
`disabled: true`. Manual inputs default to `dry_run=true`, `write_gsheet=false`,
and an empty `report_month` (previous complete month); those defaults skip both
PostgreSQL and Google API calls. The schedule supplies live-write inputs but
remains disabled until separately deployed and explicitly activated.

The daily cell acquisition task also copies validated XLSX files to the Docker
host bind mount `/tmp/finpay inbox/<cluster>/<date>/<inbox_generation_sha256>/<cell>/`. The
filename inside each cell directory retains the previous convention:
`finpay-<cluster>(<DD-MM-YYYY>to<DD-MM-YYYY>).xlsx`. Each cohort is
checksum-verified and promoted as one content-addressed directory; changed sources
create a new generation rather than mixing versions. The scraper normalizes XLSX
core and ZIP metadata, so repeated exports with identical workbook contents produce
byte-identical files and reuse the same source generation. The key is derived from
the cluster/date/cell identities and source checksums, and is exposed as the
acquisition task's `inbox_generation_sha256` output. No inbox cleanup is scheduled.
Create the host directory before running the flow, and keep it restricted because
it contains raw financial source data.

The cell Sheet title scheme is `cluster_alias`, not the DigiPOS account code:

| DigiPOS account | Sheet prefix |
|---|---|
| `412110_B` | `PKY` |
| `422090_B` | `MRT` |
| `422100_B` | `TDR` |
| `422010_B` | `BGI` |
| `422180_B` | `MRW` |
| `422220_B` | `TNT` |
| `422140_B` | `KOTAMOB` |
| `422040_B` | `BOLMONG` |

Each prefix has `Summary`, `Invoice`, `Unusual`, and `Reversal` tabs (for example
`PKY`, `PKY Invoice`, `PKY Unusual`, `PKY Reversal`). Configure a copied
`finpay_cell_bulk_v1` flow's `cell_spreadsheet_name` and `cell_cluster_group`;
the group accepts one code, comma-separated codes, or `ALL`. The workbook ID is
optional if the exact name resolves to one file; duplicate names fail closed. With
no pinned ID, a missing exact-name workbook is created and shared only with the
configured Finance editors. A missing pinned ID fails rather than silently
rebinding to a new ID. Missing role tabs are created with their exact alias titles
and configured IDs when supplied. Existing workbook sharing and existing tabs are
left unchanged. Keep tab IDs stable; arbitrary retargeting to another workbook or
role is rejected. Assign each cluster to only one destination flow and give each
copied flow a unique ID.

Flow defaults read `FINPAY_CELL_SPREADSHEET_NAME` from Kestra secrets; optional
`FINPAY_CELL_SPREADSHEET_ID` pins the destination. `FINPAY_CELL_WRITER_EMAIL`
and `FINPAY_CELL_FINANCE_EMAILS` configure the writer and expected existing
Finance access identities.
A private deployment flow may set these values directly in its `variables` block.
Name-only creation places the new workbook in the service account's My Drive root;
pin a pre-created workbook ID when a specific folder or shared drive is required.

`finpay_cell_bulk_v1` accepts inclusive dates, a cluster selector, and 1-4 scrape
workers (default 2). It preflights every indexed export, retries only failed
acquisition chunks, then commits each cluster in one database transaction before
publishing each requested date block. A bounded checksummed cohort spool feeds
persistence; PostgreSQL COPY inserts only new source generations. Scraping is parallel by account, but
dates per account and database/Sheet writes stay serial. Use validated daily
exports; day and range remain separate entry points, and portal login remains
per cell/day.

Range flows take `start_date`, `end_date` (inclusive `YYYY-MM-DD`,
`Asia/Makassar`), and `cluster_id` (one configured numeric cluster, a
comma-separated group, or `ALL`). For example, cell `cluster_id=422180` selects
DigiPOS account `422180_B`; a cloned bulk flow can default it to `412110,422010`.
They process date/cluster work sequentially through awaited child flows and stop
on failure. Submit large backfills in smaller consecutive ranges: sequential
iteration limits active work, not the total Kestra task-run count.
No configuration upload or checksum input is required. Safety controls default
to `dry_run=true`, `write_gsheet=false`. These controls are optional, not extra
business inputs.

### Progress And Telegram

Current cell day, range, and bulk flows stream INFO progress into Kestra's Logs
tab. Acquisition reports the current cell, portal phase, attempt and completed
count; reporting logs validation, lock waits, commits, and Sheets chunk/readback
phases. Long operations emit a heartbeat every 30 seconds, identifying the current
phase and its elapsed time alongside full-stage elapsed time. Remaining-time
estimates reflect completed-count progress for the current role/total work scope;
they are approximate, not guaranteed. The range parent logs cohort `i/N`; open its
child execution for detailed progress. Heartbeats indicate a live process, not a
successful portal response or database commit. Source rows and credentials are
never included in these progress messages.

Set `send_telegram=true` to enable terminal cell alerts using the existing
`TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` Kestra secrets; it defaults to false,
and dry runs never notify. A successful DB/Sheets run sends a completion message
and a separate unusual alert when the requested cohort contains unusual rows.
Range runs notify per cluster/date child; bulk runs send one requested-range
summary. Unusual counts exclude unrelated stored history. DB-only successful runs
explicitly report Sheets as disabled. Failed/warning/killed runs send a status
alert when Kestra executes their terminal handler. Range failures always notify
from the parent, including orchestration failures before child launch. If a child
also fails, its alert and the parent status identify their distinct execution IDs.

Notification delivery is separate from financial success: inspect the
`notify_cell_result_telegram`, `notify_cell_bulk_result_telegram`, or the range's
`notify_cell_range_failure_telegram` post-run task
for delivery failures. A failed post-run notification does not change Kestra's
already-final execution state. Messages use plain text and one send attempt each;
an unconfirmed timeout is not automatically retried because Telegram may already
have accepted it. No Telegram plugin upgrade or bot-service change is required.

The cell day task graph is:

```text
validate_cell_sheet_targets (when Sheets output is enabled)
  -> resolve/create name-only workbook and ensure exact role worksheet IDs/titles
preflight_cell_database (non-dry runs only, before acquisition)
  -> read-only database/schema/table-privilege check
acquire_cell_cluster_day -> cell_sources_v2.zip
preprocess_cell_cluster_day -> cell_prepared_v1.json
persist_cell_sources_and_calculations -> database current rows
publish_cell_four_tabs -> requested Summary date block
```

Day and bulk workflows run the read-only database preflight before DigiPOS
acquisition when `dry_run=false`, using Kestra `FINPAY_TXN_DB_*` secrets mapped
to the package runtime's `FINPAY_DB_*` environment. `finpay` remains the shared
Top-Up/Telegram database; this package's target is `finpay_txn`. When
Sheets output is enabled, a target preflight runs before acquisition. It verifies
the configured workbook and role tabs, creating a name-only workbook or missing
role tabs when needed; only a new workbook is shared with configured Finance
editors. Dry runs skip both preflights and do not connect to PostgreSQL or Google.
The database preflight checks the
configured target and runtime role's schema/table privileges; it creates no
schema or tables and applies no DDL or migration. Cell schema setup remains an
explicit operation.

Bulk and range/day reporting tasks explicitly use the `cell_reporting_network`
flow variable. These local flow defaults must match the exact shared Docker
network name for the active Compose project (currently
`mmpp-finpay-range-test-20261126_mmpp-finance-network`); the range parent forwards its
value to each day child. Render the project-specific name when deploying to a
different Compose project.
`kestra.plugins.configurations` does not set this runner-instance property, so
every nested reporting `taskRunner` must declare `networkMode`. Cell acquisition
retains its separate host network. The selected reporting network must resolve
the database host and allow Google HTTPS access. The range expander timeout is
`PT3M` to allow its Google target preflight to complete without immediate retries.

Cell artifacts are size-bounded, with SHA-256 checks performed by application
code at specific task boundaries. Persistence does not create a Google client.
When Sheets output is enabled, the target preflight runs before acquisition or DB
writes. It opens the exact pinned workbook or resolves the unique configured name,
creates a missing name-only workbook, and ensures the exact account/role worksheet
IDs and titles. It shares only a newly created workbook with configured Finance
editors; existing workbook sharing and unmanaged protections remain unchanged.
Spreadsheet name/optional ID, writer, and Finance editor identities must be
configured. `write_gsheet=false` keeps the bulk
acquisition/preprocessing/DB path independent from Google writes.
Daily persistence validates and atomically replaces only the requested complete
cell/date cohort. It does not require other dates or clear the current cohort if
acquisition or validation fails; immutable source generations and row hashes are
retained. A standalone day or range publication reads persisted database facts,
then replaces or appends only each requested date block in Summary, Invoice,
Unusual, and Reversal, while reasserting the shared headers and Summary opening
row from the same database-derived matrix. Other dates remain in place. A range persists every
selected cluster/date before its publication pass begins; bulk likewise finishes
all selected persistence before publishing its requested date blocks. No Sheet
snapshot, publication epoch, or write-state row is used. Daily database results
never store cumulative SALDO; the Summary uses formulas so later balances
recalculate. Combined MANDIRI locates the next date's displayed
`TRANSFER MASUK DARI FINPAY` row and uses its KREDIT, sourced from the underlying
`CASHOUT APOLLO` measure. It displays `PENDING NEXT DAY` when that date is absent.
Each per-cell `CASH:cash:MANDIRI` Summary DEBET formula is temporarily editable
by configured Finance editors. A Sheet-only edit is not persisted or tracked;
republishing that date restores the DB-derived formula. Full-history coverage
checks remain for bulk calculations; the requested Sheet range itself is never
widened implicitly. The configured balance boundary remains `2026-10-01`, and
source balance evidence remains in the ledger.

Persistence reuses the same prepared bundle without duplicating evidence. A
standalone day, range child, or bulk run changes only its requested date block(s);
dates outside the selection remain intact. Rewriting a date block from current DB
rows is idempotent. The day publisher retains its configured retry schedule only
for retryable pre-write failures; post-write outcomes are gated without replay.
The HTTP adapter does not retry mutation requests. Review the target before any
explicitly authorized recovery after an ambiguous live outcome.

Existing cell flow IDs remain stable. Cell publication reads persisted database
history directly and does not emit or require a publication handoff artifact.

| Path | Acquisition | Reporting |
|---|---|---|
| Earlier cell interface | `finpay_digipos_cell_acquisition_v2` | `finpay_cell_reporting_v1` |
| Four-tab cell interface | `finpay_digipos_cell_acquisition_v3` | `finpay_cell_reporting_v2` |

YAML lives in [`../workflows/`](../workflows/). The runtime pin is Kestra `v1.3.26`;
use its `ForEach`/`taskrun.value` syntax, not the newer `Loop` syntax. Kestra
stores declared `outputFiles` and makes them available as downstream
`inputFiles`; those declarations do not establish automatic checksum validation.
Application code checks artifact hashes at task boundaries where implemented,
while database freshness checks separately protect selected persisted history.
Use task outputs for small metadata, not source rows.

### Cell Format

The current roster is defined in [`cell_contracts.py`](../cell_contracts.py):
`422040_B`, `422140_B`, `412110_B`, `422010_B`, `422090_B`, `422100_B`,
`422180_B`, and `422220_B`. Morowali is `422180_B`, not legacy `421318`.
Select each concrete cell, never `Semua Cell`, and retain a separate manifest
entry and source artifact per account/cell/date. Preserve exact portal identities;
download order and source `No` are not cell identifiers.

New cell tabs use cluster aliases, not numeric cluster codes:

| DigiPOS account | Tab prefix |
|---|---|
| `412110_B` | `PKY` |
| `422090_B` | `MRT` |
| `422100_B` | `TDR` |
| `422010_B` | `BGI` |
| `422180_B` | `MRW` |
| `422220_B` | `TNT` |
| `422140_B` | `KOTAMOB` |
| `422040_B` | `BOLMONG` |

Each prefix has `Summary`, `Invoice`, `Unusual`, and `Reversal` worksheets.
Exact alias titles and worksheet IDs are required contracts. A rename or ID change
requires a separately approved workbook/configuration change; the workflow fails
preflight on any mismatch. Missing role tabs are created by exact title, while
arbitrary workbook, worksheet ID, role, or account changes remain blocked.
Workflows may be copied per destination: set the copied flow's `cell_spreadsheet_name`
and `cell_cluster_group` (a single code, comma-separated group, or `ALL`).
With an empty `cell_spreadsheet_id`, the destination workbook is created by exact
name when absent; missing role tabs are created automatically. A pinned missing
ID blocks creation. Existing workbooks are never re-shared, and missing tabs are
not restored from prior snapshots.

The existing v3/v2 compatibility pair requires a schema-v2 configuration FILE,
its checksum, and the independent `FINPAY_CELL_CONFIG_SHA256` deployment pin.
Those old interfaces retain their explicit balance and target rules. The new
no-config entry points must not require that upload or pin.

Cell evidence uses the separate `finpay_cell_*_v1` relations. Each cluster has
four outputs: Summary, Invoice, Unusual, and Reversal, all in a dedicated workbook
distinct from the legacy target. Invoice has separate C1/C2/optional C3 panels
with CASH IN - NGRS, SELLTHRU, and ACCOUNTING sections. QRISDUWIT disbursement
dates appear inside Cash In, not in another cell detail worksheet. Cash In also
contains the legacy LinkAja expected-fee and in-cluster-fee rows. Each cell's
KREDIT values are formulas keyed by report date, cluster ID, and cell ID against
the shared `LinkAja` worksheet; fee values remain owned and written by the
separate LinkAja workflow.

The cell-aware `LinkAja` sheet uses three header rows: cluster titles, `CELL
<code>` headers, and `REPORT DATE` plus the expected and in-cluster fee metrics.
Each cluster has one shared date column followed by per-cell fee columns. `REPORT
DATE` is `DD/MM/YYYY` text. Invoice formulas use `INDEX`/`MATCH` on the cluster
and cell headers to locate the relevant columns, then sum the requested date. A
missing date/cell value returns zero as in the legacy invoice behavior.

FinPay preflight creates a header-only `LinkAja` tab in this cell-aware layout
when absent, including the current cluster/cell header blocks. It validates an
existing wide header and ensures a managed full-sheet protection without
rewriting LinkAja values or formatting. A non-cell or incompatible layout fails
closed. The separate LinkAja workflow remains the owner of fee values and sheet
formatting. Both workflows must target the same workbook.

Current Summary presentation uses shared A:C and cell blocks D:F, H:J, L:N.
The base alias tab (for example, `PKY`) is the detail-facing Summary view; this
cell-format layout does not create a separate `Detail` role. Each configured
cell-code block's `CASH:cash:MANDIRI` DEBET formula cell is opened to Finance;
all other Summary cells and the complete Invoice, Unusual, and Reversal tabs
remain locked. A manual edit replaces that formula in Sheets only; republishing
the same date restores the DB-derived formula and does not persist the override
or feed it into reversal calculations. Each configured Finance editor must
already have Drive-level edit access to an existing workbook; preflight never
changes existing workbook sharing. Invoice titles merge each panel as
`C1 | CELL 412111`, report-date columns are 140px,
and panels have three blank separator columns. Invoice days retain two blank
rows and continuous panel side rails. Unusual/Reversal display validated relative
CELL numbers 1-3, preserve semantic widths and muted stripes, and separate each
visible date with a top border. Source full cell codes remain in evidence.

All four role worksheets and the shared LinkAja source worksheet are ensured by
exact workbook and title before persistence when Sheets output is enabled.
Name-only missing workbooks and missing tabs are created; a pinned missing ID
fails closed. Only newly created workbooks are shared with configured Finance
editors. After selected data
is persisted, the publisher locates
each requested date from column A and inserts, replaces, or resizes only that
date's block. Range and bulk flows finish persistence for their full selection
before beginning the date-block publication pass. The publisher restores static
headers/opening rows and managed layout without rewriting other date blocks.
SALDO formulas recalculate over the persisted history; combined MANDIRI looks up
the following date's `TRANSFER MASUK DARI FINPAY` row and reads its KREDIT, sourced
from `CASHOUT APOLLO`. It displays `PENDING NEXT DAY` if that source date is unavailable. The database stores no publication snapshots or
`PENDING`/`IN_FLIGHT`/`UNKNOWN` write state. Date-block row mutations, values,
and target-date protection updates across the four role tabs share one
`spreadsheets.batchUpdate` when the payload fits the configured byte limit;
larger payloads split into bounded batches. The writer adds strict Finance-editor
protections only for the requested date; a rerun replaces only that date's
protections. Protections for other dates are preserved and validated against
planned row shifts. A valid legacy per-row MANDIRI protection on a non-target
date remains valid historical coverage; the requested date is the only date
migrated to managed per-cell protections. Unmappable or out-of-policy ranges fail
before writing. The whole-sheet computed protection is added when missing
and updated only when its policy or editable-range list changes; that single
update carries the complete exception list. Non-target protection drift fails
before the write instead of triggering a history-wide repair. Protection
metadata is refreshed inside the publication lock, and ambiguous duplicate
parent protections in the date-block publisher fail closed before the batch;
the legacy display-only path retains its existing duplicate cleanup. The publisher
migrates a legacy full-sheet Summary protection and publisher guards, and retires
legacy per-row MANDIRI protections only when they belong to the requested date.
Unmanaged protections and workbook sharing remain untouched. One targeted grid-data readback derives editable
Summary cells from the final A:C labels and verifies formulas after normalizing
Google Sheets' optional quotes around the simple `LinkAja` sheet name, along
with date-block values and white Invoice spacer fills. A separate metadata-only
readback verifies complete protection ranges so grid-range clipping cannot hide
per-cell Finance protections.
The current source configures the dedicated cell Google client with a 30-second
connection timeout and a 300-second response-read timeout (the prior source values
were 10/120 seconds). This source change does not update a deployed image
automatically; rebuild and deploy the image before relying on the new values in
Kestra. Google can spend up to 180 seconds processing one Sheets request, so the
client must not give up earlier. The timeout is a socket inactivity limit, not a
total job deadline, and cannot fix a broken VPN or network route.

Date blocks and writes remain sequential. A bulk publication lazily shares one
client across its clusters and dates so pacing does not reset between them. HTTPS request
attempts within each cell client are spaced at least 5 seconds apart, including
metadata, date-column/value readback, and writes. Fast calls sleep for the remaining interval; slow calls
already satisfy it. This limits one serial client to approximately 12 requests
per minute, below Sheets' 60-per-user-per-project read and write quotas. It does
not coordinate quota across other client instances, even in the same process,
or across separate processes/stacks using the same service account. Do not run
independent publishers concurrently against the same workbook without shared
quota coordination. A `ReadTimeout` is not proof of a quota rejection; HTTP 429 is the
explicit rate-limit response. The cell HTTP transport sets `max_retries=0`,
including for mutations. Kestra retry counts/backoff remain configured; the day
publisher raises only retryable pre-write failures, while post-write outcomes
are reported and fail through a no-retry verification gate.

Read-only metadata and value fetches retry HTTP 408/429/500/502/503/504,
Drive 403 rate/quota errors explicitly identified by `usageLimits`, and
request timeout/connection errors for at most six attempts with 2/4/8/16/32-second
backoff. Numeric `Retry-After` is honored only when finite and at most 60 seconds;
invalid or longer values fail closed. Authentication, permission, daily-limit,
disabled-API, and validation errors propagate immediately,
and `batch_update` or any other mutation is never retried.
A checksum proves integrity, not source authority: deployment must
restrict non-dry source imports to approved callers. Stored-coverage checks apply
to full-history bulk calculations; a date-scoped daily run validates its complete
cell/date cohort without requiring earlier dates or persisting a cumulative
balance. Formula-derived SALDO and MANDIRI recalculate from persisted source data.
Sheet-only MANDIRI edits are temporary: they replace the formula until a rerun
rewrites that date's block. They do not alter PostgreSQL or downstream reversal
calculations. Programmatic manual values, override records, and publication-state
gates remain unsupported.

A byte-different XLSX creates a new source generation because generation identity
includes the source-file SHA-256. If its normalized-row fingerprint and row count
are unchanged, the persisted business rows remain equivalent. Per-cell MANDIRI
formulas look up the following date's displayed `TRANSFER MASUK DARI FINPAY` row
and use its KREDIT, sourced from `CASHOUT APOLLO`; a manual Sheet edit is temporary
and is not persisted to PostgreSQL.

## Data Contracts

### Validation And Calculation

Source exports have exactly these 11 columns (order may vary):

```text
No, Transaction Date, Transaction ID, Saldo Awal, Kredit, Debet,
Saldo Akhir, Transaction Type, Transaction, Nomor RS, Remarks
```

The loader detects headers in the first ten rows. CSV accepts semicolon, comma,
pipe, or tab delimiters; XLSX preserves exact IDs, phone numbers, and literal
remarks. Required monetary values are integers, not manufactured zeroes.
`Transaction Date` uses `DD-MM-YYYY HH:MM:SS`. Integrity rejects rows with both
Kredit and Debet nonzero; both zero is allowed. Keep raw DigiPOS balances in the
ledger; cumulative SALDO is never persisted in the database and is calculated by
Sheet formulas from available report history. Missing history remains explicitly
unverified rather than being treated as zero activity.

- Preserve `raw_transaction_label`, source IDs, amounts, and `Remarks`; diagnostics belong in `unusual_reason`.
- Evaluate a transaction family consistently for unusual output and summary eligibility. Unknown labels/remarks quarantine the complete family. DISBURSEMENT is label-authoritative in cell summaries; its Remarks do not gate inclusion.
- Run unusual detection before calculation deduplication; some unusual families remain included for Finance review.
- Dedup compares all relevant columns except `No`, with timestamps at minute precision; it does not delete immutable evidence.
- Raw `RECHARGE` with the complete normalized remark `transaksi sellthru` is the no-companion SELLTHRU exception. Direct SELLTHRU does not inherit it; companions quarantine the standalone family.
- Recharge and reversal-recharge fee expectation/cap is Rp20. Normal SELLTHRU platform fees total Rp100; missing/incorrect ST fees remain flagged but included, while excess fee rows are excluded.
- The new cell reporting boundary is `2026-10-01`. For every supported cell day, normalize source `SELLTHRUSALESHOLD`/terminal `SLSHLD` to the separate `SELLTHRUSALESFEE` category, preserving raw labels, IDs, amounts, and `Remarks`. Normal ST requires platform fee companions totaling Rp100 and separately accounts the source SLSHOLD amount. The cell policy has no September retirement or annual expiry: both fees contribute to ST expected settlement and full-range balance calculations, and the hold line remains in Summary/Invoice even when zero. A daily date-scoped Summary leaves cumulative SALDO blank and unverified. A missing hold is not fabricated as a source row and remains Unusual; an observed zero-valued hold is present and remains zero.
- Recharge fee-only rows remain unusual but included. ST fee-only and unsupported `Reversal - ST*` families are unusual and excluded.
- Out-cluster relabeling and exact reversal linkage follow [`classification.py`](../classification.py); downstream code trusts prepared labels instead of relabeling twice.
- Characterize new labels and remark structures from source before extending allowlists.

Cell Summary, SALDO/ST expected settlement, and Invoice always include the
SLSHOLD line; empty/missing fee data projects as zero, while the Unusual rules
still distinguish an absent companion from an observed zero source row. This
cell policy must not change the legacy September behavior.

See [`classification.py`](../classification.py), [`dedup.py`](../dedup.py),
[`summary.py`](../summary.py), and [`cell_calculation.py`](../cell_calculation.py)
for the executable rules and their regression tests under [`tests/`](../../tests/).

### Artifacts And Persistence

For a fresh `finpay_txn` target, apply the schemas required by enabled flows while
connected as `finpay_txn`. Apply
[`003_finpay_cell_reporting_v1.sql`](../migrations/003_finpay_cell_reporting_v1.sql)
and
[`006_finpay_txn_runtime_privileges_v1.sql`](../migrations/006_finpay_txn_runtime_privileges_v1.sql)
only when cell workflows are enabled; 006 requires the cell relations from 003.
Migration 006 checks the target database and role, refuses non-empty retired
publication state, removes the empty legacy state tables, and grants the cell
runtime privileges.
Compose provisions `finpay_txn` as the database owner and the current Kestra
workflows reuse that role; the object grants do not remove owner-level privileges.
[`004_finpay_cell_remove_publication_state.sql`](../migrations/004_finpay_cell_remove_publication_state.sql)
and
[`005_finpay_cell_runtime_privileges_v1.sql`](../migrations/005_finpay_cell_runtime_privileges_v1.sql)
remain historical migrations guarded to `finpay`; do not run them on `finpay_txn`
or as part of this cutover.

Cell database state is split by purpose:

- Evidence: `finpay_cell_configs_v1`, `finpay_cell_sources_v1`,
  `finpay_cell_ledger_v1`, and `finpay_cell_calculations_v1` retain configuration,
  source generations/rows, and calculated results without replacing prior evidence.
- Current business state: `finpay_cell_current_v1` selects each cell/date's
  generation and calculation; `finpay_cell_current_results_v1` is its result view.
  Google Sheets is derived presentation output and owns no publication or reset state.

Exact reruns reuse evidence rows rather than duplicating them, but still update
`finpay_cell_current_v1.selected_at`. Fingerprints use canonical JSON: dictionary
keys are sorted, while list order is preserved.

## Publication Safety

- Keep date-block writes sequential and preserve the existing Kestra retry/backoff and 30-second cohort pause.
- Before persistence, resolve the exact workbook by pinned ID or unique exact name. Create a missing name-only workbook and missing alias tabs; a missing pinned ID fails closed. Share only new workbooks with configured Finance editors; preserve sharing on existing workbooks.
- Persist all selected range data before starting its Sheet publication pass. Locate date blocks by `REPORT DATE` in column A and replace only requested dates; repeated writes of the same persisted date block are idempotent.
- Batch each date's row mutations, four-role values, and managed protection updates into `spreadsheets.batchUpdate` requests. Precompute and size-check every planned batch before the first write; if any group cannot fit, reject the date with zero Sheet mutations. Split only after the complete plan passes that check. Remove only target-date legacy MANDIRI input holes and publisher guards; preserve valid non-target legacy coverage, unmanaged protections, and sharing. A targeted grid-data readback verifies values, normalized formulas, editable cells, and spacer fills; a metadata-only readback verifies complete protection ranges.
- Keep the existing day publisher retry/backoff configuration, but raise only retryable pre-write failures. A safe failure result after a write attempt is followed by a no-retry gate that fails the child flow and stops sequential range publication.
- Do not store publication snapshots, write statuses, manual MANDIRI overrides, or reset records. SALDO and combined MANDIRI are formula-derived from persisted date data.

## Run And Validate

Use Kestra UI or `POST /api/v1/{tenant}/executions/finance.finpay/{flow_id}`.
Only terminal `SUCCESS` is success; inspect task logs otherwise. Bulk/range
backfills process dates in ascending order and stop on failure; date-scoped day
requests can run independently. Keep schedules disabled until separately
approved commissioning.
The date-explicit range flow defaults `cell_finance_emails` from its secret-backed
flow variable and allows a per-execution override alongside the optional
`cell_spreadsheet_id` override. Keep source defaults secret-backed. For an
isolated test, pass the verified test-copy ID and the Finance editor identities
already granted access, without changing secrets or workbook sharing.

Before a cell-format production backfill, take a verified external backup and
baseline counts, then apply
[`003_finpay_cell_reporting_v1.sql`](../migrations/003_finpay_cell_reporting_v1.sql)
and
[`006_finpay_txn_runtime_privileges_v1.sql`](../migrations/006_finpay_txn_runtime_privileges_v1.sql)
to the approved target. Verify the target role's schema/table privileges before
processing. Run a dry-run canary, then one approved DB/Sheet canary with parity
and rerun checks before the chronological batch. Verify source coverage and
retained generations afterward.

Credentials remain in Kestra secrets: `DIGIPOS_PASSWORD`, `FINPAY_TXN_DB_*`, and
`GCP_SA_KEY`. Never place passwords, tokens, service-account keys, or source rows
in inputs, logs, code, or Git. Browser dependencies belong in the cell scraper
image, not a local Chromium installation.

Reporting `dry_run=true` never constructs DB/Google clients or sends alerts.
Acquisition dry runs still contact DigiPOS; the daily cell flow may also copy
validated XLSX files into its inbox when the bind mount is configured. Use
synthetic bundles for offline reporting checks. `write_gsheet=false` permits
DB-only processing, not Sheet writes. In `finpay_cell_day_v1`,
`publish_only=true` reads persisted facts and skips acquisition, preprocessing,
and persistence for that execution.

`tests/test_cell_synthetic_roundtrip.py` exercises preprocessing and persistence
against a disposable PostgreSQL database, then calls the real cell publisher
with a fake workbook. The test skips when `FINPAY_CELL_SYNTHETIC_DSN` is absent;
when it is set, missing or invalid `FINPAY_CELL_SYNTHETIC_DATABASE` or
`FINPAY_CELL_SYNTHETIC_USER` causes setup to fail. Its guard requires a matching
per-run `finpay_synthetic_<12 lowercase hex>` database and
`finpay_synthetic_user_<same suffix>` role, PostgreSQL 18.4, and loopback port
5432. It creates and drops a temporary schema: run it only against a newly
created, network-isolated disposable server with explicit test authorization,
never an existing or production database. The fake workbook test does not
validate Kestra orchestration or Google Sheets server behavior.

From repository root, with the cached `finpay-pipeline:3.11` runtime:

```bash
docker run --rm --pull never --network none \
  -e PYTHONDONTWRITEBYTECODE=1 -v "$PWD:/workspace:ro" -w /workspace \
  finpay-pipeline:3.11 python -m unittest discover -s finpay_pipeline/tests
git diff --check
```

The former scale runner depended on publication snapshots and is retired. It does
not measure the stateless date-block writer; the 1–2 minute per date/cluster
runtime target remains unverified by a full-range performance benchmark.

Validate cell workflow properties with the pinned native validator, not YAML alone:

```bash
docker run --rm --pull never --network none \
  -v "$PWD/finpay_pipeline/finpay_cluster_cell/workflows:/flows:ro" \
  -v "$PWD/config/kestra-validation.yml:/validation.yml:ro" \
  kestra/kestra:v1.3.26 flow validate /flows --local --config /validation.yml
```

Missing dependencies, skipped suites, or historical results are not fresh
verification. See [validation](../../../docs/validation.md),
[security](../../../docs/security.md), and [dependencies](../../../docs/dependencies.md)
before checks, live access, migrations, or builds. Rebuild affected images after
source/package changes only when authorized; source-mounted tests do not verify
image packaging.
