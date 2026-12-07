/*
Daily LinkAja central-fee monitoring query.

Set cluster_id and the inclusive/exclusive report-date interval. EXPECTED FEE is
Rp200 per qualifying completed company-credit transaction. IN CLUSTER FEE is
the sum of recorded Fee values on completed original in-cluster ledger rows.
This is a gross posting-date view: a reversal does not deduct its original.
Monthly settlement applies reversal adjustment separately.
*/

WITH parameters AS (
    SELECT
        '411311'::TEXT AS cluster_id,
        DATE '2026-07-01' AS start_date,
        DATE '2026-08-01' AS end_date_exclusive
),
requested_dates AS (
    SELECT generated_date::DATE AS report_date
    FROM parameters
    CROSS JOIN GENERATE_SERIES(
        parameters.start_date,
        parameters.end_date_exclusive - 1,
        INTERVAL '1 day'
    ) AS generated_date
),
outbound_purchase_rows AS (
    SELECT
        raw.finalized_date AS report_date,
        raw.cluster_id,
        raw.transaction_id,
        raw.credit AS company_credit
    FROM linkaja_raw_transactions AS raw
    CROSS JOIN parameters
    WHERE raw.cluster_id = parameters.cluster_id
      AND raw.finalized_date >= parameters.start_date
      AND raw.finalized_date < parameters.end_date_exclusive
      AND LOWER(BTRIM(COALESCE(raw.transaction_status, ''))) = 'completed'
      AND NULLIF(BTRIM(raw.original_transaction_id), '') IS NULL
      AND raw.transaction_scenario = 'Digipos B2B Transfer'
      AND (
          raw.organization = raw.top_organization
          OR SUBSTRING(
              BTRIM(raw.parent_organization)
              FROM '^([0-9]+)[[:space:]]*-'
          ) = SUBSTRING(
              BTRIM(raw.top_organization)
              FROM '^([0-9]+)[[:space:]]*-'
          )
      )
      AND POSITION(
          'organization mfs purchase account' IN LOWER(raw.account)
      ) > 0
), outbound_transactions AS (
    SELECT report_date, cluster_id, transaction_id,
           SUM(company_credit) AS company_credit
    FROM outbound_purchase_rows
    GROUP BY report_date, cluster_id, transaction_id
    HAVING SUM(company_credit) > 0
), transaction_totals AS (
    SELECT report_date, COUNT(*) * 200 AS expected_fee
    FROM outbound_transactions
    GROUP BY report_date
),
in_cluster_fee_totals AS (
    SELECT
        report_date,
        COALESCE(SUM(fee), 0) AS in_cluster_fee,
        COUNT(*) FILTER (WHERE NOT has_recorded_fee)
            AS missing_fee_transaction_count
    FROM (
        SELECT
            raw.finalized_date AS report_date,
            raw.cluster_id,
            raw.transaction_id,
            COALESCE(SUM(raw.fee), 0) AS fee,
            BOOL_OR(raw.fee IS NOT NULL) AS has_recorded_fee
        FROM linkaja_raw_transactions AS raw
        CROSS JOIN parameters
        WHERE raw.cluster_id = parameters.cluster_id
          AND raw.finalized_date >= parameters.start_date
          AND raw.finalized_date < parameters.end_date_exclusive
          AND LOWER(BTRIM(COALESCE(raw.transaction_status, ''))) = 'completed'
          AND NULLIF(BTRIM(raw.original_transaction_id), '') IS NULL
          AND raw.transaction_scenario = 'Digipos B2B Transfer In Cluster'
        GROUP BY raw.finalized_date, raw.cluster_id, raw.transaction_id
    ) AS in_cluster_transactions
    GROUP BY report_date
),
raw_totals AS (
    SELECT
        raw.finalized_date AS report_date,
        COUNT(*) AS source_rows,
        STRING_AGG(DISTINCT raw.source_file, ', ' ORDER BY raw.source_file)
            AS source_file
    FROM linkaja_raw_transactions AS raw
    CROSS JOIN parameters
    WHERE raw.cluster_id = parameters.cluster_id
      AND raw.finalized_date >= parameters.start_date
      AND raw.finalized_date < parameters.end_date_exclusive
    GROUP BY raw.finalized_date
)
SELECT
    requested_dates.report_date,
    parameters.cluster_id,
    COALESCE(transaction_totals.expected_fee, 0) AS expected_fee,
    COALESCE(in_cluster_fee_totals.in_cluster_fee, 0) AS in_cluster_fee,
    COALESCE(in_cluster_fee_totals.missing_fee_transaction_count, 0)
        AS missing_fee_transaction_count,
    COALESCE(raw_totals.source_rows, 0) AS source_rows,
    COALESCE(raw_totals.source_file, '') AS source_file
FROM requested_dates
CROSS JOIN parameters
LEFT JOIN transaction_totals
  ON transaction_totals.report_date = requested_dates.report_date
LEFT JOIN in_cluster_fee_totals
  ON in_cluster_fee_totals.report_date = requested_dates.report_date
LEFT JOIN raw_totals
  ON raw_totals.report_date = requested_dates.report_date
ORDER BY requested_dates.report_date;
