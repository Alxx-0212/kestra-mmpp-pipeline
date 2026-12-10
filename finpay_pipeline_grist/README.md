# FinPay Grist Publisher

Separate Kestra entry points for the FinPay cell-format acquire, persist, and publish workflow. Acquisition, calculations, persistence, and report matrices are imported from `finpay_pipeline`; only target validation, publication, and destination notifications are Grist-specific.

The Grist image runs an exact-match, idempotent overlay for the cell DISBURSEMENT remark policy against its private runtime copy at build time. If the copied FinPay source already has the current policy, the overlay leaves it unchanged; it fails the image build on an unknown or mixed source context. It never edits the repository's existing `finpay_pipeline` files.

## Destination

Create two Grist documents:

- MMPP: PKY, MRT, BGI, TNT, TDR, and MRW.
- GMM: KOTAMOB and BOLMONG.

Each document needs these five tables. Column IDs and types must match exactly; use `Text` for string/JSON payload columns and `Int` for epochs, counts, and rupiah values.

`FinPayCellBatches`: `RecordKey`, `ClusterId`, `ClusterAlias`, `Company`, `ActiveEpoch`, `PendingEpoch`, `Status`, `Fingerprint`, `PendingFingerprint`, `StartDate`, `EndDate`, `SourceSelectionJson`, `ManualResetAuditJson`, `PendingStartDate`, `PendingEndDate`, `PendingSourceSelectionJson`, `PendingManualResetAuditJson`, `UpdatedAt`, `InputRevision`.

`FinPayCellMatrices`: `RecordKey`, `MatrixKey`, `ClusterId`, `ClusterAlias`, `Company`, `Role`, `Epoch`, `Fingerprint`, `Height`, `Width`, `LayoutJson`.

`FinPayCellRows`: `RecordKey`, `MatrixKey`, `ClusterId`, `ClusterAlias`, `Company`, `Role`, `Epoch`, `RowIndex`, `ReportDate`, `RowKey`, `RowSection`, `RowStripe`, `ValuesJson`, `PreviewJson`, `StyleCodesJson`.

`FinPayCellInputs`: `RecordKey`, `ClusterId`, `ClusterAlias`, `Company`, `ReportDate`, `CellCode`, `Value`, `UpdatedEpoch`, `UpdatedAt`.

`FinPayCellInputs` is an append-only edit log. Each widget edit gets a unique `RecordKey`; the highest Grist row ID is the current event for a date/cell. A null `Value` clears that date/cell without deleting its history.

`FinPayCellResets`: `RecordKey`, `ClusterId`, `ClusterAlias`, `Company`, `Epoch`, `CellCode`, `ReportDate`, `PreviousValueJson`, `ReplacementValueJson`.

The `widget_creator.html` file is the Grist Widget Creator source. Add a Custom widget bound to `FinPayCellBatches`, grant full document access, and paste the file contents into Widget Creator. The widget renders the saved cell-format style contract, including merged headers, column widths, borders, colors, row order, and frozen rows/columns. It uses text nodes for report values and appends a `FinPayCellInputs` event record for each MANDIRI edit; the newest Grist record ID wins for a date/cell. Cash-dependent rows are recalculated in memory on every render. Hide the generated tables from normal editor pages and allow only trusted Finance users to edit through the widget.

Editable MANDIRI entries remain in the rendered Summary matrix. Editing one updates the running total, MANDIRI amount, and SELISIH/status rows immediately. The widget does not recalculate transaction classifications or other business logic; those remain in the shared Python pipeline and are refreshed by Kestra.

The active epoch in `FinPayCellBatches` is the visibility marker. A report is displayed only after all four matrices and their rows pass readback. Publication sets the batch to `PREPARING` before reading editable inputs, locks the widget, and rechecks inputs before committing. Source corrections add reset epochs in `FinPayCellResets`; inputs with an older `UpdatedEpoch` remain stored but are masked until Finance re-enters them at the active epoch. Manual inputs are separate from versioned report rows, so report cleanup cannot delete Finance input records. Inactive data epochs are cleaned after activation; committed reset-audit rows remain available. A rerun reconciles interrupted `PREPARING` or `IN_FLIGHT` epochs without making them visible.

Writes are conservatively capped at 700 KB per request by this package. The Grist REST reference does not state a numeric body-size limit. Filtered reads request at most 250,001 records and fail closed above the package's 250,000-record safety bound.

## Configure Kestra

Add these secrets:

- `FINPAY_GRIST_BASE_URL`
- `FINPAY_GRIST_API_KEY`
- `FINPAY_GRIST_MMPP_DOC_ID`
- `FINPAY_GRIST_GMM_DOC_ID`

The Grist workflows use a separate database. Create these Kestra secrets:

- `FINPAY_GRIST_DB_HOST`
- `FINPAY_GRIST_DB_PORT`
- `FINPAY_GRIST_DB_NAME`
- `FINPAY_GRIST_DB_USER`
- `FINPAY_GRIST_DB_PASSWORD`

Select the cell schema migration from `../finpay_pipeline/cell_format/migrations/` for the actual target and verify its prerequisites before running the flows. Do not apply all migrations by filename: historical and `finpay_txn`-specific migrations have different target guards and can remove state tables. The workflow maps these secrets to the cell runtime's `FINPAY_DB_*` variables. Do not point them at the Google Sheets workflow database. DigiPOS and optional Telegram still use their existing secrets. No existing GSheet rows or manual inputs are imported; the Grist database starts empty and the workflow acquires/persists its own data. Re-enter any needed MANDIRI manual inputs in the Grist widget after the first publish. This change does not create the database or apply migrations.

Do not put API keys or financial data in this README or workflow source.

Build the reporting image from the repository root:

```bash
docker build -f finpay_pipeline_grist/Dockerfile -t finpay-cell-reporting-grist:2.0 .
```

Import `workflows/finpay_cell_grist_day_v1.yml`, `workflows/finpay_cell_grist_range_v1.yml`, and `workflows/finpay_cell_grist_bulk_v1.yml` into Kestra. The existing Google Sheets flows are unchanged. Grist write and dry-run inputs default to false and true respectively.

## Checks

### Synthetic Local End-To-End Test

The isolated test stack uses tmpfs for Grist and Postgres data and binds its
ports to loopback only. Set the local Grist boot key/session secret in the
ignored `tests/grist-test.env`. Store test-only Kestra credentials and the
base64-encoded Grist API key in the ignored `tests/kestra-test.env`; keep the
API key out of source and logs. Start the stack from the repository root:

```bash
docker compose \
  --project-name finpay-grist-e2e \
  --env-file finpay_pipeline_grist/tests/kestra-test.env \
  -f finpay_pipeline_grist/tests/kestra-test.compose.yml \
  up -d
```

The test data is ephemeral; removing or recreating these containers clears it.

Complete Grist first-run setup at `http://127.0.0.1:18485/boot` using the boot
key in the ignored test env file, then create a disposable API key and store its
base64 value as `SECRET_FINPAY_GRIST_TEST_API_KEY` in `kestra-test.env`. Apply
only `finpay_pipeline/cell_format/migrations/003_finpay_cell_reporting_v1.sql` to the fresh
`finpay_grist_test` database. Then run
`python3 finpay_pipeline_grist/tests/provision_test_grist.py`, import
`tests/flows/finpay_cell_grist_synthetic_range_e2e_v1.yml` into the test server,
and execute it with `start_date=2026-10-01`, `end_date=2026-10-05`, and the two
document IDs printed by the provisioner. The flow creates five days of synthetic
source files, persists them through the bulk cell pipeline, and publishes the
range to Grist without DigiPOS acquisition or Google Sheets access.

Run Python tests from the repository root:

```bash
python3 -m unittest discover -s finpay_pipeline_grist/tests -p 'test_*.py'
```

Run the widget formula check:

```bash
node --test finpay_pipeline_grist/tests/widget_recalc.test.mjs
```
