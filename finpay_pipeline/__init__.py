"""Public FinPay pipeline API used by Kestra tasks.

The Kestra workflow imports these names via ``from finpay_pipeline import ...``.
This package keeps the implementation split by workflow concern while exposing
the same public function names.
"""
from importlib import import_module

_EXPORT_GROUPS = {
    ".legacy.loading": ("load_file", "load_and_validate_schema"),
    ".legacy.integrity": ("validate_debit_credit_integrity",),
    ".legacy.database": (
        "ensure_finpay_daily_source_evidence", "ensure_finpay_monthly_model",
        "ensure_finpay_transaction_model", "finpay_db_schema_definition",
        "finpay_source_sha256", "postgres_dsn_from_env", "write_finpay_dataframe_to_postgres",
    ),
    ".legacy.classification": (
        "flag_unusual_transactions", "prepare_reversal_summary_transactions",
        "preprocess_transaction_labels", "relabel_out_cluster_transactions",
        "relabel_pembelian_recharge_out_cluster_transactions", "relabel_reversal_transactions",
    ),
    ".legacy.dedup": ("deduplicate_rows_by_minute_with_report", "drop_duplicate_rows_by_minute"),
    ".legacy.summary": ("summarize_by_transaction",),
    ".legacy.monthly": (
        "build_finpay_monthly_preview", "build_finpay_monthly_preview_from_dataframe",
        "mark_finpay_google_publication_status", "publish_finpay_monthly_snapshot",
        "record_finpay_monthly_preview", "write_finpay_monthly_to_gsheet",
    ),
    ".legacy.sheets_common": ("make_gspread_client",),
    ".legacy.summary_sheets": (
        "append_daily_to_gsheet", "process_daily_upload", "setup_initial_headers_and_saldo",
    ),
    ".legacy.unusual_sheets": ("append_unusual_to_gsheet", "process_unusual_upload"),
    ".legacy.detail_exports": (
        "append_transaction_detail_to_gsheet", "extract_disbursement_date_from_remarks",
        "prepare_reversal_detail_export", "prepare_transaction_detail_export",
        "process_transaction_detail_upload",
    ),
    ".cell_format.cell_workflow": (
        "acquire_cell_bundle", "acquire_cell_bundle_v3", "decode_cell_google_credentials",
        "prepare_cell_bundle", "prepare_cell_bundle_v2", "read_cell_configuration",
        "read_cell_configuration_v2", "run_cell_reporting", "run_cell_reporting_v2",
    ),
    ".cell_format.cell_design": ("generate_dummy_cell_design",),
}
_EXPORT_MODULES = {name: module for module, names in _EXPORT_GROUPS.items() for name in names}


def __getattr__(name):
    module = _EXPORT_MODULES.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module, __name__), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))

__all__ = [
    "acquire_cell_bundle",
    "acquire_cell_bundle_v3",
    "decode_cell_google_credentials",
    "generate_dummy_cell_design",
    "prepare_cell_bundle",
    "prepare_cell_bundle_v2",
    "read_cell_configuration",
    "read_cell_configuration_v2",
    "run_cell_reporting",
    "run_cell_reporting_v2",
    "append_daily_to_gsheet",
    "append_transaction_detail_to_gsheet",
    "append_unusual_to_gsheet",
    "build_finpay_monthly_preview",
    "build_finpay_monthly_preview_from_dataframe",
    "mark_finpay_google_publication_status",
    "deduplicate_rows_by_minute_with_report",
    "drop_duplicate_rows_by_minute",
    "ensure_finpay_transaction_model",
    "ensure_finpay_daily_source_evidence",
    "ensure_finpay_monthly_model",
    "extract_disbursement_date_from_remarks",
    "finpay_db_schema_definition",
    "finpay_source_sha256",
    "flag_unusual_transactions",
    "load_and_validate_schema",
    "load_file",
    "make_gspread_client",
    "postgres_dsn_from_env",
    "prepare_reversal_detail_export",
    "prepare_reversal_summary_transactions",
    "prepare_transaction_detail_export",
    "preprocess_transaction_labels",
    "publish_finpay_monthly_snapshot",
    "record_finpay_monthly_preview",
    "write_finpay_monthly_to_gsheet",
    "process_daily_upload",
    "process_transaction_detail_upload",
    "process_unusual_upload",
    "relabel_out_cluster_transactions",
    "relabel_pembelian_recharge_out_cluster_transactions",
    "relabel_reversal_transactions",
    "setup_initial_headers_and_saldo",
    "summarize_by_transaction",
    "validate_debit_credit_integrity",
    "write_finpay_dataframe_to_postgres",
]
