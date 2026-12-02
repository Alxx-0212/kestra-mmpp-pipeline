CREATE TABLE linkaja_daily_fee_reconciliations (
    reconciliation_id BIGSERIAL NOT NULL,
    load_id TEXT NOT NULL,
    cluster_id TEXT NOT NULL,
    report_date DATE NOT NULL,
    fee_metric TEXT NOT NULL,
    cluster_total NUMERIC(20, 2) NOT NULL,
    cell_total NUMERIC(20, 2) NOT NULL,
    difference NUMERIC(20, 2) NOT NULL,
    status TEXT NOT NULL,
    reason_code TEXT,
    cell_count INTEGER NOT NULL DEFAULT 0,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT linkaja_daily_fee_reconciliations_pkey
        PRIMARY KEY (reconciliation_id),
    CONSTRAINT linkaja_daily_fee_reconciliations_load_fk
        FOREIGN KEY (load_id)
        REFERENCES linkaja_source_loads (load_id),
    CONSTRAINT linkaja_daily_fee_reconciliations_run_metric_key
        UNIQUE (load_id, cluster_id, report_date, fee_metric),
    CONSTRAINT linkaja_daily_fee_reconciliations_metric_check
        CHECK (fee_metric IN (
            'EXPECTED_RECHARGE_OUT',
            'DIGIPOS_B2B_TRANSFER_IN'
        )),
    CONSTRAINT linkaja_daily_fee_reconciliations_status_check
        CHECK (status IN ('RECONCILED', 'UNRECONCILED')),
    CONSTRAINT linkaja_daily_fee_reconciliations_reason_check
        CHECK (reason_code IS NULL OR reason_code = 'TOTAL_MISMATCH'),
    CONSTRAINT linkaja_daily_fee_reconciliations_cell_count_check
        CHECK (cell_count >= 0),
    CONSTRAINT linkaja_daily_fee_reconciliations_difference_check
        CHECK (difference = cell_total - cluster_total),
    CONSTRAINT linkaja_daily_fee_reconciliations_status_consistency_check
        CHECK (
            (status = 'RECONCILED' AND difference = 0 AND reason_code IS NULL)
            OR (status = 'UNRECONCILED' AND reason_code IS NOT NULL)
        )
);

CREATE INDEX linkaja_daily_fee_reconciliations_current_idx
ON linkaja_daily_fee_reconciliations (
    cluster_id,
    report_date,
    fee_metric,
    recorded_at DESC,
    reconciliation_id DESC
);

CREATE VIEW linkaja_daily_fee_reconciliation_current_v AS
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
    source.ingested_at DESC,
    reconciliation.reconciliation_id DESC;
