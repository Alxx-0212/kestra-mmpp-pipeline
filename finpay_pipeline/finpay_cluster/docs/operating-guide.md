# FinPay Legacy V5 Guide

This guide covers the previous cluster-format FinPay v5 path. Cell-format
reporting is maintained separately in the [cell-format guide](../../finpay_cluster_cell/docs/operating-guide.md).
Shared infrastructure setup belongs in the [repository README](../../../README.md).

## Workflows

The legacy range flow is `finpay_legacy_range_v1`; it invokes
`finpay_legacy_day_v1` and the retained daily v5 tasks. Legacy acquisition and
daily reporting are independent of the cell-format entry points.

The previous-format daily reporting flow has no Kestra trigger or schedule.
Upload one file or let acquisition call it through an awaited Subflow. Acquisition
v1 validates all six exports before starting any daily child, then processes them
sequentially. Its 05:00 `Asia/Makassar` previous-day schedule is disabled.

| Daily input | Meaning |
|---|---|
| `csv_file` | Required CSV/XLSX FILE. |
| `source_filename` | Original basename when Kestra stores the upload as `.upl`. |
| `dry_run` | Default `false`; compute without DB, Sheets, or notification writes. |
| `write_gsheet` | Default `true`; `false` retains DB persistence but skips Sheets and Telegram. |
| `send_telegram` | Default `true`; disable unusual alerts independently. |

Filename: `finpay-<cluster_id>(<DD-MM-YYYY>to<DD-MM-YYYY>).csv|xlsx`.
The first date determines reporting; the second is only matched syntactically.
The parser also accepts `_` instead of the opening parenthesis and an optional
closing `)` or `_`. Legacy `.xls` is explicitly rejected.

The legacy workbook is `Salinan dari Monitoring Finpay & LinkAja`:

| Cluster | Base worksheet |
|---|---|
| `411311` | `PKY` |
| `421306` | `MRT` |
| `421307` | `TDR` |
| `421315` | `BGI` |
| `421318` | `MRW` |
| `421320` | `TNT` |

Acquisition v1 takes `report_date`, defaults to `dry_run=true`, and passes
`write_gsheet`/`send_telegram` to daily children. `scrape_workers` is bounded to
1-6 (default 3); each browser has its own thread/session. Native XLSX download
and correlated DataTables fallback enforce the same source validation.

The previous-format flow IDs remain `finpay_digipos_acquisition_v1` and
`finpay_daily_pipeline_v5`. YAML is maintained in [`../workflows/`](../workflows/).
The runtime pin is Kestra `v1.3.26`; use its `ForEach`/`taskrun.value` syntax,
not the newer `Loop` syntax.

## Data Contracts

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
- Evaluate a transaction family consistently for unusual output and summary eligibility. Unknown labels/remarks quarantine the complete family. DISBURSEMENT is label-authoritative in v5; its Remarks do not gate inclusion.
- Run unusual detection before calculation deduplication; some unusual families remain included for Finance review.
- Dedup compares all relevant columns except `No`, with timestamps at minute precision; it does not delete immutable evidence.
- Raw `RECHARGE` with the complete normalized remark `transaksi sellthru` is the no-companion SELLTHRU exception. Direct SELLTHRU does not inherit it; companions quarantine the standalone family.
- Recharge and reversal-recharge fee expectation/cap is Rp20. Normal SELLTHRU platform fees total Rp100; missing/incorrect ST fees remain flagged but included, while excess fee rows are excluded.
- The previous-format family policy is effective-dated: before `2026-09-01`, normal ST requires `SELLTHRUSALESFEE`; the temporary legacy September rule retires that companion and quarantines incoming SLSFEE families; from `2026-10-01`, the legacy classifier recognizes the existing family again.
- Recharge fee-only rows remain unusual but included. ST fee-only and unsupported `Reversal - ST*` families are unusual and excluded.
- Out-cluster relabeling and exact reversal linkage follow [`classification.py`](../classification.py); downstream code trusts prepared labels instead of relabeling twice.
- Characterize new labels and remark structures from source before extending allowlists. The legacy October preprocessing change does not itself change legacy Sheet/invoice or monthly release contracts.

Legacy invoices include `BIAYA FEE BAR A ST (HOLD)` and its MANDIRI ST contribution
only before `2026-09-01`; September onward omits them. The October classification
restoration does not reinstate that legacy presentation. See
[`summary_sheets.py`](../summary_sheets.py) for this separate invoice cutoff.

## Artifacts And Persistence

The previous-format flow retains these task artifacts:
`validated.parquet`, `integrity_checked.parquet`, `preprocessed.parquet`,
`unusual.parquet`, `deduplicated.parquet`, `qrisduwit.parquet`,
`reversal.parquet`, `summary_ready.parquet`, and `summary.parquet`.
Raw persistence precedes preprocessing. Summary persistence uses only
summary-eligible rows, not every processed row.

| Previous-format table | Contents |
|---|---|
| `finpay_raw_transactions` | Validated source rows, including duplicates. |
| `finpay_transactions` | Summary-eligible calculation rows. |
| `finpay_unusual_transactions` | Unusual rows and separate diagnostics. |
| `finpay_qrisduwit_transactions` | QRISDUWIT details and disbursement dates. |
| `finpay_reversal_transactions` | Deduplicated reversal details. |
| `finpay_source_loads`, `finpay_ledger_events` | Append-only source generations and rows. |

Current compatibility batches replace `cluster_id + report_date`; corrected
sources supersede rather than delete evidence. Do not persist source `No` or
introduce surrogate IDs. Existing automatic compatibility-schema reconciliation
is legacy behavior, not permission to add implicit migrations.

Daily initialization applies
[`001_finpay_daily_source_evidence.sql`](../migrations/001_finpay_daily_source_evidence.sql);
monthly processing additionally applies
[`002_finpay_monthly_model.sql`](../migrations/002_finpay_monthly_model.sql).
Retain
[`001_finpay_transaction_model_legacy_compat.sql`](../migrations/001_finpay_transaction_model_legacy_compat.sql)
for compatibility/rollback. For a fresh `finpay_txn` target, apply the schemas
required by enabled legacy workflows while connected as `finpay_txn`. No business
history is copied from `finpay`: reprocess it from validated source exports into
the fresh transaction database. Incomplete or failed downloads must not clear
current data.

## Publication Safety

The previous-format writer replaces the requested date, grows row capacity, and
repairs the stable `LinkAja` reference worksheet before invoice formulas use it.
LinkAja source population remains outside this package.

The previous-format workflow remains separate: its sheets retain A:F cash flow
and H:K invoice panels, DETAIL/MANDIRI/Cash order, uppercase literal text, date
separators, and a legacy D-column MANDIRI input. Do not reuse these coordinates
or row-writing code for cell-format reporting; see the separate
[cell-format guide](../../finpay_cluster_cell/docs/operating-guide.md). The expected
pembelian fee is count times Rp200, distinct from the Rp20 transaction-fee cap.

On previous-format production sheets, each base alias sheet contains a
Detail/Cash section. The legacy writer exposes only the MANDIRI D cell on each
`CASH`/`MANDIRI` row to `FINPAY_MANDIRI_EDITOR_EMAILS`; all other Detail cells,
including the full Invoice area, remain protected. Keep MANDIRI-only editors out
of `FINPAY_PROTECTION_EDITOR_EMAILS`, which applies to other protected cells.

## Run And Validate

Use Kestra UI or `POST /api/v1/{tenant}/executions/finance.finpay/{flow_id}`.
Only terminal `SUCCESS` is success; inspect task logs otherwise. Legacy reruns
replace the requested cluster/date under the existing workflow contract.

From repository root, run the FinPay test suite in the cached `finpay-pipeline:3.11`
runtime:

```bash
docker run --rm --pull never --network none \
  -e PYTHONDONTWRITEBYTECODE=1 -v "$PWD:/workspace:ro" -w /workspace \
  finpay-pipeline:3.11 python -m unittest discover -s finpay_pipeline/tests
```

The pinned native flow validator and packaged legacy import smoke are documented
in the [legacy release notes](production-replication.md).

The former scale runner depended on publication snapshots and is retired. It does
not measure the current stateless date-block writer; the 1-2 minute per
date/cluster runtime target remains unverified by a full-range performance
benchmark.

See [validation](../../../docs/validation.md),
[security](../../../docs/security.md), and
[dependencies](../../../docs/dependencies.md) before checks, live access,
migrations, or builds.

## Monthly Settlement

Monthly processing is distinct from daily cash-flow reporting. The monthly flow
previews by default. Final publication requires complete expected dates, an
exclusive `Asia/Makassar` cutoff, exact-ID reversal resolution, the approved
preview fingerprint, approver identity, and the release gate. Preview must not
mutate frozen monthly snapshots. Daily reruns do not settle Odoo or authorize a
monthly close. Monthly artifacts are `finpay_monthly_result.json`,
`finpay_monthly_transactions.csv`, `finpay_monthly_categories.csv`, and
`finpay_monthly_exceptions.json`.

Finance decisions, remaining gates, and rollback requirements remain in the
[monthly implementation plan](reversal-monthly-implementation-plan.md).
