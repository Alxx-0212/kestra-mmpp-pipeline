import csv
import json
import os
import re
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import gspread
from google.oauth2.service_account import Credentials


WORKFLOW_PATH = (
    Path(__file__).resolve().parents[1]
    / "finpay_cluster_cell"
    / "workflows"
    / "finpay_cell_monthly_fee_summary_v1.yml"
)
ROSTER = {
    "MMPP": (
        ("PKY", "412110"),
        ("MRT", "422090"),
        ("BGI", "422010"),
        ("TNT", "422220"),
        ("TDR", "422100"),
        ("MRW", "422180"),
    ),
    "GMM": (
        ("BOLMONG", "422040"),
        ("KOTAMOBAGU", "422140"),
    ),
}
CSV_FIELDS = (
    "report_month",
    "company",
    "company_order",
    "cluster_alias",
    "cluster_id",
    "cluster_order",
    "coverage_status",
    "expected_cell_days",
    "present_cell_days",
    "missing_cell_days",
    "invalid_summary_rows",
    "unexpected_cell_days",
    "fee_ngrs_count",
    "fee_ngrs_amount",
    "out_cluster_purchase_count",
    "out_cluster_expected_amount",
    "fee_st_count",
    "fee_st_amount",
    "bar_a_hold_count",
    "bar_a_hold_amount",
)


def kestra_script_source():
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    task_start = text.index("  - id: publish_monthly_fee_summary_sheet9\n")
    task = text[task_start:]
    marker = "    script: |-\n"
    script_lines = task.split(marker, 1)[1].splitlines()
    source = []
    for line in script_lines:
        if line and not line.startswith("      "):
            break
        source.append(line[6:] if line.startswith("      ") else "")
    return "\n".join(source)


def synthetic_rows(months=("2026-10-01",)):
    rows = []
    for month in months:
        report_month = date.fromisoformat(month)
        if report_month.month == 12:
            next_month = date(report_month.year + 1, 1, 1)
        else:
            next_month = date(report_month.year, report_month.month + 1, 1)
        expected_days = (next_month - report_month).days * 18
        for company_order, (company, clusters) in enumerate(ROSTER.items(), 1):
            for cluster_order, (alias, cluster_id) in enumerate(clusters, 1):
                index = company_order * 10 + cluster_order
                purchase_count = index
                rows.append({
                    "report_month": month,
                    "company": company,
                    "company_order": str(company_order),
                    "cluster_alias": alias,
                    "cluster_id": cluster_id,
                    "cluster_order": str(cluster_order),
                    "coverage_status": "COMPLETE",
                    "expected_cell_days": str(expected_days),
                    "present_cell_days": str(expected_days),
                    "missing_cell_days": "0",
                    "invalid_summary_rows": "0",
                    "unexpected_cell_days": "0",
                    "fee_ngrs_count": str(index),
                    "fee_ngrs_amount": str(index * 20),
                    "out_cluster_purchase_count": str(purchase_count),
                    "out_cluster_expected_amount": str(purchase_count * 200),
                    "fee_st_count": str(index + 2),
                    "fee_st_amount": str((index + 2) * 100),
                    "bar_a_hold_count": str(index + 3),
                    "bar_a_hold_amount": str((index + 3) * 50),
                })
    return rows


class FakeWorksheet:
    def __init__(self):
        self.id = 8
        self.row_count = 1000
        self.col_count = 26
        self.values = []
        self.update_args = None

    def get_all_values(self):
        return self.values if self.values else [[""]]

    def update(self, *, range_name, values, value_input_option):
        self.update_args = (range_name, value_input_option)
        self.values = values
        return {"updatedRange": range_name}

    def get(self, range_name, value_render_option):
        match = re.fullmatch(r"[A-Z]+(\d+):[A-Z]+(\d+)", range_name)
        start_row, end_row = (int(value) for value in match.groups())
        selected = list(self.values[start_row - 1:end_row])
        while selected and not any(str(value).strip() for value in selected[-1]):
            selected.pop()
        return selected


class FakeSpreadsheet:
    def __init__(self, worksheet):
        self.worksheet_value = worksheet
        self.batch_requests = []
        self.batch_call_count = 0
        self.protected_ranges = []
        self.merges = []
        self.next_protected_range_id = 1
        self.implicit_owner_emails = []

    def batch_update(self, body):
        self.batch_call_count += 1
        self.batch_requests.extend(body["requests"])
        replies = []
        for request in body["requests"]:
            update = request.get("updateCells")
            if update and "rows" in update:
                grid_range = update["range"]
                start_row = grid_range["startRowIndex"]
                end_row = grid_range["endRowIndex"]
                start_column = grid_range["startColumnIndex"]
                end_column = grid_range["endColumnIndex"]
                while len(self.worksheet_value.values) < end_row:
                    self.worksheet_value.values.append([])
                for row_offset, row in enumerate(update["rows"]):
                    target_row = self.worksheet_value.values[start_row + row_offset]
                    while len(target_row) < end_column:
                        target_row.append("")
                    for column_offset, cell in enumerate(row.get("values", [])):
                        value = cell.get("userEnteredValue", {})
                        target_row[start_column + column_offset] = next(
                            (value[key] for key in ("formulaValue", "stringValue", "numberValue", "boolValue") if key in value),
                            "",
                        )
            grid = request.get("updateSheetProperties", {}).get("properties", {}).get("gridProperties", {})
            if "rowCount" in grid:
                self.worksheet_value.row_count = grid["rowCount"]
            if "columnCount" in grid:
                self.worksheet_value.col_count = grid["columnCount"]
            add_protection = request.get("addProtectedRange")
            if add_protection:
                protected = dict(add_protection["protectedRange"])
                editors = dict(protected.get("editors", {}))
                editors["users"] = sorted(set(editors.get("users", [])) | set(self.implicit_owner_emails))
                protected["editors"] = editors
                protected["protectedRangeId"] = self.next_protected_range_id
                protected_id = self.next_protected_range_id
                self.next_protected_range_id += 1
                self.protected_ranges.append(protected)
                replies.append({"addProtectedRange": {
                    "protectedRange": {"protectedRangeId": protected_id},
                }})
                continue
            update_protection = request.get("updateProtectedRange")
            if update_protection:
                protected = dict(update_protection["protectedRange"])
                editors = dict(protected.get("editors", {}))
                editors["users"] = sorted(set(editors.get("users", [])) | set(self.implicit_owner_emails))
                protected["editors"] = editors
                for index, current in enumerate(self.protected_ranges):
                    if current["protectedRangeId"] == protected["protectedRangeId"]:
                        self.protected_ranges[index] = dict(protected)
                        break
            delete_protection = request.get("deleteProtectedRange")
            if delete_protection:
                self.protected_ranges = [
                    current for current in self.protected_ranges
                    if current["protectedRangeId"] != delete_protection["protectedRangeId"]
                ]
            unmerge = request.get("unmergeCells")
            if unmerge:
                self.merges = [current for current in self.merges if current != unmerge["range"]]
            merge = request.get("mergeCells")
            if merge:
                self.merges.append(dict(merge["range"]))
            replies.append({})
        return {"replies": replies}

    def fetch_sheet_metadata(self, params):
        return {
            "sheets": [{
                "properties": {
                    "sheetId": self.worksheet_value.id,
                    "title": "Sheet9",
                    "gridProperties": {
                        "rowCount": self.worksheet_value.row_count,
                        "columnCount": self.worksheet_value.col_count,
                    },
                },
                "merges": [dict(item) for item in self.merges],
                "protectedRanges": [dict(item) for item in self.protected_ranges],
            }],
        }

    def worksheet(self, title):
        if title != "Sheet9":
            raise AssertionError("workflow attempted to use the wrong worksheet")
        return self.worksheet_value


class FakeClient:
    def __init__(self, spreadsheet):
        self.spreadsheet = spreadsheet

    def open_by_key(self, spreadsheet_id):
        if spreadsheet_id != "target-spreadsheet-id":
            raise AssertionError("workflow attempted to use the wrong spreadsheet")
        return self.spreadsheet

    def set_timeout(self, timeout):
        self.timeout = timeout


class CellMonthlyFeeSummaryScriptTest(unittest.TestCase):
    def make_environment(self, report_month="2026-10-01", month_index=0, max_month_index=1):
        return {
            "GCP_SA_KEY": json.dumps({"client_email": "writer@example.test"}),
            "CELL_FORMAT_WRITER_EMAIL": "writer@example.test",
            "CELL_FORMAT_FINANCE_EMAILS": "finance@example.test",
            "FINPAY_PROTECTION_EDITOR_EMAILS": "finance@example.test",
            "MONTHLY_SUMMARY_SPREADSHEET_ID": "target-spreadsheet-id",
            "MONTHLY_SUMMARY_WORKSHEET": "Sheet9",
            "REPORTING_START_DATE": "2026-10-01",
            "REPORT_MONTH_START": report_month,
            "MONTH_INDEX": str(month_index),
            "MAX_MONTH_INDEX": str(max_month_index),
        }

    def execute_script(self, script, rows, spreadsheet, client, env):
        credentials = type("FakeCredentials", (), {"client_email": "writer@example.test"})()
        with TemporaryDirectory() as temp_dir:
            previous_cwd = os.getcwd()
            try:
                os.chdir(temp_dir)
                with open("monthly_fee_data.csv", "w", newline="", encoding="utf-8") as output:
                    writer = csv.DictWriter(output, fieldnames=CSV_FIELDS)
                    writer.writeheader()
                    writer.writerows(rows)
                with patch.dict(os.environ, env, clear=False), \
                     patch("gspread.Client", return_value=client), \
                     patch("google.auth.transport.requests.AuthorizedSession", return_value=object()), \
                     patch.object(Credentials, "from_service_account_info", return_value=credentials), \
                     patch("builtins.print"):
                    exec(compile(script, str(WORKFLOW_PATH), "exec"), {"__name__": "__main__"})
                with open("monthly_fee_summary_result.json", encoding="utf-8") as result_file:
                    return json.load(result_file)
            finally:
                os.chdir(previous_cwd)

    def test_monthly_block_places_all_company_fee_panels_horizontally(self):
        script = kestra_script_source()
        compile(script, str(WORKFLOW_PATH), "exec")
        worksheet = FakeWorksheet()
        spreadsheet = FakeSpreadsheet(worksheet)
        client = FakeClient(spreadsheet)
        result = self.execute_script(
            script, synthetic_rows(), spreadsheet, client, self.make_environment(),
        )

        value_write = next(
            request["updateCells"]
            for request in spreadsheet.batch_requests
            if "updateCells" in request and "rows" in request["updateCells"]
        )
        self.assertEqual(value_write["range"]["startRowIndex"], 0)
        self.assertEqual(value_write["range"]["endRowIndex"], 10)
        self.assertEqual(value_write["range"]["endColumnIndex"], 47)
        self.assertEqual(worksheet.values[0][0], "MMPP")
        self.assertEqual(worksheet.values[0][24], "GMM")
        expected_titles = {
            "FEE NGRS - RECHARGEFEE (RP20/TRX)",
            "EXPECTED RECHARGE OUT CLUSTER FEE (COUNT x RP200)",
            "ST FEE - SELLTHRUFEE (RP100) | BAR PLATFORM",
            "HOLD ST FEE - SELLTHRUSALESFEE | BAR B FINPAY",
        }
        self.assertEqual(
            {
                value.removeprefix("2026-10 | ")
                for value in worksheet.values[1]
                if isinstance(value, str) and value.startswith("2026-10 | ")
            },
            expected_titles,
        )
        expected_headers = [
            "CLUSTER", "FEE SISTEM (Rp)", "FEE TELKOMSEL (Rp)", "GAP (Rp)", "KETERANGAN",
        ]
        self.assertEqual(worksheet.values[2][0:5], expected_headers)
        self.assertEqual(worksheet.values[2][24:29], expected_headers)
        self.assertEqual(worksheet.values[3][0:5], ["PKY", 220, "", '=IF(C4="","",B4-C4)', ""])
        self.assertEqual(worksheet.values[3][6:11], ["PKY", 2200, "", '=IF(I4="","",H4-I4)', ""])
        self.assertEqual(worksheet.values[3][12:17], ["PKY", 1300, "", '=IF(O4="","",N4-O4)', ""])
        self.assertEqual(worksheet.values[3][18:23], ["PKY", 700, "", '=IF(U4="","",T4-U4)', ""])
        self.assertEqual(worksheet.values[3][24:29], ["BOLMONG", 420, "", '=IF(AA4="","",Z4-AA4)', ""])
        self.assertEqual(worksheet.values[3][30:35], ["BOLMONG", 4200, "", '=IF(AG4="","",AF4-AG4)', ""])
        self.assertEqual(worksheet.values[3][36:41], ["BOLMONG", 2300, "", '=IF(AM4="","",AL4-AM4)', ""])
        self.assertEqual(worksheet.values[3][42:47], ["BOLMONG", 1200, "", '=IF(AS4="","",AR4-AS4)', ""])
        self.assertEqual(worksheet.values[9][0:5], ["TOTAL", 1620, "=SUM(C4:C9)", "=SUM(D4:D9)", ""])
        self.assertEqual(worksheet.values[9][24:29], ["TOTAL", 860, "=SUM(AA4:AA5)", "=SUM(AB4:AB5)", ""])
        self.assertFalse(any("ID Cluster" in row or "Jenis Baris" in row for row in worksheet.values))
        self.assertTrue(any(request.get("updateSheetProperties") for request in spreadsheet.batch_requests))
        self.assertTrue(any(request.get("repeatCell") for request in spreadsheet.batch_requests))
        self.assertEqual(sum(1 for request in spreadsheet.batch_requests if request.get("mergeCells")), 10)
        company_fills = [
            request["repeatCell"]
            for request in spreadsheet.batch_requests
            if request.get("repeatCell", {}).get("range", {}).get("startRowIndex") == 0
            and request.get("repeatCell", {}).get("range", {}).get("endRowIndex") == 1
            and request.get("repeatCell", {}).get("fields") == "userEnteredFormat.backgroundColor"
        ]
        self.assertEqual(len(company_fills), 2)
        self.assertEqual(
            {(item["range"]["startColumnIndex"], item["range"]["endColumnIndex"]) for item in company_fills},
            {(0, 23), (24, 47)},
        )
        self.assertEqual(
            len({json.dumps(item["cell"]["userEnteredFormat"]["backgroundColor"], sort_keys=True) for item in company_fills}),
            2,
        )
        border_requests = [request["updateBorders"] for request in spreadsheet.batch_requests if request.get("updateBorders")]
        self.assertEqual(len(border_requests), 12)
        self.assertTrue(any(
            request["range"].get("startColumnIndex") == 23
            and request["range"].get("endColumnIndex") == 24
            and request.get("left", {}).get("style") == "SOLID_THICK"
            for request in border_requests
        ))
        self.assertTrue(any(
            request["range"].get("startColumnIndex") == 0
            and request["range"].get("endColumnIndex") == 23
            and request.get("right", {}).get("style") == "SOLID_THICK"
            for request in border_requests
        ))
        self.assertTrue(any(
            request["range"].get("startColumnIndex") == 24
            and request["range"].get("endColumnIndex") == 47
            and request.get("left", {}).get("style") == "SOLID_THICK"
            for request in border_requests
        ))
        self.assertEqual(spreadsheet.batch_call_count, 1)
        self.assertEqual(result["report_month"], "2026-10")
        self.assertEqual(result["protected_through_month"], "2026-11")
        input_protections = [
            item for item in spreadsheet.protected_ranges
            if ":INPUT:" in item["description"]
        ]
        self.assertEqual(len(input_protections), 48)
        self.assertTrue(all(item["editors"]["users"] == ["finance@example.test", "writer@example.test"] for item in input_protections))
        computed_protection = next(
            item for item in spreadsheet.protected_ranges
            if item["description"].endswith(":COMPUTED")
        )
        self.assertEqual(computed_protection["range"], {"sheetId": worksheet.id})
        self.assertEqual(len(computed_protection["unprotectedRanges"]), 48)
        self.assertEqual(computed_protection["editors"]["users"], ["writer@example.test"])

        before_count = len(spreadsheet.protected_ranges)
        before_request_count = len(spreadsheet.batch_requests)
        second_result = self.execute_script(
            script, synthetic_rows(), spreadsheet, client, self.make_environment(),
        )
        self.assertEqual(second_result["report_month"], "2026-10")
        self.assertEqual(len(spreadsheet.protected_ranges), before_count)
        self.assertFalse(any(
            request.get("addProtectedRange")
            for request in spreadsheet.batch_requests[before_request_count:]
        ))

    def test_selected_month_writes_only_its_offset_block(self):
        script = kestra_script_source()
        worksheet = FakeWorksheet()
        worksheet.values = [["prior month placeholder"]]
        spreadsheet = FakeSpreadsheet(worksheet)
        client = FakeClient(spreadsheet)
        result = self.execute_script(
            script,
            synthetic_rows(("2026-11-01",)),
            spreadsheet,
            client,
            self.make_environment("2026-11-01", month_index=1, max_month_index=1),
        )

        value_write = next(
            request["updateCells"]
            for request in spreadsheet.batch_requests
            if "updateCells" in request and "rows" in request["updateCells"]
        )
        self.assertEqual(value_write["range"]["startRowIndex"], 11)
        self.assertEqual(value_write["range"]["endRowIndex"], 21)
        self.assertEqual(worksheet.values[0][0], "prior month placeholder")
        self.assertEqual(worksheet.values[11][0], "MMPP")
        self.assertEqual(worksheet.values[12][0], "2026-11 | FEE NGRS - RECHARGEFEE (RP20/TRX)")
        self.assertEqual(result["month_index"], 1)

    def test_implicit_workbook_owner_is_allowed_in_protection_readback(self):
        spreadsheet = FakeSpreadsheet(FakeWorksheet())
        spreadsheet.implicit_owner_emails = ["owner@example.test"]
        client = FakeClient(spreadsheet)
        result = self.execute_script(
            kestra_script_source(),
            synthetic_rows(),
            spreadsheet,
            client,
            self.make_environment(),
        )

        self.assertEqual(result["report_month"], "2026-10")
        self.assertTrue(all(
            "owner@example.test" in item["editors"]["users"]
            for item in spreadsheet.protected_ranges
        ))

    def test_legacy_monthly_input_protections_are_migrated_safely(self):
        worksheet = FakeWorksheet()
        spreadsheet = FakeSpreadsheet(worksheet)
        old_input_range = {
            "sheetId": worksheet.id,
            "startRowIndex": 5,
            "endRowIndex": 11,
            "startColumnIndex": 6,
            "endColumnIndex": 7,
        }
        spreadsheet.protected_ranges = [
            {
                "protectedRangeId": 1,
                "description": "FINPAY_MONTHLY_FEE_SUMMARY_SHEET9_V1:COMPUTED",
                "range": {"sheetId": worksheet.id},
                "warningOnly": False,
                "unprotectedRanges": [old_input_range],
                "editors": {"users": ["writer@example.test"], "domainUsersCanEdit": False},
            },
            {
                "protectedRangeId": 2,
                "description": "FINPAY_MONTHLY_FEE_SUMMARY_SHEET9_V1:INPUT:2026-10:R05-11:C06-07",
                "range": old_input_range,
                "warningOnly": False,
                "unprotectedRanges": [],
                "editors": {
                    "users": ["finance@example.test", "writer@example.test"],
                    "domainUsersCanEdit": False,
                },
            },
        ]
        spreadsheet.next_protected_range_id = 3
        client = FakeClient(spreadsheet)

        result = self.execute_script(
            kestra_script_source(),
            synthetic_rows(),
            spreadsheet,
            client,
            self.make_environment(),
        )

        self.assertEqual(result["report_month"], "2026-10")
        self.assertTrue(any(
            request.get("deleteProtectedRange", {}).get("protectedRangeId") == 2
            for request in spreadsheet.batch_requests
        ))
        self.assertEqual(len(spreadsheet.protected_ranges), 49)
        self.assertFalse(any(
            item["description"].endswith("R05-11:C06-07")
            for item in spreadsheet.protected_ranges
        ))

    def test_synthetic_legacy_layout_is_cleared_before_new_month_block(self):
        worksheet = FakeWorksheet()
        worksheet.values = [[""] * 47 for _ in range(12)]
        worksheet.values[0][0] = "FINPAY MONTHLY FEE SUMMARY - 2026-10 - SYNTHETIC PREVIEW"
        worksheet.values[1][0] = "MMPP"
        worksheet.values[1][24] = "GMM"
        titles = (
            "FEE NGRS - RECHARGEFEE (RULE RP20/TRX)",
            "EXPECTED RECHARGE OUT CLUSTER FEE (COUNT x RP200)",
            "ST FEE - SELLTHRUFEE (RP100) | BAR PLATFORM",
            "HOLD ST FEE - SELLTHRUSALESFEE | BAR B FINPAY",
        )
        for panel_index, panel_start in enumerate(range(0, 48, 6)):
            title_index = panel_index % 4
            worksheet.values[2][panel_start] = f"2026-10 | SYNTHETIC PREVIEW | {titles[title_index]}"
            worksheet.values[3][panel_start:panel_start + 5] = [
                "CLUSTER", "FEE SISTEM (Rp)", "FEE TELKOMSEL (Rp)", "GAP (Rp)", "KETERANGAN",
            ]
        worksheet.values[4][0] = "PKY"
        worksheet.values[4][1] = 220
        spreadsheet = FakeSpreadsheet(worksheet)
        legacy_merges = [{
            "sheetId": worksheet.id,
            "startRowIndex": 0,
            "endRowIndex": 1,
            "startColumnIndex": 0,
            "endColumnIndex": 47,
        }, {
            "sheetId": worksheet.id,
            "startRowIndex": 1,
            "endRowIndex": 2,
            "startColumnIndex": 0,
            "endColumnIndex": 23,
        }, {
            "sheetId": worksheet.id,
            "startRowIndex": 1,
            "endRowIndex": 2,
            "startColumnIndex": 24,
            "endColumnIndex": 47,
        }]
        legacy_merges.extend({
            "sheetId": worksheet.id,
            "startRowIndex": 2,
            "endRowIndex": 3,
            "startColumnIndex": panel_start,
            "endColumnIndex": panel_start + 5,
        } for panel_start in range(0, 48, 6))
        spreadsheet.merges = legacy_merges
        client = FakeClient(spreadsheet)

        result = self.execute_script(
            kestra_script_source(),
            synthetic_rows(),
            spreadsheet,
            client,
            self.make_environment(),
        )

        self.assertEqual(result["report_month"], "2026-10")
        self.assertEqual(worksheet.values[0][0], "MMPP")
        self.assertEqual(worksheet.values[0][24], "GMM")
        self.assertEqual(worksheet.values[1][0], "2026-10 | FEE NGRS - RECHARGEFEE (RP20/TRX)")
        self.assertEqual(worksheet.values[10], [""] * 47)
        self.assertEqual(worksheet.values[11], [""] * 47)
        self.assertTrue(any(
            request.get("updateCells", {}).get("range", {}).get("endRowIndex") == 12
            for request in spreadsheet.batch_requests
        ))
        self.assertFalse(any(
            merge["startRowIndex"] == 2 for merge in spreadsheet.merges
        ))

    def test_large_protection_plan_keeps_the_whole_sheet_locked_until_inputs_exist(self):
        script = kestra_script_source()
        worksheet = FakeWorksheet()
        worksheet.row_count = 10
        worksheet.col_count = 8
        spreadsheet = FakeSpreadsheet(worksheet)
        client = FakeClient(spreadsheet)
        self.execute_script(
            script,
            synthetic_rows(),
            spreadsheet,
            client,
            self.make_environment(max_month_index=20),
        )

        requests = spreadsheet.batch_requests
        first_parent_add = next(
            index for index, request in enumerate(requests)
            if request.get("addProtectedRange", {}).get("protectedRange", {}).get("description", "").endswith(":COMPUTED")
        )
        parent_add = requests[first_parent_add]["addProtectedRange"]["protectedRange"]
        self.assertEqual(parent_add["unprotectedRanges"], [])
        parent_update = next(
            index for index, request in enumerate(requests)
            if request.get("updateProtectedRange", {}).get("protectedRange", {}).get("description", "").endswith(":COMPUTED")
        )
        input_adds = [
            index for index, request in enumerate(requests)
            if ":INPUT:" in request.get("addProtectedRange", {}).get("protectedRange", {}).get("description", "")
        ]
        self.assertEqual(len(input_adds), 24 * 21)
        self.assertGreater(parent_update, max(input_adds))
        self.assertEqual(worksheet.row_count, 20 * 11 + 10)

    def test_incomplete_coverage_fails_before_any_sheet_access(self):
        script = kestra_script_source()
        worksheet = FakeWorksheet()
        spreadsheet = FakeSpreadsheet(worksheet)
        client = FakeClient(spreadsheet)
        rows = synthetic_rows()
        for row in rows:
            row["coverage_status"] = "INCOMPLETE"
            row["missing_cell_days"] = "1"

        with self.assertRaisesRegex(RuntimeError, "coverage is incomplete"):
            self.execute_script(
                script, rows, spreadsheet, client, self.make_environment(),
            )

        self.assertEqual(worksheet.values, [])
        self.assertEqual(spreadsheet.batch_requests, [])

    def test_unmanaged_sheet_protection_fails_before_any_write(self):
        worksheet = FakeWorksheet()
        spreadsheet = FakeSpreadsheet(worksheet)
        spreadsheet.protected_ranges = [{
            "protectedRangeId": 99,
            "description": "stakeholder-managed-protection",
            "range": {"sheetId": worksheet.id},
        }]
        client = FakeClient(spreadsheet)

        with self.assertRaisesRegex(RuntimeError, "unmanaged protected range"):
            self.execute_script(
                kestra_script_source(),
                synthetic_rows(),
                spreadsheet,
                client,
                self.make_environment(),
            )

        self.assertEqual(spreadsheet.batch_requests, [])


if __name__ == "__main__":
    unittest.main()
