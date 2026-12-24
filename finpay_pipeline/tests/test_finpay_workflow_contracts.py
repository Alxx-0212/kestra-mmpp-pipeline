import json
import os
import re
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from finpay_pipeline.finpay_cluster import database, monthly, sheets_common
from finpay_pipeline.finpay_cluster.database import postgres_dsn_from_env
from finpay_pipeline.finpay_cluster_cell.settings import database_target


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
FINPAY_ROOT = REPOSITORY_ROOT / "finpay_pipeline"
CELL_WORKFLOW_DIR = FINPAY_ROOT / "finpay_cluster_cell" / "workflows"
LEGACY_WORKFLOW_DIR = FINPAY_ROOT / "finpay_cluster" / "workflows"
WORKFLOW_PATH = LEGACY_WORKFLOW_DIR / "finpay_pipeline.yml"
MONTHLY_WORKFLOW_PATH = LEGACY_WORKFLOW_DIR / "finpay_monthly_materialization.yml"
LEGACY_OPERATING_GUIDE_PATH = FINPAY_ROOT / "finpay_cluster" / "docs" / "operating-guide.md"
CELL_OPERATING_GUIDE_PATH = FINPAY_ROOT / "finpay_cluster_cell" / "docs" / "operating-guide.md"
CELL_PRODUCTION_REPLICATION_PATH = FINPAY_ROOT / "finpay_cluster_cell" / "docs" / "production-replication.md"


EXPECTED_TASK_IDS = {
    "branch_after_unusual_flag",
    "deduplicate_transactions",
    "determine_current_date",
    "downstream_processing_branch",
    "filter_qrisduwit_rows",
    "filter_reversal_rows",
    "flag_unusual_transactions",
    "load_and_validate",
    "notify_on_failure",
    "notify_unusual_telegram",
    "parse_and_resolve",
    "pause_after_summary_sheet_write",
    "persist_qrisduwit_to_db",
    "persist_raw_transactions_to_db",
    "persist_reversal_to_db",
    "persist_transactions_to_db",
    "persist_unusual_to_db",
    "post_dedup_branches",
    "prepare_summary_transactions",
    "preprocess_transaction_labels",
    "qrisduwit_upload_branch",
    "reversal_upload_branch",
    "summarize",
    "summary_upload_branch",
    "upload_qrisduwit_to_sheets",
    "upload_reversal_to_sheets",
    "upload_to_sheets",
    "upload_unusual_to_sheets",
    "validate_integrity",
}

EXPECTED_ARTIFACTS = {
    "deduplicated.parquet",
    "integrity_checked.parquet",
    "preprocessed.parquet",
    "qrisduwit.parquet",
    "reversal.parquet",
    "summary.parquet",
    "summary_ready.parquet",
    "unusual.parquet",
    "validated.parquet",
}

EXPECTED_SECRETS = {
    "FINPAY_TXN_DB_HOST",
    "FINPAY_TXN_DB_NAME",
    "FINPAY_TXN_DB_PASSWORD",
    "FINPAY_TXN_DB_PORT",
    "FINPAY_TXN_DB_USER",
    "FINPAY_MANDIRI_EDITOR_EMAILS",
    "FINPAY_PROTECTION_EDITOR_EMAILS",
    "FINPAY_SPREADSHEET_LOCALE",
    "FINPAY_SPREADSHEET_TIMEZONE",
    "FINPAY_SPREADSHEET_WRITER_EMAILS",
    "GCP_SA_KEY",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
}

EXPECTED_CLUSTER_WORKSHEETS = {
    "411311": "PKY",
    "421306": "MRT",
    "421307": "TDR",
    "421315": "BGI",
    "421318": "MRW",
    "421320": "TNT",
}
EXPECTED_SPREADSHEET_NAME = "Salinan dari Monitoring Finpay & LinkAja"


def _workflow_text():
    return WORKFLOW_PATH.read_text(encoding="utf-8")


def _monthly_workflow_text():
    return MONTHLY_WORKFLOW_PATH.read_text(encoding="utf-8")


def _workflow_import_modules(text):
    return re.findall(
        r"(?m)^\s*from\s+(finpay_pipeline(?:\.[A-Za-z_]\w*)*)\s+import\b",
        text,
    )


def _task_block(text, task_id):
    match = re.search(
        rf"(?m)^(?P<indent>[ \t]*)- id: {re.escape(task_id)}[ \t]*$",
        text,
    )
    if match is None:
        raise AssertionError(f"task not found: {task_id}")
    indent_width = len(match.group("indent"))
    following_lines = text[match.start():].splitlines()
    block = [following_lines[0]]
    for line in following_lines[1:]:
        next_task = re.match(r"^(\s*)- id: ", line)
        if next_task and len(next_task.group(1)) <= indent_width:
            break
        if line and not line[0].isspace() and line.endswith(":"):
            break
        block.append(line)
    return "\n".join(block)


class FinPayWorkflowContractTest(unittest.TestCase):
    def test_workflows_are_partitioned_into_cell_and_legacy_directories(self):
        expected = {
            CELL_WORKFLOW_DIR: {
                "finpay_cell_bulk_v1.yml",
                "finpay_cell_daily_trigger_v1.yml",
                "finpay_cell_day_v1.yml",
                "finpay_cell_monthly_fee_summary_v1.yml",
                "finpay_cell_range_v1.yml",
                "finpay_cell_reporting_v1.yml",
                "finpay_cell_reporting_v2.yml",
                "finpay_digipos_cell_acquisition_v2.yml",
                "finpay_digipos_cell_acquisition_v3.yml",
            },
            LEGACY_WORKFLOW_DIR: {
                "finpay_digipos_acquisition.yml",
                "finpay_legacy_day_v1.yml",
                "finpay_legacy_range_v1.yml",
                "finpay_monthly_materialization.yml",
                "finpay_pipeline.yml",
            },
        }
        for directory, filenames in expected.items():
            with self.subTest(directory=directory.name):
                self.assertEqual(
                    {path.name for path in directory.glob("*.yml")}, filenames,
                )
        self.assertEqual(list((FINPAY_ROOT / "workflows").glob("*.yml")), [])

    def test_monthly_fee_summary_is_disabled_and_targets_only_sheet13(self):
        workflow_path = CELL_WORKFLOW_DIR / "finpay_cell_monthly_fee_summary_v1.yml"
        text = workflow_path.read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^id: finpay_cell_monthly_fee_summary_v1$")
        self.assertRegex(text, r"(?m)^namespace: finance\.finpay$")
        self.assertIn('worksheet_title: "Sheet13"', text)
        self.assertIn('reporting_start_date: "2026-10-01"', text)
        self.assertIn("- id: report_month\n    type: STRING\n    defaults: \"\"", text)
        self.assertIn('dry_run\n    type: BOOLEAN\n    defaults: true', text)
        self.assertIn('write_gsheet\n    type: BOOLEAN\n    defaults: false', text)
        self.assertIn('cron: "0 7 2 * *"', text)
        self.assertIn("timezone: Asia/Makassar", text)
        self.assertIn("disabled: true", text)
        self.assertIn("containerImage: finpay-pipeline:3.11", text)
        self.assertIn("GCP_SA_KEY", text)
        self.assertIn("FINPAY_CELL_WRITER_EMAIL", text)
        self.assertIn("FINPAY_CELL_FINANCE_EMAILS", text)
        self.assertIn("FINPAY_PROTECTION_EDITOR_EMAILS", text)
        self.assertIn("drive.metadata.readonly", text)
        self.assertIn("_spreadsheet_implicit_owner_emails", text)
        self.assertIn("MONTH_INDEX:", text)
        self.assertIn("MAX_MONTH_INDEX:", text)

        copy_task = _task_block(text, "export_monthly_fee_data")
        self.assertIn("public.finpay_cell_current_results_v1", copy_task)
        self.assertIn('runIf: "{{ not inputs.dry_run and inputs.write_gsheet }}"', copy_task)
        sql = copy_task.split("    sql: |-\n", 1)[1]
        sql = "\n".join(line[6:] for line in sql.splitlines() if line.startswith("      "))
        self.assertIn("RECHARGEFEE", sql)
        self.assertIn("PEMBELIAN RECHARGE OUT CLUSTER", sql)
        self.assertIn("SELLTHRUFEE", sql)
        self.assertIn("SELLTHRUSALESFEE", sql)
        self.assertIn("DISBURSEMENT", sql)
        self.assertIn("Sum_of_Kredit", sql)
        self.assertIn("* 200", sql)
        for cell_code in (
            "412111", "412112", "422091", "422092", "422011", "422012", "422013",
            "422221", "422222", "422101", "422102", "422181", "422182",
            "422041", "422042", "422043", "422141", "422142",
        ):
            self.assertIn(f"'{cell_code}'", sql)
        self.assertNotRegex(sql, r"(?i)\b(?:insert|update|delete|truncate|create|alter)\b")

        publish_task = _task_block(text, "publish_monthly_fee_summary_sheet9")
        self.assertIn('runIf: "{{ not inputs.dry_run and inputs.write_gsheet }}"', publish_task)
        self.assertIn("FEE NGRS - RECHARGEFEE", publish_task)
        self.assertIn("HOLD ST - BAR A SLSFEE (ST TRANSACTION)", publish_task)
        self.assertIn("BAR B - DISBURSEMENT SUMMARY", publish_task)
        self.assertIn("FEE TELKOMSEL (Rp)", publish_task)
        self.assertIn("KETERANGAN", publish_task)
        self.assertIn("editable_templates.append((DATA_START_ROW, detail_end, panel_start + 2))", publish_task)
        self.assertNotIn("editable_templates.append((DATA_START_ROW, detail_end, panel_start + 4))", publish_task)
        self.assertIn('IF({gap_cell}=0,"SESUAI"', publish_task)
        self.assertIn("BELUM SESUAI, FEE FINPAY < TOTAL FEE YANG TERCATAT", publish_task)
        self.assertIn("BELUM SESUAI, FEE FINPAY > TOTAL FEE YANG TERCATAT", publish_task)
        self.assertIn('"type": "TEXT_CONTAINS"', publish_task)
        self.assertIn('"userEnteredValue": "BELUM SESUAI"', publish_task)
        self.assertIn('"wrapStrategy": "WRAP"', publish_task)
        self.assertIn('"status_text": "#d93025"', publish_task)
        self.assertIn("COUNT x RP200", publish_task)
        self.assertIn("FEE SISTEM (Rp)", publish_task)
        self.assertIn("GMM", publish_task)
        self.assertIn("MMPP", publish_task)
        self.assertIn("FINPAY MONTHLY FEE SUMMARY", publish_task)
        self.assertIn("MONTH_BLOCK_ROWS = 10", publish_task)
        self.assertIn("MONTH_BLOCK_STRIDE = 12", publish_task)
        self.assertIn("PANEL_COUNT = 10", publish_task)
        self.assertIn('"frozenRowCount": 1', publish_task)
        self.assertIn("company_header_rows = []", publish_task)
        self.assertIn('"endColumnIndex": MAX_COLUMNS', publish_task)
        self.assertIn('value_render_option="FORMULA"', publish_task)
        self.assertIn('"addProtectedRange"', publish_task)
        self.assertIn('"updateProtectedRange"', publish_task)
        self.assertIn('"deleteProtectedRange"', publish_task)
        self.assertIn('"mergeCells"', publish_task)
        self.assertIn('"updateBorders"', publish_task)
        self.assertIn('"range": {"sheetId": worksheet.id}', publish_task)
        self.assertIn('"unprotectedRanges": unprotected_input_ranges', publish_task)
        self.assertIn("unmanaged protected range", publish_task)
        self.assertIn("system_column}{sheet_row}-{telco_column}{sheet_row}", publish_task)
        self.assertNotIn("ID Cluster", publish_task)
        self.assertNotIn("Jenis Baris", publish_task)
        self.assertNotIn('"Sumber"', publish_task)
        self.assertNotIn("add_worksheet", publish_task)
        self.assertNotIn("worksheet.clear", publish_task)
        self.assertNotIn("pip install", publish_task)
        self.assertNotIn("requirementsFile", publish_task)
        self.assertIn("max_refresh_attempts=0", publish_task)
        self.assertIn("spreadsheet.batch_update", publish_task)

        script_marker = "    script: |-\n"
        self.assertIn(script_marker, publish_task)
        script_lines = publish_task.split(script_marker, 1)[1].splitlines()
        script = []
        for line in script_lines:
            if line and not line.startswith("      "):
                break
            script.append(line[6:] if line.startswith("      ") else "")
        compile("\n".join(script), str(workflow_path), "exec")

    def test_flow_identity_and_manual_input_contract(self):
        text = _workflow_text()
        self.assertRegex(text, r"(?m)^id: finpay_daily_pipeline_v5$")
        self.assertRegex(text, r"(?m)^namespace: finance\.finpay$")
        self.assertRegex(text, r"(?ms)^concurrency:\s+limit: 1\s+behavior: QUEUE$")
        inputs = text.split("\ninputs:\n", 1)[1].split("\ntasks:\n", 1)[0]
        self.assertEqual(
            re.findall(r"(?m)^  - id: ([A-Za-z0-9_-]+)$", inputs),
            ["csv_file", "dry_run", "source_filename", "write_gsheet", "send_telegram"],
        )
        self.assertNotRegex(text, r"(?m)^triggers:$")

        parser_pattern = re.search(
            r'PATTERN = re\.compile\(\s*r"([^"]+)"',
            text,
        )
        self.assertIsNotNone(parser_pattern)
        self.assertEqual(
            parser_pattern.group(1),
            r"finpay-(\d+)[(_](\d{2}-\d{2}-\d{4})to\d{2}-\d{2}-\d{4}[)_]?\.(csv|xlsx)$",
        )

    def test_task_ids_are_stable(self):
        task_and_error_sections = _workflow_text().split("\ntasks:\n", 1)[1]
        actual = set(
            re.findall(
                r"(?m)^\s+- id: ([A-Za-z0-9_-]+)$",
                task_and_error_sections,
            )
        )
        self.assertEqual(actual, EXPECTED_TASK_IDS)

    def test_cluster_spreadsheet_and_worksheet_mapping_is_stable(self):
        text = _workflow_text()
        pattern = re.compile(
            r'"(?P<cluster>\d+)":\s*\{\s*'
            r'"target_spreadsheet":\s*"(?P<spreadsheet>[^"]+)",\s*'
            r'"target_worksheet":\s*"(?P<worksheet>[^"]+)"',
            re.DOTALL,
        )
        matches = pattern.findall(text)
        actual_mapping = {
            cluster: worksheet for cluster, _, worksheet in matches
        }
        self.assertEqual(actual_mapping, EXPECTED_CLUSTER_WORKSHEETS)
        self.assertEqual(
            {spreadsheet for _, spreadsheet, _ in matches},
            {EXPECTED_SPREADSHEET_NAME},
        )

    def test_runtime_image_artifacts_and_secrets_are_stable(self):
        text = _workflow_text()
        images = set(re.findall(r"(?m)^\s*containerImage: (\S+)$", text))
        artifacts = set(
            re.findall(
                r"(?m)^\s*- ([A-Za-z0-9_.-]+\.(?:csv|json|parquet))$",
                text,
            )
        )
        secrets = set(re.findall(r"secret\('([^']+)'\)", text))
        self.assertEqual(images, {"finpay-pipeline:3.11"})
        self.assertEqual(artifacts, EXPECTED_ARTIFACTS)
        self.assertEqual(secrets, EXPECTED_SECRETS)

    def test_finpay_workflows_use_txn_secrets_and_topup_keeps_finpay(self):
        stale_refs = [
            path.name
            for workflow_dir in (CELL_WORKFLOW_DIR, LEGACY_WORKFLOW_DIR)
            for path in sorted(workflow_dir.glob("*.yml"))
            if "secret('FINPAY_DB_" in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(stale_refs, [])

        topup_workflows = sorted(
            (REPOSITORY_ROOT / "finpay_topup_pipeline" / "workflows").glob("*.yml")
        )
        topup_text = "\n".join(path.read_text(encoding="utf-8") for path in topup_workflows)
        self.assertIn("secret('FINPAY_DB_NAME')", topup_text)
        self.assertNotIn("secret('FINPAY_TXN_DB_NAME')", topup_text)

        compose_text = (REPOSITORY_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        env_text = (REPOSITORY_ROOT / ".env.example").read_text(encoding="utf-8")
        telegram = re.search(
            r"(?ms)^  telegram-bot:\n(.*?)(?=^  [A-Za-z0-9_-]+:\s*$|\Z)",
            compose_text,
        )
        self.assertIsNotNone(telegram)
        self.assertIn("FINPAY_DB_NAME: ${FINPAY_DB_NAME}", telegram.group(1))
        self.assertNotIn("FINPAY_TXN_DB_NAME", telegram.group(1))
        self.assertIn("FINPAY_DB_NAME: ${FINPAY_DB_NAME}", compose_text)
        self.assertIn("FINPAY_TXN_DB_NAME: ${FINPAY_TXN_DB_NAME}", compose_text)
        self.assertIn("FINPAY_DB_NAME=finpay", env_text)
        self.assertIn("FINPAY_TXN_DB_NAME=finpay_txn", env_text)
        self.assertIn("export SECRET_FINPAY_DB_HOST=cG9zdGdyZXM=", compose_text)
        self.assertIn("export SECRET_FINPAY_TXN_DB_HOST=cG9zdGdyZXM=", compose_text)

    def test_cell_reporting_compatibility_flows_receive_explicit_txn_target(self):
        for filename in ("finpay_cell_reporting_v1.yml", "finpay_cell_reporting_v2.yml"):
            with self.subTest(filename=filename):
                text = (CELL_WORKFLOW_DIR / filename).read_text(encoding="utf-8")
                for name in ("HOST", "PORT", "NAME", "USER"):
                    self.assertIn(
                        f"FINPAY_DB_{name}: \"{{{{ inputs.dry_run ? '' : secret('FINPAY_TXN_DB_{name}') }}}}\"",
                        text,
                    )
                self.assertIn(
                    "CELL_DB_PASSWORD: \"{{ inputs.dry_run ? '' : secret('FINPAY_TXN_DB_PASSWORD') }}\"",
                    text,
                )

    def test_legacy_dsn_default_targets_finpay_txn(self):
        with patch.dict(os.environ, {}, clear=True):
            dsn = postgres_dsn_from_env()
        self.assertIn("dbname=finpay_txn", dsn)
        self.assertIn("user=finpay_txn", dsn)

    def test_txn_cell_finalization_is_conditional_on_cell_schema(self):
        readme = CELL_OPERATING_GUIDE_PATH.read_text(encoding="utf-8")
        replication = CELL_PRODUCTION_REPLICATION_PATH.read_text(encoding="utf-8")
        normalized_readme = " ".join(readme.split()).lower()
        normalized_replication = " ".join(replication.split()).lower()
        self.assertIn("only when cell workflows are enabled", normalized_readme)
        self.assertIn("when cell workflows are enabled", normalized_replication)

    def test_monthly_workflow_identity_is_preserved_in_legacy_tree(self):
        self.assertIn(
            "id: finpay_monthly_materialization_v1",
            MONTHLY_WORKFLOW_PATH.read_text(encoding="utf-8"),
        )

    def test_legacy_workflows_import_their_project_modules_directly(self):
        workflow_modules = {}
        for path in sorted(LEGACY_WORKFLOW_DIR.glob("*.yml")):
            modules = _workflow_import_modules(path.read_text(encoding="utf-8"))
            workflow_modules[path.name] = modules
            with self.subTest(workflow=path.name):
                self.assertNotIn("finpay_pipeline", modules)
                for module in modules:
                    self.assertTrue(
                        module == "finpay_pipeline.finpay_cluster"
                        or module.startswith("finpay_pipeline.finpay_cluster."),
                        module,
                    )
                    if module == "finpay_pipeline.finpay_cluster":
                        source_path = FINPAY_ROOT / "finpay_cluster" / "__init__.py"
                    else:
                        source_path = REPOSITORY_ROOT.joinpath(*module.split("."))
                        source_path = source_path.with_suffix(".py")
                    self.assertTrue(source_path.is_file(), module)

        for name in (
            "finpay_pipeline.yml",
            "finpay_monthly_materialization.yml",
            "finpay_digipos_acquisition.yml",
        ):
            self.assertTrue(workflow_modules[name], name)

    def test_dry_run_guards_every_production_side_effect_task(self):
        text = _workflow_text()
        side_effect_tasks = {
            "notify_unusual_telegram",
            "pause_after_summary_sheet_write",
            "persist_qrisduwit_to_db",
            "persist_raw_transactions_to_db",
            "persist_reversal_to_db",
            "persist_transactions_to_db",
            "persist_unusual_to_db",
            "upload_qrisduwit_to_sheets",
            "upload_reversal_to_sheets",
            "upload_to_sheets",
            "upload_unusual_to_sheets",
        }
        for task_id in sorted(side_effect_tasks):
            with self.subTest(task_id=task_id):
                task_block = _task_block(text, task_id)
                self.assertIn("runIf:", task_block)
                self.assertIn("inputs.dry_run == false", task_block)

    def test_failure_notification_is_disabled_for_dry_run_or_opt_out(self):
        task_block = _task_block(_workflow_text(), "notify_on_failure")
        self.assertIn("runIf:", task_block)
        self.assertIn("inputs.dry_run == false", task_block)
        self.assertIn("inputs.send_telegram", task_block)

    def test_summary_upload_passes_explicit_report_date(self):
        task_block = _task_block(_workflow_text(), "upload_to_sheets")
        self.assertIn("REPORT_DATE:", task_block)
        self.assertIn('report_date=os.environ["REPORT_DATE"]', task_block)

    def test_canonical_readme_documents_current_workflow_contracts(self):
        legacy_guide = LEGACY_OPERATING_GUIDE_PATH.read_text(encoding="utf-8")
        cell_guide = CELL_OPERATING_GUIDE_PATH.read_text(encoding="utf-8")
        readme = " ".join(f"{legacy_guide}\n{cell_guide}".split())
        normalized_readme = readme

        for required_contract in (
            "finpay_daily_pipeline_v5",
            "finance.finpay",
            "finpay-pipeline:3.11",
            "no Kestra trigger or schedule",
            "csv_file",
            "dry_run",
            "source_filename",
            "write_gsheet",
            "send_telegram",
            "Asia/Makassar",
            "2026-09-01",
            "SELLTHRUSALESFEE",
            "replaces or appends only each requested date block",
            "spreadsheets.batchUpdate",
            EXPECTED_SPREADSHEET_NAME,
        ):
            with self.subTest(contract=required_contract):
                self.assertIn(required_contract, normalized_readme)

        for stale_contract in (
            "finpay_cell_day_v1` in full-history scope",
            "full-history scope to each sequential day child",
            "The separate range flow retains its full-report behavior",
        ):
            with self.subTest(stale_contract=stale_contract):
                self.assertNotIn(stale_contract, normalized_readme)

        for cluster_id, worksheet in EXPECTED_CLUSTER_WORKSHEETS.items():
            with self.subTest(cluster_id=cluster_id):
                self.assertIn(f"`{cluster_id}`", readme)
                self.assertIn(f"`{worksheet}`", readme)

        for artifact in EXPECTED_ARTIFACTS:
            with self.subTest(artifact=artifact):
                self.assertIn(f"`{artifact}`", readme)

        for table_name in (
            "finpay_qrisduwit_transactions",
            "finpay_raw_transactions",
            "finpay_reversal_transactions",
            "finpay_transactions",
            "finpay_unusual_transactions",
        ):
            with self.subTest(table=table_name):
                self.assertIn(f"`{table_name}`", readme)

        self.assertIn("Legacy `.xls` is explicitly rejected", normalized_readme)

    def test_bulk_cell_flow_exposes_existing_destination_and_cluster_group(self):
        flow = (CELL_WORKFLOW_DIR / "finpay_cell_bulk_v1.yml").read_text()
        for setting in (
            "cell_cluster_group", "cell_spreadsheet_id", "cell_spreadsheet_name",
            "cell_worksheet_ids_json",
        ):
            self.assertIn(f"{setting}:", flow)
        self.assertIn("cell_spreadsheet_name: \"{{ secret('FINPAY_CELL_SPREADSHEET_NAME') }}\"", flow)
        self.assertNotIn("FINPAY_LEGACY_SPREADSHEET_ID", flow)
        self.assertNotIn("create_spreadsheet_if_missing", flow)
        self.assertNotIn("create_worksheets_if_missing", flow)
        self.assertNotIn("restore_missing_published_worksheets", flow)
        self.assertNotIn("cell_bulk_handoffs_v1.zip", flow)
        self.assertIn('defaults: "{{ vars.cell_cluster_group }}"', flow)
        self.assertIn("comma-separated cluster group", flow)
        self.assertIn("CELL_FORMAT_SPREADSHEET_NAME: \"{{ vars.cell_spreadsheet_name }}\"", flow)
        for task_id in ("preflight_cell_bulk_targets", "publish_cell_bulk"):
            task = flow.split(f"  - id: {task_id}\n", 1)[1].split("\n  - id:", 1)[0]
            for env_name in (
                "CELL_FORMAT_SPREADSHEET_ID", "CELL_FORMAT_SPREADSHEET_NAME",
                "CELL_FORMAT_WRITER_EMAIL",
                "CELL_FORMAT_FINANCE_EMAILS", "CELL_FORMAT_WORKSHEET_IDS",
            ):
                with self.subTest(task=task_id, env=env_name):
                    self.assertIn(env_name + ":", task)

    def test_range_manual_contract_and_daily_scheduler_resolve_previous_day_in_task_context(self):
        range_path = CELL_WORKFLOW_DIR / "finpay_cell_range_v1.yml"
        daily_path = CELL_WORKFLOW_DIR / "finpay_cell_daily_trigger_v1.yml"
        self.assertTrue(daily_path.exists(), "daily trigger wrapper flow is missing")
        range_flow = range_path.read_text()
        daily_flow = daily_path.read_text()

        self.assertNotRegex(range_flow, r"(?m)^triggers:$")
        range_inputs = range_flow.split("\ninputs:\n", 1)[1].split("\ntasks:\n", 1)[0]
        self.assertIn("- id: start_date\n    type: STRING\n    required: true", range_inputs)
        self.assertIn("- id: end_date\n    type: STRING\n    required: true", range_inputs)

        self.assertRegex(daily_flow, r"(?m)^id: finpay_cell_daily_trigger_v1$")
        self.assertRegex(daily_flow, r"(?m)^namespace: finance\.finpay$")
        trigger = daily_flow.split("\ntriggers:\n", 1)[1].split("\ntasks:\n", 1)[0]
        self.assertIn("id: daily_cell_range_0500_wita", trigger)
        self.assertIn("type: io.kestra.plugin.core.trigger.Schedule", trigger)
        self.assertIn('cron: "0 5 * * *"', trigger)
        self.assertIn("timezone: Asia/Makassar", trigger)
        self.assertIn("disabled: false", trigger)
        self.assertNotIn("trigger.date", trigger)
        self.assertNotIn("start_date:", trigger)
        self.assertNotIn("end_date:", trigger)
        self.assertIn("cluster_id: ALL", trigger)
        self.assertIn("dry_run: false", trigger)
        self.assertIn("write_gsheet: true", trigger)
        self.assertIn("send_telegram: false", trigger)

        previous_day = "{{ trigger.date | dateAdd(-1, 'DAYS') | date('yyyy-MM-dd', timeZone='Asia/Makassar') }}"
        task = _task_block(daily_flow, "invoke_finpay_cell_range")
        self.assertIn("type: io.kestra.plugin.core.flow.Subflow", task)
        self.assertIn("namespace: finance.finpay", task)
        self.assertIn("flowId: finpay_cell_range_v1", task)
        self.assertIn(f'start_date: "{previous_day}"', task)
        self.assertIn(f'end_date: "{previous_day}"', task)
        self.assertIn('cluster_id: "{{ inputs.cluster_id }}"', task)
        self.assertIn('dry_run: "{{ inputs.dry_run }}"', task)
        self.assertIn('write_gsheet: "{{ inputs.write_gsheet }}"', task)
        self.assertIn('send_telegram: "{{ inputs.send_telegram }}"', task)

    def test_range_and_day_reporting_use_compose_network_and_range_expander_has_headroom(self):
        project_network = "mmpp-finpay-range-test-20261126_mmpp-finance-network"
        range_flow = (CELL_WORKFLOW_DIR / "finpay_cell_range_v1.yml").read_text()
        day_flow = (CELL_WORKFLOW_DIR / "finpay_cell_day_v1.yml").read_text()

        self.assertIn(f'  cell_reporting_network: "{project_network}"', range_flow)
        self.assertIn(f'  cell_reporting_network: "{project_network}"', day_flow)
        self.assertIn(
            '      networkMode: "{{ vars.cell_reporting_network }}"',
            _task_block(range_flow, "expand_cell_range"),
        )
        self.assertIn("timeout: PT3M", _task_block(range_flow, "expand_cell_range"))
        for task_id in (
            "validate_cell_sheet_targets", "preflight_cell_database",
            "preprocess_cell_cluster_day", "persist_cell_sources_and_calculations",
            "publish_cell_four_tabs", "verify_cell_publication_outcome",
        ):
            with self.subTest(task=task_id):
                self.assertIn(
                    '      networkMode: "{{ inputs.cell_reporting_network }}"',
                    _task_block(day_flow, task_id),
                )
        self.assertIn(
            'cell_reporting_network: "{{ vars.cell_reporting_network }}"',
            range_flow.split("flowId: finpay_cell_day_v1", 1)[1],
        )
        self.assertIn("networkMode: host", _task_block(day_flow, "acquire_cell_cluster_day"))

    def test_cell_day_processing_tasks_use_six_attempt_exponential_retries(self):
        flow = (CELL_WORKFLOW_DIR / "finpay_cell_day_v1.yml").read_text()
        retry_block = (
            "retry:\n"
            "      type: exponential\n"
            "      interval: PT30S\n"
            "      maxInterval: PT120S\n"
            "      maxAttempts: 6"
        )

        for task_id in (
            "validate_cell_sheet_targets", "preflight_cell_database", "acquire_cell_cluster_day",
            "preprocess_cell_cluster_day", "persist_cell_sources_and_calculations", "publish_cell_four_tabs",
        ):
            with self.subTest(task=task_id):
                self.assertIn(retry_block, _task_block(flow, task_id))
        verifier = _task_block(flow, "verify_cell_publication_outcome")
        self.assertNotIn("retry:", verifier)

    def test_cell_range_retries_its_tasks_and_pauses_between_live_cohorts(self):
        flow = (CELL_WORKFLOW_DIR / "finpay_cell_range_v1.yml").read_text()
        retry_policy = r"retry:\s+type: exponential\s+interval: PT30S\s+maxInterval: PT120S\s+maxAttempts: 6"
        for task_id in (
            "expand_cell_range", "log_cell_cohort_started", "log_cell_cohort_completed", "pause_after_cell_cohort",
        ):
            with self.subTest(task=task_id):
                self.assertRegex(_task_block(flow, task_id), retry_policy)
        self.assertNotIn("retry:", _task_block(flow, "process_cell_day"))
        pause = _task_block(flow, "pause_after_cell_cohort")
        self.assertIn("type: io.kestra.plugin.core.flow.Sleep", pause)
        self.assertIn(
            'runIf: "{{ inputs.dry_run == false and inputs.write_gsheet }}"',
            _task_block(flow, "publish_cell_range_sequentially"),
        )
        self.assertIn("duration: PT30S", pause)
        self.assertNotIn("retry:", flow.split("\nafterExecution:\n", 1)[1])

    def test_cell_sheet_writers_publish_without_epochs_or_snapshot_artifacts(self):
        for workflow, task_id in (
            ("finpay_cell_day_v1.yml", "publish_cell_four_tabs"),
            ("finpay_cell_bulk_v1.yml", "publish_cell_bulk"),
        ):
            with self.subTest(workflow=workflow):
                flow = (CELL_WORKFLOW_DIR / workflow).read_text()
                task = _task_block(flow, task_id)
                self.assertNotIn("REFRESH_REQUEST_ID", task)
                self.assertNotIn("refresh_request_id=", task)
                self.assertNotIn("HANDOFF", task)

    def test_cell_day_bind_mounts_and_copies_validated_source_exports(self):
        flow = (CELL_WORKFLOW_DIR / "finpay_cell_day_v1.yml").read_text()
        task = _task_block(flow, "acquire_cell_cluster_day")

        self.assertIn("containerImage: finpay-digipos-cell-scraper:dev-linkaja-cell-20261126", task)
        self.assertIn('"/tmp/finpay inbox:/tmp/finpay inbox"', task)
        self.assertIn('CELL_INBOX_DIR: "/tmp/finpay inbox"', task)
        self.assertIn("copy_cell_sources_to_inbox(", task)
        self.assertIn('outputs["inbox_files"]', task)
        self.assertIn('outputs["inbox_generation_sha256"]', task)

    def test_cell_notifications_are_terminal_opt_in_and_never_retried(self):
        for filename, preprocess in (
            ("finpay_cell_day_v1.yml", "preprocess_cell_cluster_day"),
            ("finpay_cell_bulk_v1.yml", "preprocess_cell_bulk"),
        ):
            flow = (CELL_WORKFLOW_DIR / filename).read_text()
            with self.subTest(flow=filename):
                self.assertIn("- id: send_telegram\n    type: BOOLEAN\n    defaults: false", flow)
                terminal = flow.split("\nafterExecution:\n", 1)[1]
                self.assertIn('runIf: "{{ inputs.dry_run == false and inputs.send_telegram }}"', terminal)
                self.assertIn('EXECUTION_STATE: "{{ execution.state }}"', terminal)
                self.assertIn(f"outputs.{preprocess}.vars.notification_summary ?? '{{}}'", terminal)
                self.assertIn("notify_from_environment", terminal)
                self.assertNotIn("retry:", terminal)
                self.assertNotIn("FINPAY_DB_PASSWORD", terminal)
                self.assertNotIn("GCP_SA_KEY", terminal)

    def test_cell_range_logs_cohort_boundaries_and_forwards_notification_choice(self):
        flow = (CELL_WORKFLOW_DIR / "finpay_cell_range_v1.yml").read_text()
        self.assertIn("id: log_cell_cohort_started", flow)
        self.assertIn("id: log_cell_cohort_completed", flow)
        self.assertIn('send_telegram: "{{ inputs.send_telegram }}"', flow)
        terminal = flow.split("\nafterExecution:\n", 1)[1]
        self.assertIn("execution.state != 'SUCCESS'", terminal)
        self.assertNotIn("outputs.expand_cell_range", terminal)
        self.assertIn("inputs.dry_run == false and inputs.send_telegram", terminal)
        self.assertNotIn("retry:", terminal)

    def test_current_cell_python_tasks_keep_info_logs_visible(self):
        for filename in ("finpay_cell_day_v1.yml", "finpay_cell_bulk_v1.yml", "finpay_cell_range_v1.yml"):
            flow = (CELL_WORKFLOW_DIR / filename).read_text()
            for block in flow.split("type: io.kestra.plugin.scripts.python.Script")[1:]:
                self.assertTrue(block.startswith("\n    logLevel: INFO\n"), filename)

    def test_cell_range_forwards_destination_settings_to_date_block_subflows(self):
        range_flow = (CELL_WORKFLOW_DIR / "finpay_cell_range_v1.yml").read_text()
        day_flow = (CELL_WORKFLOW_DIR / "finpay_cell_day_v1.yml").read_text()
        subflow = range_flow.split("flowId: finpay_cell_day_v1", 1)[1]
        self.assertNotIn("legacy_spreadsheet_id", day_flow)
        self.assertNotIn("CELL_FORMAT_LEGACY_SPREADSHEET_ID", day_flow)
        self.assertNotIn("publication_scope", range_flow)
        self.assertNotIn("publication_scope", day_flow)
        settings = {
            "cell_spreadsheet_id": ("STRING", "CELL_FORMAT_SPREADSHEET_ID", "inputs"),
            "cell_spreadsheet_name": ("STRING", "CELL_FORMAT_SPREADSHEET_NAME", "vars"),
            "cell_worksheet_ids_json": ("STRING", "CELL_FORMAT_WORKSHEET_IDS", "vars"),
            "cell_finance_emails": ("STRING", "CELL_FORMAT_FINANCE_EMAILS", "inputs"),
        }
        for name, (input_type, environment_name, source) in settings.items():
            with self.subTest(setting=name):
                self.assertIn(f'{name}: "{{{{ {source}.{name} }}}}"', subflow)
                self.assertIn(
                    f'- id: {name}\n    type: {input_type}\n    defaults: "{{{{ vars.{name} }}}}"',
                    day_flow,
                )
                for task_id in ("validate_cell_sheet_targets", "publish_cell_four_tabs"):
                    task = _task_block(day_flow, task_id)
                    self.assertIn(f'{environment_name}: "{{{{ inputs.{name} }}}}"', task)

        self.assertIn('cell_reporting_network: "{{ vars.cell_reporting_network }}"', subflow)
        self.assertIn(
            '- id: cell_reporting_network\n    type: STRING\n'
            '    defaults: "{{ vars.cell_reporting_network }}"',
            day_flow,
        )

    def test_cell_range_day_reporting_tasks_use_configured_compose_network(self):
        range_flow = (CELL_WORKFLOW_DIR / "finpay_cell_range_v1.yml").read_text()
        day_flow = (CELL_WORKFLOW_DIR / "finpay_cell_day_v1.yml").read_text()

        self.assertIn(
            'cell_reporting_network: "mmpp-finpay-range-test-20261126_mmpp-finance-network"',
            range_flow,
        )
        self.assertIn(
            'networkMode: "{{ vars.cell_reporting_network }}"',
            _task_block(range_flow, "expand_cell_range"),
        )
        for task_id in (
            "validate_cell_sheet_targets",
            "preflight_cell_database",
            "preprocess_cell_cluster_day",
            "persist_cell_sources_and_calculations",
            "publish_cell_four_tabs",
            "verify_cell_publication_outcome",
        ):
            with self.subTest(task=task_id):
                self.assertIn(
                    'networkMode: "{{ inputs.cell_reporting_network }}"',
                    _task_block(day_flow, task_id),
                )
        self.assertIn(
            'networkMode: host',
            _task_block(day_flow, "acquire_cell_cluster_day"),
        )

    def test_range_destination_and_finance_editors_can_be_pinned_per_execution(self):
        flow = (CELL_WORKFLOW_DIR / "finpay_cell_range_v1.yml").read_text()
        self.assertIn(
            '  cell_spreadsheet_id: ""',
            flow,
        )
        self.assertIn(
            '- id: cell_spreadsheet_id\n    type: STRING\n    defaults: "{{ vars.cell_spreadsheet_id }}"',
            flow,
        )
        self.assertIn(
            '- id: cell_finance_emails\n    type: STRING\n'
            '    defaults: "{{ vars.cell_finance_emails }}"',
            flow,
        )
        self.assertNotIn("FINPAY_LEGACY_SPREADSHEET_ID", flow)
        self.assertIn(
            '  cell_finance_emails: "{{ secret(\'FINPAY_CELL_FINANCE_EMAILS\') }}"',
            flow,
        )
        self.assertIn(
            'CELL_FORMAT_SPREADSHEET_ID: "{{ inputs.cell_spreadsheet_id }}"',
            _task_block(flow, "expand_cell_range"),
        )
        self.assertIn(
            'CELL_FORMAT_FINANCE_EMAILS: "{{ inputs.cell_finance_emails }}"',
            _task_block(flow, "expand_cell_range"),
        )
        self.assertNotIn("CELL_FORMAT_LEGACY_SPREADSHEET_ID", flow)
        for task_id in ("process_cell_day", "publish_cell_day_block"):
            self.assertIn(
                'cell_spreadsheet_id: "{{ inputs.cell_spreadsheet_id }}"',
                _task_block(flow, task_id),
            )
            self.assertIn(
                'cell_finance_emails: "{{ inputs.cell_finance_emails }}"',
                _task_block(flow, task_id),
            )
            self.assertNotIn("legacy_spreadsheet_id", _task_block(flow, task_id))

    def test_current_cell_script_tasks_use_the_container_image_runner(self):
        workflow_tasks = {
            "finpay_cell_day_v1.yml": (
                "validate_cell_sheet_targets", "preflight_cell_database", "acquire_cell_cluster_day",
                "preprocess_cell_cluster_day", "persist_cell_sources_and_calculations",
                "publish_cell_four_tabs", "verify_cell_publication_outcome",
            ),
            "finpay_cell_range_v1.yml": ("expand_cell_range",),
            "finpay_cell_bulk_v1.yml": (
                "preflight_cell_bulk_targets", "acquire_cell_bulk", "preprocess_cell_bulk",
                "persist_cell_bulk", "publish_cell_bulk",
            ),
        }
        for workflow_name, task_ids in workflow_tasks.items():
            flow = (CELL_WORKFLOW_DIR / workflow_name).read_text()
            for task_id in task_ids:
                with self.subTest(workflow=workflow_name, task=task_id):
                    task = _task_block(flow, task_id)
                    self.assertIn(
                        "taskRunner:\n      type: io.kestra.plugin.scripts.runner.docker.Docker",
                        task,
                    )

    def test_day_and_bulk_database_preflight_precedes_acquisition(self):
        flows = (
            ("finpay_cell_day_v1.yml", "acquire_cell_cluster_day"),
            ("finpay_cell_bulk_v1.yml", "acquire_cell_bulk"),
        )
        for workflow_name, acquisition_task_id in flows:
            flow = (CELL_WORKFLOW_DIR / workflow_name).read_text()
            with self.subTest(workflow=workflow_name):
                task_ids = re.findall(r"(?m)^  - id: ([A-Za-z0-9_-]+)$", flow)
                self.assertLess(task_ids.index("preflight_cell_database"), task_ids.index(acquisition_task_id))

                task = _task_block(flow, "preflight_cell_database")
                expected_image = (
                    "finpay-cell-reporting:dev-mandiri-input-20261129-r9"
                    if workflow_name == "finpay_cell_day_v1.yml"
                    else "finpay-cell-reporting:2.0"
                )
                self.assertIn(f"containerImage: {expected_image}", task)
                self.assertIn('runIf: "{{ inputs.dry_run == false }}"', task)
                expected_network = (
                    'networkMode: "{{ inputs.cell_reporting_network }}"'
                    if workflow_name == "finpay_cell_day_v1.yml"
                    else 'networkMode: "{{ vars.cell_reporting_network }}"'
                )
                self.assertIn(expected_network, task)
                for name in ("HOST", "PORT", "NAME", "USER", "PASSWORD"):
                    self.assertIn(
                        f"FINPAY_DB_{name}: \"{{{{ secret('FINPAY_TXN_DB_{name}') }}}}\"",
                        task,
                    )
                self.assertIn(
                    "from finpay_pipeline.finpay_cluster_cell.settings import database_target",
                    task,
                )
                self.assertIn("from finpay_pipeline.finpay_cluster_cell.cell_database import preflight_cell_database", task)
                self.assertIn("target = database_target()", task)
                self.assertRegex(
                    task,
                    r'preflight_cell_database\(\s+target, \{target\},\s+'
                    r'password=os\.environ\["FINPAY_DB_PASSWORD"\],',
                )
                self.assertIn("Kestra.outputs(preflight_cell_database(", task)
                script = textwrap.dedent(task.split("    script: |\n", 1)[1])
                compile(script, f"{workflow_name}:preflight_cell_database", "exec")

    def test_cell_persistence_errors_use_sanitized_database_message(self):
        flows = (
            ("finpay_cell_day_v1.yml", "persist_cell_sources_and_calculations", "Cell database persistence failed:"),
            ("finpay_cell_bulk_v1.yml", "persist_cell_bulk", "Cell bulk database persistence failed:"),
        )
        for workflow_name, task_id, error_prefix in flows:
            flow = (CELL_WORKFLOW_DIR / workflow_name).read_text()
            with self.subTest(workflow=workflow_name):
                task = _task_block(flow, task_id)
                self.assertIn("from finpay_pipeline.finpay_cluster_cell.cell_database import safe_cell_database_error", task)
                self.assertIn(error_prefix, task)
                self.assertIn("safe_cell_database_error(exc)", task)
                self.assertIn(") from None", task)
                self.assertNotIn("type(exc).__name__", task)
                script = textwrap.dedent(task.split("    script: |\n", 1)[1])
                compile(script, f"{workflow_name}:{task_id}", "exec")

    def test_cell_publishers_retain_only_safe_api_failure_details(self):
        for workflow, task_id in (("finpay_cell_day_v1.yml", "publish_cell_four_tabs"),
                                  ("finpay_cell_bulk_v1.yml", "publish_cell_bulk")):
            with self.subTest(workflow=workflow):
                flow = (CELL_WORKFLOW_DIR / workflow).read_text()
                task = _task_block(flow, task_id)
                self.assertIn("import json", task)
                self.assertIn("from finpay_pipeline.finpay_cluster_cell.cell_publication import safe_cell_sheet_error", task)
                self.assertNotIn("str(exc)", task)
                if workflow == "finpay_cell_day_v1.yml":
                    self.assertIn("safe_cell_sheet_error(exc, publication=True)", task)
                    self.assertIn('"publication_status": "FAILED"', task)
                    self.assertIn('"publication_status"] = "SUCCESS"', task)
                else:
                    self.assertIn("json.dumps(safe_cell_sheet_error(exc), sort_keys=True)", task)

    def test_cell_publication_failure_gate_stops_without_replaying_the_writer(self):
        flow = (CELL_WORKFLOW_DIR / "finpay_cell_day_v1.yml").read_text()
        task_ids = re.findall(r"(?m)^  - id: ([A-Za-z0-9_-]+)$", flow)
        self.assertLess(task_ids.index("publish_cell_four_tabs"),
                        task_ids.index("verify_cell_publication_outcome"))
        task = _task_block(flow, "verify_cell_publication_outcome")
        self.assertNotIn("retry:", task)
        self.assertIn('runIf: "{{ inputs.dry_run == false and inputs.write_gsheet }}"', task)
        self.assertIn("Cell Sheet publication stopped; inspect safe failure fields", task)

    def test_cell_range_and_day_pin_new_reporter_scraper_and_test_network(self):
        day_flow = (CELL_WORKFLOW_DIR / "finpay_cell_day_v1.yml").read_text()
        range_flow = (CELL_WORKFLOW_DIR / "finpay_cell_range_v1.yml").read_text()
        reporter = "finpay-cell-reporting:dev-mandiri-input-20261129-r9"
        for task_id in (
            "validate_cell_sheet_targets", "preflight_cell_database", "preprocess_cell_cluster_day",
            "persist_cell_sources_and_calculations", "publish_cell_four_tabs",
            "verify_cell_publication_outcome", "notify_cell_result_telegram",
        ):
            self.assertIn(f"containerImage: {reporter}", _task_block(day_flow, task_id))
        self.assertIn("containerImage: finpay-digipos-cell-scraper:dev-linkaja-cell-20261126",
                      _task_block(day_flow, "acquire_cell_cluster_day"))
        self.assertIn(f"containerImage: {reporter}", _task_block(range_flow, "expand_cell_range"))
        self.assertIn(f"containerImage: {reporter}", _task_block(range_flow, "notify_cell_range_failure_telegram"))

    def test_cell_reporting_image_keeps_package_path_when_kestra_changes_workdir(self):
        dockerfile = (REPOSITORY_ROOT / "finpay_pipeline/Dockerfile.cell-reporting").read_text()
        self.assertRegex(dockerfile, r"(?m)^ENV PYTHONPATH=/app$")

    def test_cell_reporting_image_prunes_retired_paths_before_copy(self):
        dockerfile = (REPOSITORY_ROOT / "finpay_pipeline/Dockerfile.cell-reporting").read_text()
        self.assertIn(
            "from finpay_pipeline.finpay_cluster_cell.cell_workflow import run_cell_reporting_v2",
            dockerfile,
        )
        cleanup_start = dockerfile.index("RUN rm -rf ")
        first_copy = dockerfile.index("COPY ")
        self.assertLess(cleanup_start, first_copy)
        cleanup_end = dockerfile.index("\nCOPY ", cleanup_start)
        removed_paths = re.findall(
            r"/app/finpay_pipeline/[A-Za-z0-9_./-]+",
            dockerfile[cleanup_start:cleanup_end],
        )
        expected_paths = {
            "/app/finpay_pipeline/__init__.py",
            "/app/finpay_pipeline/cell_format",
            "/app/finpay_pipeline/legacy",
            "/app/finpay_pipeline/cell_calculation.py",
            "/app/finpay_pipeline/cell_contracts.py",
            "/app/finpay_pipeline/cell_database.py",
            "/app/finpay_pipeline/cell_design.py",
            "/app/finpay_pipeline/cell_detail_sheets.py",
            "/app/finpay_pipeline/cell_invoice_sheets.py",
            "/app/finpay_pipeline/cell_notifications.py",
            "/app/finpay_pipeline/cell_observability.py",
            "/app/finpay_pipeline/cell_progress.py",
            "/app/finpay_pipeline/cell_publication.py",
            "/app/finpay_pipeline/cell_publication_v2.py",
            "/app/finpay_pipeline/cell_sheets.py",
            "/app/finpay_pipeline/cell_workflow.py",
            "/app/finpay_pipeline/digipos_cells.py",
            "/app/finpay_pipeline/classification.py",
            "/app/finpay_pipeline/database.py",
            "/app/finpay_pipeline/dedup.py",
            "/app/finpay_pipeline/detail_exports.py",
            "/app/finpay_pipeline/digipos_scraper.py",
            "/app/finpay_pipeline/integrity.py",
            "/app/finpay_pipeline/loading.py",
            "/app/finpay_pipeline/monthly.py",
            "/app/finpay_pipeline/sheets_common.py",
            "/app/finpay_pipeline/summary.py",
            "/app/finpay_pipeline/summary_sheets.py",
            "/app/finpay_pipeline/unusual_sheets.py",
            "/app/finpay_pipeline/pipeline.py",
            "/app/finpay_pipeline/pipeline_refactored.py",
        }
        self.assertEqual(set(removed_paths), expected_paths)
        self.assertEqual(len(removed_paths), len(expected_paths))

    def test_legacy_scraper_image_uses_only_the_project_package(self):
        dockerfile = (REPOSITORY_ROOT / "finpay_pipeline/Dockerfile.digipos-scraper").read_text()
        self.assertIn(
            "COPY finpay_pipeline/finpay_cluster ./finpay_pipeline/finpay_cluster",
            dockerfile,
        )
        self.assertNotIn("finpay_pipeline/digipos_scraper.py", dockerfile)
        self.assertNotIn("finpay_pipeline/__init__.py", dockerfile)
        self.assertNotIn("./digipos_scraper.py", dockerfile)
        workflow = (LEGACY_WORKFLOW_DIR / "finpay_digipos_acquisition.yml").read_text()
        self.assertIn(
            "from finpay_pipeline.finpay_cluster.digipos_scraper import scrape_all_clusters",
            workflow,
        )

    def test_single_day_e2e_runner_rewrites_canonical_cell_imports(self):
        from finpay_pipeline.tests import run_cell_single_day_e2e

        profile = {
            "writer_email": "writer@example.test",
            "finance_emails": ["finance@example.test"],
            "target_worksheet_ids": {
                run_cell_single_day_e2e.ACCOUNT: {
                    "summary": 1001,
                    "invoice": 1002,
                    "unusual": 1003,
                    "reversal": 1004,
                },
            },
        }
        source = (CELL_WORKFLOW_DIR / "finpay_cell_day_v1.yml").read_text()
        rendered = run_cell_single_day_e2e.add_profile_prefix(source, profile)
        self.assertEqual(
            rendered.count(
                "from finpay_pipeline.finpay_cluster_cell.cell_workflow import decode_cell_google_credentials",
            ),
            2,
        )
        self.assertEqual(
            rendered.count("from finpay_pipeline.finpay_cluster_cell import settings as _e2e_settings"),
            2,
        )
        self.assertIn(
            "from finpay_pipeline.finpay_cluster_cell import validate_sheet_range",
            rendered,
        )
        self.assertNotIn("from finpay_pipeline import", rendered)


class FinPayMonthlyWorkflowContractTest(unittest.TestCase):
    def test_monthly_flow_identity_and_inputs(self):
        text = _monthly_workflow_text()
        self.assertRegex(text, r"(?m)^id: finpay_monthly_materialization_v1$")
        self.assertRegex(text, r"(?m)^namespace: finance\.finpay$")
        for input_id in (
            "cluster_id",
            "report_month",
            "calculation_cutoff",
            "expected_source_dates",
            "expected_source_fingerprint",
            "publish",
            "write_gsheet",
        ):
            self.assertIn(f"- id: {input_id}", text)

    def test_monthly_publication_requires_readiness_and_fingerprint(self):
        text = _monthly_workflow_text()
        self.assertIn("expected_source_fingerprint is required", text)
        self.assertIn("publish_finpay_monthly_snapshot", text)
        self.assertIn("source_fingerprint", text)

    def test_daily_upload_uses_database_module_contract(self):
        text = _workflow_text()
        task = _task_block(text, "persist_raw_transactions_to_db")
        self.assertIn("write_finpay_dataframe_to_postgres", task)
        self.assertIn("finpay_source_sha256", task)
        self.assertNotIn("ensure_finpay_monthly_model", task)

    def test_monthly_workflow_uses_owned_modules(self):
        modules = _workflow_import_modules(_monthly_workflow_text())
        self.assertIn("finpay_pipeline.finpay_cluster.monthly", modules)
        self.assertIn("finpay_pipeline.finpay_cluster.database", modules)
        self.assertIn("finpay_pipeline.finpay_cluster.sheets_common", modules)

    def test_monthly_publication_is_queued_through_sheet_write_and_audit(self):
        text = _monthly_workflow_text()
        self.assertRegex(text, r"(?ms)^concurrency:\s+limit: 1\s+behavior: QUEUE$")
        tasks = text.split("\ntasks:\n", 1)[1]
        self.assertEqual(
            re.findall(r"(?m)^  - id: (\w+)$", tasks),
            [
                "calculate_and_optionally_publish_month",
                "write_finpay_monthly_google_sheet",
                "record_finpay_monthly_google_status",
            ],
        )

    def test_monthly_sheet_retry_and_failure_audit_secret_mapping(self):
        task = _task_block(_monthly_workflow_text(), "write_finpay_monthly_google_sheet")
        self.assertIn('runIf: "{{ inputs.write_gsheet }}"', task)
        self.assertRegex(
            task,
            r"retry:\s+type: exponential\s+interval: PT10S\s+"
            r"maxInterval: PT60S\s+maxAttempts: 3",
        )
        for name in ("HOST", "PORT", "NAME", "USER", "PASSWORD"):
            self.assertIn(
                f"FINPAY_DB_{name}: \"{{{{ secret('FINPAY_TXN_DB_{name}') }}}}\"", task,
            )
        self.assertNotIn("networkMode: host", task)


class FinPayMonthlyGoogleWriterBehaviorTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(directory.name)
        self.result = {
            "published": False,
            "publication_id": "synthetic-publication",
            "cluster_id": "411311",
            "report_month": "2026-08",
            "status": "READY_FOR_APPROVAL",
        }
        self.env = {
            "SECRET_GCP_SA_KEY": '{"synthetic": true}',
            "TARGET_SPREADSHEET": "synthetic spreadsheet",
            "TARGET_WORKSHEET": "synthetic monthly worksheet",
        }
        self.credential_paths = []
        self.client = object()

        def make_client(path):
            self.credential_paths.append(Path(path))
            self.assertEqual(Path(path).read_text(), '{"synthetic": true}')
            return self.client

        # Only the external boundaries are faked; execute the workflow's real script.
        self.make_client = Mock(side_effect=make_client)
        self.write_monthly = Mock(
            return_value={"worksheet": "synthetic monthly worksheet", "rows": 7}
        )
        self.get_dsn = Mock(return_value="synthetic-not-a-dsn")
        self.audit_publication = Mock()
        self.patchers = (
            patch.object(sheets_common, "make_gspread_client", self.make_client),
            patch.object(monthly, "write_finpay_monthly_to_gsheet", self.write_monthly),
            patch.object(database, "postgres_dsn_from_env", self.get_dsn),
            patch.object(monthly, "mark_finpay_google_publication_status", self.audit_publication),
        )
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.kestra = ModuleType("kestra")
        self.outputs = Mock()
        self.kestra.Kestra = SimpleNamespace(outputs=self.outputs)

    def _execute_task(self, task_id="write_finpay_monthly_google_sheet"):
        Path("finpay_monthly_result.json").write_text(json.dumps(self.result))
        task = _task_block(_monthly_workflow_text(), task_id)
        script = textwrap.dedent(task.split("    script: |\n", 1)[1])
        with (
            patch.dict(os.environ, self.env, clear=True),
            patch.dict(sys.modules, {"kestra": self.kestra}),
            patch.object(sys, "path", list(sys.path)),
        ):
            exec(compile(script, str(MONTHLY_WORKFLOW_PATH), "exec"), {})

    def _assert_write_result(self, status):
        artifact = json.loads(Path("finpay_google_write_result.json").read_text())
        self.assertEqual(artifact["status"], status)
        self.assertEqual(artifact["publication_id"], "synthetic-publication")
        self.outputs.assert_called_with(artifact)
        return artifact

    def test_failed_preview_raises_after_failed_artifact_and_output(self):
        self.write_monthly.side_effect = RuntimeError("synthetic Sheets outage")
        with self.assertRaisesRegex(RuntimeError, "synthetic Sheets outage"):
            self._execute_task()
        artifact = self._assert_write_result("FAILED")
        self.assertEqual(artifact["error"], "synthetic Sheets outage")
        self.get_dsn.assert_not_called()
        self.audit_publication.assert_not_called()
        self.assertEqual(len(self.credential_paths), 1)
        self.assertFalse(self.credential_paths[0].exists())

    def test_missing_credentials_fail_preview_without_database_writes(self):
        for key in ("", "{}"):
            with self.subTest(key=key):
                self.env["SECRET_GCP_SA_KEY"] = key
                with self.assertRaisesRegex(RuntimeError, "GCP_SA_KEY"):
                    self._execute_task()
                self._assert_write_result("FAILED")
        self.make_client.assert_not_called()
        self.write_monthly.assert_not_called()
        self.get_dsn.assert_not_called()
        self.audit_publication.assert_not_called()

    def test_published_failure_audits_failed_before_raising(self):
        self.result["published"] = True
        self.write_monthly.side_effect = RuntimeError("synthetic Sheets outage")

        def audit(dsn, publication_id, status, error):
            self.assertEqual((dsn, publication_id, status, error), (
                "synthetic-not-a-dsn", "synthetic-publication", "FAILED", "synthetic Sheets outage"
            ))
            self._assert_write_result("FAILED")
            self.assertFalse(self.credential_paths[0].exists())

        self.audit_publication.side_effect = audit
        with self.assertRaisesRegex(RuntimeError, "synthetic Sheets outage"):
            self._execute_task()
        self.audit_publication.assert_called_once()

    def test_published_missing_credentials_are_audited(self):
        self.result["published"] = True
        self.env["SECRET_GCP_SA_KEY"] = "{}"
        with self.assertRaisesRegex(RuntimeError, "GCP_SA_KEY"):
            self._execute_task()
        artifact = self._assert_write_result("FAILED")
        self.audit_publication.assert_called_once_with(
            "synthetic-not-a-dsn", "synthetic-publication", "FAILED", artifact["error"]
        )

    def test_client_creation_failure_cleans_up_credentials(self):
        def fail_client(path):
            self.credential_paths.append(Path(path))
            raise RuntimeError("synthetic client failure")

        self.make_client.side_effect = fail_client
        with self.assertRaisesRegex(RuntimeError, "synthetic client failure"):
            self._execute_task()
        self._assert_write_result("FAILED")
        self.assertFalse(self.credential_paths[0].exists())
        self.write_monthly.assert_not_called()

    def test_success_retains_writer_call_artifact_and_separate_audit(self):
        for published in (False, True):
            with self.subTest(published=published):
                self.result["published"] = published
                self._execute_task()
                artifact = self._assert_write_result("COMPLETE")
                self.assertEqual(artifact, {
                    "status": "COMPLETE",
                    "publication_id": "synthetic-publication",
                    "worksheet": "synthetic monthly worksheet",
                    "rows": 7,
                })
                self.write_monthly.assert_called_with(
                    self.client,
                    spreadsheet_title="synthetic spreadsheet",
                    worksheet_title="synthetic monthly worksheet",
                    result=self.result,
                )
                self.assertFalse(self.credential_paths[-1].exists())
        self.get_dsn.assert_not_called()
        self.audit_publication.assert_not_called()
        self._execute_task("record_finpay_monthly_google_status")
        self.audit_publication.assert_called_once_with(
            "synthetic-not-a-dsn", "synthetic-publication", "COMPLETE", None
        )

    def test_failed_attempt_can_be_retried_then_recorded_complete(self):
        self.result["published"] = True
        self.write_monthly.side_effect = [
            RuntimeError("synthetic transient outage"),
            {"worksheet": "synthetic monthly worksheet", "rows": 7},
        ]
        with self.assertRaisesRegex(RuntimeError, "synthetic transient outage"):
            self._execute_task()
        self._assert_write_result("FAILED")
        self._execute_task()
        self._assert_write_result("COMPLETE")
        self._execute_task("record_finpay_monthly_google_status")
        self.assertEqual(
            [call.args[2] for call in self.audit_publication.call_args_list],
            ["FAILED", "COMPLETE"],
        )
        self.assertEqual(len(self.credential_paths), 2)
        self.assertFalse(any(path.exists() for path in self.credential_paths))


if __name__ == "__main__":
    unittest.main()
