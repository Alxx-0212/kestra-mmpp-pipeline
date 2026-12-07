import os
import unittest
from pathlib import Path
from unittest.mock import patch

import linkaja_fee_pipeline

from linkaja_fee_pipeline.migrations import (
    CURRENT_TRANSACTION_VIEW_COLUMN_ORDER,
    CURRENT_TRANSACTION_VIEW_COLUMNS,
    CURRENT_TRANSACTION_COLUMNS,
    DAILY_FEE_RECONCILIATION_TABLE_COLUMNS,
    DASHBOARD_VIEW_COLUMNS,
    MONTHLY_FEE_SUMMARY_VIEW_COLUMNS,
    _load_migrations,
    latest_linkaja_schema_version,
)
from linkaja_fee_pipeline.sql import (
    AFFECTED_DATES_STATEMENT,
    CELL_FORMAT_DETECTION_STATEMENT,
    CELL_FEE_SUMMARY_STATEMENT,
    DAILY_SUMMARY_STATEMENT,
    DAILY_GROSS_FEE_ROWS_CTES,
    FEE_SUMMARY_STATEMENT,
    INSERT_MONTHLY_STAGE_STATEMENT,
    LOAD_COUNTS_STATEMENT,
    MONTHLY_DAILY_RAW_STATEMENT,
    MONTHLY_FEE_SUMMARY_STATEMENT,
    MONTHLY_UNRESOLVED_REVERSALS_STATEMENT,
    REPLACE_RAW_STATEMENTS,
    STAGE_CONFLICTS_STATEMENT,
    REPLACE_SOURCE_LOAD_STATEMENTS,
    INSERT_LEDGER_VERSION_STATEMENT,
)


class LinkAjaDatabaseSchemaContractTest(unittest.TestCase):
    def test_default_dsn_uses_linkaja_database_variables(self):
        env = {
            "LINKAJA_DB_HOST": "linkaja-postgres",
            "LINKAJA_DB_PORT": "55432",
            "LINKAJA_DB_NAME": "linkaja",
            "LINKAJA_DB_USER": "linkaja_app",
            "LINKAJA_DB_PASSWORD": "test-linkaja-password",
            "FINPAY_DB_HOST": "finpay-postgres",
            "FINPAY_DB_NAME": "finpay",
            "FINPAY_DB_USER": "finpay_app",
            "FINPAY_DB_PASSWORD": "test-finpay-password",
        }

        with patch.dict(os.environ, env, clear=True):
            dsn = linkaja_fee_pipeline.linkaja_postgres_dsn_from_env()

        self.assertEqual(
            dsn,
            "host=linkaja-postgres port=55432 dbname=linkaja "
            "user=linkaja_app password=test-linkaja-password",
        )

    def test_daily_and_monthly_flows_use_linkaja_secrets(self):
        package_root = Path(__file__).parents[1]
        workflow_paths = (
            package_root / "workflows" / "linkaja_fee_pipeline.yml",
            package_root / "workflows" / "linkaja_monthly_materialization.yml",
        )

        for workflow_path in workflow_paths:
            source = workflow_path.read_text(encoding="utf-8")
            for suffix in ("HOST", "PORT", "NAME", "USER", "PASSWORD"):
                key = f"LINKAJA_DB_{suffix}"
                self.assertIn(f"{key}: \"{{{{ secret('{key}') }}}}\"", source)
            self.assertNotIn("secret('FINPAY_DB_", source)

    def test_migrations_are_contiguous_and_current(self):
        migrations = _load_migrations()

        self.assertEqual(
            [migration.version for migration in migrations],
            [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15],
        )
        self.assertEqual(latest_linkaja_schema_version(), 15)
        self.assertTrue(all(len(migration.checksum) == 64 for migration in migrations))

    def test_daily_cell_fee_reconciliation_audit_is_versioned(self):
        migration_path = (
            Path(__file__).parents[1]
            / "migrations"
            / "014_daily_fee_reconciliation_audit.sql"
        )
        normalized = " ".join(
            migration_path.read_text(encoding="utf-8").lower().split()
        )

        self.assertIn(
            "linkaja_daily_fee_reconciliation_current_v",
            DASHBOARD_VIEW_COLUMNS,
        )
        self.assertIn("create table linkaja_daily_fee_reconciliations", normalized)
        self.assertEqual(
            DAILY_FEE_RECONCILIATION_TABLE_COLUMNS,
            {
                "reconciliation_id",
                "load_id",
                "cluster_id",
                "report_date",
                "fee_metric",
                "cluster_total",
                "cell_total",
                "difference",
                "status",
                "reason_code",
                "cell_count",
                "recorded_at",
            },
        )
        self.assertIn("status in ('reconciled', 'unreconciled')", normalized)
        self.assertIn("difference = cell_total - cluster_total", normalized)
        self.assertIn("linkaja_daily_fee_reconciliation_current_v", normalized)

    def test_reconciliation_current_view_uses_latest_audit_recording_time(self):
        migration_path = (
            Path(__file__).parents[1]
            / "migrations"
            / "015_daily_fee_reconciliation_view_recency.sql"
        )
        normalized = " ".join(
            migration_path.read_text(encoding="utf-8").lower().split()
        )

        self.assertIn(
            "create or replace view linkaja_daily_fee_reconciliation_current_v",
            normalized,
        )
        self.assertIn("reconciliation.recorded_at desc", normalized)
        self.assertIn("reconciliation.reconciliation_id desc", normalized)
        self.assertNotIn("source.ingested_at desc", normalized)

    def test_final_transaction_schema_keeps_facts_not_report_amounts(self):
        self.assertIn("source_fee", CURRENT_TRANSACTION_COLUMNS)
        self.assertIn("source_ledger_row_count", CURRENT_TRANSACTION_COLUMNS)
        self.assertIn("ledger_debit_total", CURRENT_TRANSACTION_COLUMNS)
        self.assertIn("ledger_credit_total", CURRENT_TRANSACTION_COLUMNS)
        self.assertIn("has_company_purchase_account", CURRENT_TRANSACTION_COLUMNS)
        self.assertIn("reversal_resolution_status", CURRENT_TRANSACTION_COLUMNS)
        self.assertIn("is_unusual", CURRENT_TRANSACTION_COLUMNS)
        self.assertIn("unusual_reason_codes", CURRENT_TRANSACTION_COLUMNS)
        self.assertIn("report_month", CURRENT_TRANSACTION_COLUMNS)
        self.assertIn("calculation_cutoff", CURRENT_TRANSACTION_COLUMNS)
        self.assertIn("materialization_id", CURRENT_TRANSACTION_COLUMNS)
        self.assertIn("materialized_at", CURRENT_TRANSACTION_COLUMNS)
        self.assertNotIn("expected_fee", CURRENT_TRANSACTION_COLUMNS)
        self.assertNotIn("reversal_in_cluster_fee", CURRENT_TRANSACTION_COLUMNS)
        self.assertNotIn("report_month", CURRENT_TRANSACTION_VIEW_COLUMNS)
        self.assertIn("monthly_payable_fee", MONTHLY_FEE_SUMMARY_VIEW_COLUMNS)
        self.assertIn("calculation_status", MONTHLY_FEE_SUMMARY_VIEW_COLUMNS)

    def test_dashboard_views_keep_fee_and_bank_evidence_separate(self):
        self.assertEqual(
            set(DASHBOARD_VIEW_COLUMNS),
            {
                "linkaja_daily_fee_reconciliation_v",
                "linkaja_daily_fee_reconciliation_current_v",
                "linkaja_withdrawal_events_v",
                "linkaja_mandiri_settlement_cycles_v",
                "linkaja_reconciliation_exceptions_v",
                "linkaja_load_freshness_v",
            },
        )
        migration_path = (
            Path(__file__).parents[2]
            / "linkaja_fee_pipeline"
            / "migrations"
            / "008_dashboard_reconciliation_views.sql"
        )
        normalized = " ".join(
            migration_path.read_text(encoding="utf-8").lower().split()
        )
        self.assertIn("expected_out_cluster_rp200", normalized)
        self.assertIn("ppob_agent_telco_fee", normalized)
        self.assertIn("pending_bank_evidence", normalized)
        self.assertIn("interval_start_exclusive", normalized)
        self.assertIn("interval_end_inclusive", normalized)
        self.assertIn("settlement_cycle_number", normalized)
        self.assertIn(
            "rows between unbounded preceding and 1 preceding",
            normalized,
        )
        self.assertIn("where transaction.is_withdrawal_event", normalized)
        self.assertNotIn("next available withdrawal", normalized)

    def test_live_signed_amount_is_ledger_scoped_and_beside_ledger_totals(self):
        self.assertEqual(
            CURRENT_TRANSACTION_VIEW_COLUMN_ORDER[12:16],
            (
                "ledger_debit_total",
                "ledger_credit_total",
                "signed_amount",
                "source_fee",
            ),
        )
        migration_path = (
            Path(__file__).parents[2]
            / "linkaja_fee_pipeline"
            / "migrations"
            / "006_ledger_signed_amount.sql"
        )
        normalized = " ".join(
            migration_path.read_text(encoding="utf-8").lower().split()
        )
        self.assertIn(
            "base.ledger_debit_total - base.ledger_credit_total "
            "as signed_amount",
            normalized,
        )
        self.assertNotIn(
            "company_credit - base.company_debit as signed_amount",
            normalized,
        )

    def test_monthly_transform_includes_non_company_transactions(self):
        normalized = " ".join(INSERT_MONTHLY_STAGE_STATEMENT.lower().split())

        self.assertNotIn("company_transactions", normalized)
        self.assertNotIn("where company_row_count > 0", normalized)
        self.assertIn("from linkaja_transaction_base_v as base", normalized)
        self.assertIn("insert into linkaja_month_snapshot_stage", normalized)

    def test_raw_replacement_uses_cluster_transaction_identity(self):
        delete_statement = " ".join(REPLACE_RAW_STATEMENTS[0].lower().split())

        self.assertIn(
            "select distinct cluster_id, transaction_id from linkaja_raw_stage",
            delete_statement,
        )
        self.assertNotIn("incoming.finalized_date", delete_statement)

    def test_source_generation_supersession_is_exact_file_scope_not_date_overlap(self):
        from linkaja_fee_pipeline.sql import REPLACE_SOURCE_LOAD_STATEMENTS

        supersede = " ".join(REPLACE_SOURCE_LOAD_STATEMENTS[0].lower().split())
        link = " ".join(REPLACE_SOURCE_LOAD_STATEMENTS[1].lower().split())
        self.assertIn("source_file = %(source_file)s", supersede)
        self.assertIn("source_start_date is not distinct from %(source_start_date)s", supersede)
        self.assertIn("source_end_date is not distinct from %(source_end_date)s", supersede)
        self.assertNotIn("coalesce(source_end_date", supersede)
        self.assertIn("source_file = %(source_file)s", link)
        self.assertIn("source_start_date is not distinct from %(source_start_date)s", link)
        self.assertIn("source_end_date is not distinct from %(source_end_date)s", link)
        self.assertIn("order by valid_to desc nulls last, load_id desc limit 1", link)
        self.assertIn("and not is_current", link)

    def test_ledger_versions_are_append_only_and_raw_table_is_current_state(self):
        insert = " ".join(INSERT_LEDGER_VERSION_STATEMENT.lower().split())
        self.assertIn("insert into linkaja_ledger_versions", insert)
        self.assertIn("on conflict (load_id, source_row_number) do update", insert)
        self.assertNotIn("delete from linkaja_ledger_versions", insert)
        self.assertNotIn("is_current", insert)

    def test_row_current_migration_repairs_load_and_transaction_generations(self):
        migration_path = (
            Path(__file__).parents[1]
            / "migrations"
            / "012_row_scoped_source_current.sql"
        )
        normalized = " ".join(migration_path.read_text(encoding="utf-8").lower().split())
        self.assertIn("partition by cluster_id, source_file, source_start_date, source_end_date", normalized)
        self.assertNotIn("update linkaja_ledger_versions", normalized)
        self.assertIn("partition by cluster_id, source_file, source_start_date, source_end_date", normalized)
        self.assertIn("create unique index linkaja_source_loads_current_identity_idx", normalized)

    def test_source_generation_replaces_exact_file_not_overlapping_date_ranges(self):
        supersede_load = " ".join(REPLACE_SOURCE_LOAD_STATEMENTS[0].lower().split())
        insert_load = " ".join(REPLACE_SOURCE_LOAD_STATEMENTS[1].lower().split())
        self.assertIn("source_file = %(source_file)s", supersede_load)
        self.assertIn("source_start_date is not distinct from %(source_start_date)s", supersede_load)
        self.assertIn("source_end_date is not distinct from %(source_end_date)s", supersede_load)
        self.assertIn("load_id <> %(load_id)s", supersede_load)
        self.assertNotIn("coalesce(source_end_date", supersede_load)
        self.assertIn("source_file = %(source_file)s", insert_load)
        self.assertIn("on conflict (load_id) do update", insert_load)

    def test_daily_writer_keeps_versions_append_only_and_updates_compatibility_raw(self):
        from pathlib import Path

        source = (Path(__file__).parents[1] / "database.py").read_text(encoding="utf-8")
        self.assertIn("cursor.execute(INSERT_LEDGER_VERSION_STATEMENT)", source)
        self.assertIn("for statement in REPLACE_RAW_STATEMENTS", source)
        self.assertNotIn("SUPERSEDE_LEDGER_VERSIONS_STATEMENT", source)

    def test_affected_dates_come_from_preserved_refresh_scope(self):
        normalized = " ".join(AFFECTED_DATES_STATEMENT.lower().split())

        self.assertIn("from linkaja_affected_dates", normalized)

    def test_daily_fee_measures_are_calculated_from_transaction_facts(self):
        normalized = " ".join(DAILY_SUMMARY_STATEMENT.lower().split())

        self.assertIn("from linkaja_transactions_current_v", normalized)
        self.assertNotIn("transactions.expected_fee", normalized)
        self.assertNotIn("transactions.reversal_in_cluster_fee", normalized)
        self.assertIn("%(expected_fee_per_transaction)s", normalized)
        self.assertIn("%(in_cluster_fee_per_transaction)s", normalized)
        self.assertIn("%(reversal_in_cluster_fee_per_transaction)s", normalized)
        self.assertIn("reversal_resolution_status = 'complete'", normalized)
        self.assertIn("reversal_resolution_status = 'unresolved'", normalized)
        self.assertGreaterEqual(normalized.count("not transactions.is_reversed"), 2)

        fee_normalized = " ".join(FEE_SUMMARY_STATEMENT.lower().split())
        shared_gross_rows = " ".join(DAILY_GROSS_FEE_ROWS_CTES.lower().split())
        self.assertIn(shared_gross_rows, fee_normalized)
        self.assertIn("outbound_purchase_rows as", fee_normalized)
        self.assertIn("from outbound_fee_rows", fee_normalized)
        self.assertIn("having sum(company_credit) > 0", fee_normalized)
        self.assertIn("from in_cluster_fee_rows", fee_normalized)
        self.assertIn("coalesce(sum(fee), 0) as in_cluster_fee", fee_normalized)
        self.assertIn("in_cluster_fee_transactions as", fee_normalized)
        self.assertIn("count(*) filter (where not has_recorded_fee)", fee_normalized)
        self.assertNotIn("in_cluster_fee_per_transaction", fee_normalized)
        self.assertNotIn("is_reversed", fee_normalized)

    def test_stage_rejects_inconsistent_finalized_times(self):
        normalized = " ".join(STAGE_CONFLICTS_STATEMENT.lower().split())

        self.assertIn(
            "count(distinct finalized_time) as finalized_times",
            normalized,
        )
        self.assertIn("or count(distinct finalized_time) > 1", normalized)
        self.assertIn("company_organizations", normalized)
        self.assertIn("parent_organization", normalized)

    def test_cell_fee_summary_uses_account_side_by_scenario(self):
        normalized = " ".join(CELL_FEE_SUMMARY_STATEMENT.lower().split())

        self.assertIn("outbound_fee_rows as", normalized)
        self.assertIn("raw.organization", normalized)
        self.assertIn("having sum(company_credit) > 0", normalized)
        self.assertIn("raw.parent_organization", normalized)
        self.assertIn("linkaja_ledger_versions", normalized)
        self.assertIn("sum(fee_rows.fee)", normalized)
        self.assertIn("outbound_rows.cell_id", normalized)
        self.assertIn("in_cluster_fee_rows as", normalized)
        self.assertNotIn("in_cluster_fee_missing_rows", normalized)
        self.assertNotIn("transactions.is_reversed", normalized)
        self.assertIn("cell_organizations as", normalized)
        self.assertNotIn("raw.fee > 0", normalized)
        self.assertNotIn("in_cluster_fee_per_transaction", normalized)
        self.assertIn(
            " ".join(DAILY_GROSS_FEE_ROWS_CTES.lower().split()),
            normalized,
        )

    def test_daily_fee_report_uses_gross_rows_and_source_fee_amounts(self):
        report_path = (
            Path(__file__).parents[1]
            / "queries"
            / "linkaja_daily_fee_report.sql"
        )
        normalized = " ".join(report_path.read_text(encoding="utf-8").lower().split())

        self.assertIn("count(*) filter", normalized)
        self.assertIn("sum(raw.fee)", normalized)
        self.assertIn("outbound_transactions as", normalized)
        self.assertIn("having sum(company_credit) > 0", normalized)
        self.assertNotIn("raw.credit > 0", normalized)
        self.assertIn("raw.transaction_scenario = 'digipos b2b transfer'", normalized)
        self.assertIn("missing_fee_transaction_count", normalized)
        self.assertNotIn("is_reversed", normalized)
        self.assertNotIn(") * 20 as in_cluster_fee", normalized)

    def test_cell_format_detection_checks_source_hierarchy(self):
        normalized = " ".join(CELL_FORMAT_DETECTION_STATEMENT.lower().split())

        self.assertIn("linkaja_raw_transactions", normalized)
        self.assertIn("linkaja_ledger_versions", normalized)
        self.assertIn("parent_organization", normalized)
        self.assertIn("select exists", normalized)

    def test_cell_purchase_account_scope_is_added_without_editing_applied_views(self):
        migration_path = (
            Path(__file__).parents[1]
            / "migrations"
            / "013_cell_purchase_account_scope.sql"
        )
        normalized = " ".join(
            migration_path.read_text(encoding="utf-8").lower().split()
        )

        self.assertIn("create or replace view linkaja_transaction_base_v", normalized)
        self.assertIn("raw.parent_organization", normalized)
        self.assertIn("organization mfs purchase account", normalized)
        self.assertIn("raw.organization = raw.top_organization", normalized)

    def test_daily_persistence_does_not_write_monthly_snapshot(self):
        normalized = " ".join(LOAD_COUNTS_STATEMENT.lower().split())

        self.assertIn("from linkaja_transactions_current_v", normalized)
        self.assertNotIn("updated_load_id = %(load_id)s", normalized)

    def test_runtime_and_published_monthly_calculations_share_fee_contract(self):
        runtime = " ".join(MONTHLY_FEE_SUMMARY_STATEMENT.lower().split())
        migration_path = (
            Path(__file__).parents[2]
            / "linkaja_fee_pipeline"
            / "migrations"
            / "007_monthly_fee_category_stability.sql"
        )
        published = " ".join(
            migration_path.read_text(encoding="utf-8").lower().split()
        )

        for normalized in (runtime, published):
            self.assertIn("transaction.source_fee = 200::numeric", normalized)
            self.assertIn("transaction.source_fee as fee_amount", normalized)
            self.assertIn("where not transaction.is_reversal", normalized)
            self.assertIn("where not is_reversed", normalized)
            self.assertIn("incomplete_missing_fee", normalized)
            self.assertIn("general to purchase b2b transfer agent telco", normalized)
            self.assertIn("fee_categories as", normalized)
            self.assertIn("aggregate.active_missing_fee_count", normalized)
            self.assertNotIn("transaction.company_credit", normalized)
            self.assertNotIn("digipos_debet_variance", normalized)
        self.assertIn("cross join fee_categories", published)

    def test_daily_fee_report_is_gross_and_detail_query_keeps_reversal_measures(self):
        query_directory = (
            Path(__file__).parents[2]
            / "linkaja_fee_pipeline"
            / "queries"
        )
        gross_query = " ".join(
            (query_directory / "linkaja_daily_fee_report.sql")
            .read_text(encoding="utf-8")
            .lower()
            .split()
        )
        self.assertIn("sum(raw.fee)", gross_query)
        self.assertNotIn("is_reversed", gross_query)

        detail_query = " ".join(
            (query_directory / "linkaja_daily_detail_measures.sql")
            .read_text(encoding="utf-8")
            .lower()
            .split()
        )
        self.assertIn("not is_reversed", detail_query)
        self.assertIn("reversal_in_cluster_fee", detail_query)

    def test_monthly_preview_exposes_reversal_aware_daily_raw_rows(self):
        normalized = " ".join(MONTHLY_DAILY_RAW_STATEMENT.lower().split())

        self.assertIn("from linkaja_month_snapshot_stage", normalized)
        self.assertIn("transaction.report_date", normalized)
        self.assertIn("transaction.ledger_debit_total", normalized)
        self.assertIn("transaction.ledger_credit_total", normalized)
        self.assertIn("transaction.signed_amount", normalized)
        self.assertIn("reversal_resolution_status = 'complete'", normalized)
        self.assertIn("reversal_resolution_status = 'unresolved'", normalized)
        self.assertIn("not transaction.is_reversal", normalized)
        self.assertIn("transaction.is_reversed", normalized)

    def test_monthly_unresolved_analysis_uses_ids_and_frozen_cutoff(self):
        normalized = " ".join(
            MONTHLY_UNRESOLVED_REVERSALS_STATEMENT.lower().split()
        )

        self.assertIn("join linkaja_reversal_edges_current_v", normalized)
        self.assertIn("edge.resolution_status <> 'complete'", normalized)
        self.assertIn(
            "reversal.finalized_at_local < %(calculation_cutoff)s",
            normalized,
        )
        self.assertNotIn("company_credit =", normalized)
        self.assertNotIn("ledger_debit_total =", normalized)

    def test_monthly_workflow_can_write_review_sheet(self):
        workflow_path = (
            Path(__file__).parents[2] / "linkaja_fee_pipeline" / "workflows" / "linkaja_monthly_materialization.yml"
        )
        normalized = " ".join(
            workflow_path.read_text(encoding="utf-8").lower().split()
        )

        self.assertIn("linkaja_daily_raw_calculation.csv", normalized)
        self.assertIn("linkaja_unresolved_reversals.csv", normalized)
        self.assertIn("write_gsheet", normalized)
        self.assertIn("write_linkaja_monthly_to_gsheet", normalized)
        self.assertIn("gcp_sa_key", normalized)
        self.assertIn("linkaja_google_write_result.json", normalized)
        self.assertNotIn("next available withdrawal", normalized)

    def test_daily_workflow_persists_and_publishes_fee_summary_only(self):
        workflow_path = Path(__file__).parents[2] / "linkaja_fee_pipeline" / "workflows" / "linkaja_fee_pipeline.yml"
        normalized = " ".join(
            workflow_path.read_text(encoding="utf-8").lower().split()
        )

        self.assertIn("linkaja_database_result.json", normalized)
        self.assertIn("persist_linkaja_normalized_csv", normalized)
        self.assertIn("include_detail_rows=false", normalized)
        self.assertIn("write_linkaja_daily_sheets", normalized)
        self.assertIn("process_linkaja_fee_sheet_upload", normalized)
        self.assertNotIn("process_linkaja_detail_sheet_upload", normalized)
        self.assertNotIn("detail_worksheet", normalized)
        self.assertIn("target_spreadsheet", normalized)
        self.assertIn("source_filename", normalized)
        self.assertIn("write_gsheet", normalized)

    def test_linkaja_public_database_api_and_sheet_dependencies(self):
        self.assertFalse(hasattr(linkaja_fee_pipeline, "make_gspread_client"))
        self.assertFalse(
            hasattr(linkaja_fee_pipeline, "process_linkaja_fee_sheet_upload")
        )
        self.assertFalse(
            hasattr(linkaja_fee_pipeline, "process_linkaja_detail_sheet_upload")
        )

        requirements_path = (
            Path(__file__).parents[2] / "linkaja_fee_pipeline" / "requirements.txt"
        )
        normalized = requirements_path.read_text(encoding="utf-8").lower()
        self.assertIn("gspread", normalized)
        self.assertIn("google-auth", normalized)

    def test_manual_monthly_query_uses_summary_view_and_published_cutoff(self):
        query_path = (
            Path(__file__).parents[2]
            / "linkaja_fee_pipeline"
            / "queries"
            / "linkaja_monthly_fee_summary.sql"
        )
        normalized = " ".join(query_path.read_text(encoding="utf-8").lower().split())

        self.assertIn("from linkaja_monthly_fee_summary_v as summary", normalized)
        self.assertIn("from linkaja_monthly_refreshes as refresh", normalized)
        self.assertIn("join linkaja_transaction_base_v as reversal", normalized)
        self.assertIn("publication.calculation_cutoff", normalized)
        self.assertIn("and not exists", normalized)

    def test_operational_linkaja_queries_are_available_in_domain_directory(self):
        sql_directory = (
            Path(__file__).parents[2]
            / "linkaja_fee_pipeline"
            / "queries"
        )
        expected_files = {
            "linkaja_daily_detail_measures.sql",
            "linkaja_daily_fee_report.sql",
            "linkaja_live_transactions.sql",
            "linkaja_monthly_fee_summary.sql",
            "linkaja_monthly_refresh_candidates.sql",
            "linkaja_monthly_snapshot_audit.sql",
            "linkaja_relation_counts.sql",
            "linkaja_unresolved_reversals.sql",
        }

        self.assertTrue(all((sql_directory / name).is_file() for name in expected_files))

if __name__ == "__main__":
    unittest.main()
