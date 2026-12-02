CREATE OR REPLACE VIEW linkaja_daily_fee_reconciliation_current_v AS
SELECT DISTINCT ON (
    reconciliation.cluster_id,
    reconciliation.report_date,
    reconciliation.fee_metric
)
    reconciliation.reconciliation_id,
    reconciliation.load_id,
    reconciliation.cluster_id,
    reconciliation.report_date,
    reconciliation.fee_metric,
    reconciliation.cluster_total,
    reconciliation.cell_total,
    reconciliation.difference,
    reconciliation.status,
    reconciliation.reason_code,
    reconciliation.cell_count,
    reconciliation.recorded_at,
    source.source_file,
    source.source_start_date,
    source.source_end_date
FROM linkaja_daily_fee_reconciliations AS reconciliation
JOIN linkaja_source_loads AS source
  ON source.load_id = reconciliation.load_id
ORDER BY
    reconciliation.cluster_id,
    reconciliation.report_date,
    reconciliation.fee_metric,
    reconciliation.recorded_at DESC,
    reconciliation.reconciliation_id DESC;
