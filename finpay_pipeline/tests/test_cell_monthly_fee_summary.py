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
    "disbursement_count",
    "disbursement_amount",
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
                    "disbursement_count": str(index + 4),
                    "disbursement_amount": str((index + 4) * 500),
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
        self.conditional_formats = []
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
            add_conditional = request.get("addConditionalFormatRule")
            if add_conditional:
                index = add_conditional.get("index", len(self.conditional_formats))
                self.conditional_formats.insert(index, dict(add_conditional["rule"]))
                replies.append({})
                continue
            delete_conditional = request.get("deleteConditionalFormatRule")
            if delete_conditional:
                index = delete_conditional["index"]
                self.conditional_formats.pop(index)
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
                    "title": "Sheet13",
                    "gridProperties": {
                        "rowCount": self.worksheet_value.row_count,
                        "columnCount": self.worksheet_value.col_count,
                    },
                },
                "merges": [dict(item) for item in self.merges],
                "protectedRanges": [dict(item) for item in self.protected_ranges],
                "conditionalFormats": [dict(item) for item in self.conditional_formats],
            }],
        }

    def worksheet(self, title):
        if title != "Sheet13":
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


def legacy_preview_workbook():
    worksheet = FakeWorksheet()
    worksheet.values = [[""] * 47 for _ in range(10)]
    worksheet.values[0][0] = "MMPP"
    worksheet.values[0][24] = "GMM"
    titles = (
        "FEE NGRS - RECHARGEFEE (RULE RP20/TRX)",
        "EXPECTED RECHARGE OUT CLUSTER FEE (COUNT x RP200)",
        "ST FEE - SELLTHRUFEE (RP100) | BAR PLATFORM",
        "HOLD ST FEE - SELLTHRUSALESFEE | BAR B FINPAY",
    )
    headers = [
        "CLUSTER", "FEE SISTEM (Rp)", "FEE TELKOMSEL (Rp)", "GAP (Rp)", "KETERANGAN",
    ]
    for panel_index, panel_start in enumerate(range(0, 48, 6)):
        title = titles[panel_index % 4]
        worksheet.values[1][panel_start] = f"2026-10 | SYNTHETIC PREVIEW | {title}"
        worksheet.values[2][panel_start:panel_start + 5] = headers
    worksheet.values[3][0:2] = ["PKY", 220]

    spreadsheet = FakeSpreadsheet(worksheet)
    spreadsheet.merges = [{
        "sheetId": worksheet.id,
        "startRowIndex": 0,
        "endRowIndex": 1,
        "startColumnIndex": 0,
        "endColumnIndex": 23,
    }, {
        "sheetId": worksheet.id,
        "startRowIndex": 0,
        "endRowIndex": 1,
        "startColumnIndex": 24,
        "endColumnIndex": 47,
    }]
    spreadsheet.merges.extend({
        "sheetId": worksheet.id,
        "startRowIndex": 1,
        "endRowIndex": 2,
        "startColumnIndex": panel_start,
        "endColumnIndex": panel_start + 5,
    } for panel_start in range(0, 48, 6))
    return worksheet, spreadsheet


class CellMonthlyFeeSummaryScriptTest(unittest.TestCase):
    def make_environment(self, report_month="2026-10-01", month_index=0, max_month_index=1):
        return {
            "GCP_SA_KEY": json.dumps({"client_email": "writer@example.test"}),
            "CELL_FORMAT_WRITER_EMAIL": "writer@example.test",
            "CELL_FORMAT_FINANCE_EMAILS": "finance@example.test",
            "FINPAY_PROTECTION_EDITOR_EMAILS": "finance@example.test",
            "MONTHLY_SUMMARY_SPREADSHEET_ID": "target-spreadsheet-id",
            "MONTHLY_SUMMARY_WORKSHEET": "Sheet13",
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
        self.assertEqual(value_write["range"]["endColumnIndex"], 59)
        self.assertEqual(worksheet.values[0][0], "MMPP")
        self.assertEqual(worksheet.values[0][30], "GMM")
        sheet_properties = next(
            request["updateSheetProperties"]
            for request in spreadsheet.batch_requests
            if request.get("updateSheetProperties")
        )
        self.assertEqual(sheet_properties["properties"]["gridProperties"]["frozenRowCount"], 1)
        expected_titles = {
            "FEE NGRS - RECHARGEFEE (RP20/TRX)",
            "EXPECTED RECHARGE OUT CLUSTER FEE (COUNT x RP200)",
            "ST FEE - SELLTHRUFEE (RP100) | BAR PLATFORM",
            "HOLD ST - BAR A SLSFEE (ST TRANSACTION)",
            "BAR B - DISBURSEMENT SUMMARY",
        }
        actual_titles = {
            value.removeprefix("2026-10 | ")
            for value in worksheet.values[1]
            if isinstance(value, str) and value.startswith("2026-10 | ")
        }
        self.assertEqual(actual_titles, expected_titles)
        expected_headers = [
            "CLUSTER", "FEE SISTEM (Rp)", "FEE TELKOMSEL (Rp)", "GAP (Rp)", "KETERANGAN",
        ]
        self.assertEqual(worksheet.values[2][0:5], expected_headers)
        self.assertEqual(worksheet.values[2][30:35], expected_headers)
        less_text = "BELUM SESUAI, FEE FINPAY < TOTAL FEE YANG TERCATAT"
        more_text = "BELUM SESUAI, FEE FINPAY > TOTAL FEE YANG TERCATAT"
        pky_status = f'=IF(C4="","",IF(D4=0,"SESUAI",IF(D4>0,"{less_text}","{more_text}")))'
        self.assertEqual(worksheet.values[3][0:5], ["PKY", 220, "", '=IF(C4="","",B4-C4)', pky_status])
        self.assertEqual(worksheet.values[3][6:11], ["PKY", 2200, "", '=IF(I4="","",H4-I4)', pky_status.replace("C4", "I4").replace("D4", "J4")])
        self.assertEqual(worksheet.values[3][12:17], ["PKY", 1300, "", '=IF(O4="","",N4-O4)', pky_status.replace("C4", "O4").replace("D4", "P4")])
        self.assertEqual(worksheet.values[3][18:23], ["PKY", 700, "", '=IF(U4="","",T4-U4)', pky_status.replace("C4", "U4").replace("D4", "V4")])
        self.assertEqual(worksheet.values[3][24:29], ["PKY", 7500, "", '=IF(AA4="","",Z4-AA4)', pky_status.replace("C4", "AA4").replace("D4", "AB4")])
        self.assertEqual(worksheet.values[3][30:35], ["BOLMONG", 420, "", '=IF(AG4="","",AF4-AG4)', pky_status.replace("C4", "AG4").replace("D4", "AH4")])
        self.assertEqual(worksheet.values[3][36:41], ["BOLMONG", 4200, "", '=IF(AM4="","",AL4-AM4)', pky_status.replace("C4", "AM4").replace("D4", "AN4")])
        self.assertEqual(worksheet.values[3][42:47], ["BOLMONG", 2300, "", '=IF(AS4="","",AR4-AS4)', pky_status.replace("C4", "AS4").replace("D4", "AT4")])
        self.assertEqual(worksheet.values[3][48:53], ["BOLMONG", 1200, "", '=IF(AY4="","",AX4-AY4)', pky_status.replace("C4", "AY4").replace("D4", "AZ4")])
        self.assertEqual(worksheet.values[3][54:59], ["BOLMONG", 12500, "", '=IF(BE4="","",BD4-BE4)', pky_status.replace("C4", "BE4").replace("D4", "BF4")])
        self.assertEqual(worksheet.values[5][30:35], ["TOTAL", 860, "=SUM(AG4:AG5)", "=SUM(AH4:AH5)", ""])
        self.assertEqual(worksheet.values[5][54:59], ["TOTAL", 25500, "=SUM(BE4:BE5)", "=SUM(BF4:BF5)", ""])
        self.assertEqual(worksheet.values[9][0:5], ["TOTAL", 1620, "=SUM(C4:C9)", "=SUM(D4:D9)", ""])
        self.assertEqual(worksheet.values[9][24:29], ["TOTAL", 52500, "=SUM(AA4:AA9)", "=SUM(AB4:AB9)", ""])
        self.assertEqual(worksheet.values[9][30:35], [""] * 5)
        self.assertEqual(worksheet.values[9][54:59], [""] * 5)
        self.assertFalse(any("ID Cluster" in row or "Jenis Baris" in row for row in worksheet.values))
        self.assertTrue(any(request.get("updateSheetProperties") for request in spreadsheet.batch_requests))
        self.assertTrue(any(request.get("repeatCell") for request in spreadsheet.batch_requests))
        merge_requests = [request["mergeCells"]["range"] for request in spreadsheet.batch_requests if request.get("mergeCells")]
        self.assertEqual(len(merge_requests), 13)
        gmm_blank_merges = [
            merge for merge in merge_requests
            if merge["startRowIndex"] == 6
            and merge["endRowIndex"] == 10
            and merge["startColumnIndex"] >= 30
        ]
        self.assertEqual(gmm_blank_merges, [{
            "sheetId": worksheet.id,
            "startRowIndex": 6,
            "endRowIndex": 10,
            "startColumnIndex": 30,
            "endColumnIndex": 59,
        }])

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
            {(0, 29), (30, 59)},
        )
        self.assertEqual(
            len({json.dumps(item["cell"]["userEnteredFormat"]["backgroundColor"], sort_keys=True) for item in company_fills}),
            2,
        )

        panel_alignments = [
            request["repeatCell"]
            for request in spreadsheet.batch_requests
            if request.get("repeatCell", {}).get("range", {}).get("startRowIndex") == 1
            and request.get("repeatCell", {}).get("range", {}).get("endRowIndex") == 10
            and request.get("repeatCell", {}).get("fields")
            == "userEnteredFormat.horizontalAlignment,userEnteredFormat.verticalAlignment"
        ]
        self.assertEqual(len(panel_alignments), 10)
        self.assertTrue(all(
            item["cell"]["userEnteredFormat"]["horizontalAlignment"] == "CENTER"
            for item in panel_alignments
        ))
        status_styles = [
            request["repeatCell"]
            for request in spreadsheet.batch_requests
            if request.get("repeatCell", {}).get("fields")
            == "userEnteredFormat.wrapStrategy,userEnteredFormat.textFormat.foregroundColor"
        ]
        self.assertEqual(len(status_styles), 10)
        self.assertEqual(
            {
                item["range"]["startColumnIndex"]
                for item in status_styles
            },
            {start + 4 for start in range(0, 59, 6)},
        )
        self.assertTrue(all(
            item["cell"]["userEnteredFormat"]["wrapStrategy"] == "WRAP"
            and item["cell"]["userEnteredFormat"]["textFormat"]["foregroundColor"] == {
                "red": 32 / 255,
                "green": 42 / 255,
                "blue": 51 / 255,
            }
            for item in status_styles
        ))
        conditional_adds = [
            request["addConditionalFormatRule"]
            for request in spreadsheet.batch_requests
            if request.get("addConditionalFormatRule")
        ]
        self.assertEqual(len(conditional_adds), 1)
        status_rule = conditional_adds[0]["rule"]
        self.assertEqual(status_rule["booleanRule"]["condition"]["type"], "TEXT_CONTAINS")
        self.assertEqual(status_rule["booleanRule"]["condition"]["values"], [{"userEnteredValue": "BELUM SESUAI"}])
        self.assertEqual(status_rule["booleanRule"]["format"]["textFormat"]["foregroundColor"], {
            "red": 217 / 255,
            "green": 48 / 255,
            "blue": 37 / 255,
        })
        self.assertEqual(len(status_rule["ranges"]), 10)
        self.assertEqual(len(spreadsheet.conditional_formats), 1)

        border_requests = [request["updateBorders"] for request in spreadsheet.batch_requests if request.get("updateBorders")]
        self.assertEqual(len(border_requests), 31)
        self.assertTrue(any(
            request["range"].get("startColumnIndex") == 0
            and request["range"].get("endColumnIndex") == 29
            and request.get("right", {}).get("style") == "SOLID_THICK"
            for request in border_requests
        ))
        self.assertTrue(any(
            request["range"].get("startColumnIndex") == 30
            and request["range"].get("endColumnIndex") == 59
            and request["range"].get("startRowIndex") == 0
            and request["range"].get("endRowIndex") == 6
            and request.get("left", {}).get("style") == "SOLID_THICK"
            for request in border_requests
        ))
        self.assertEqual(
            {
                request["range"]["startColumnIndex"]
                for request in border_requests
                if request.get("left", {}).get("style") == "NONE"
                and request.get("right", {}).get("style") == "NONE"
                and request.get("innerVertical", {}).get("style") == "NONE"
                and request["range"].get("startRowIndex") == 0
                and request["range"].get("endRowIndex") == 10
                and request["range"].get("endColumnIndex")
                == request["range"].get("startColumnIndex") + 1
            },
            {5, 11, 17, 23, 29, 35, 41, 47, 53},
        )
        spacer_clear_positions = [
            index for index, request in enumerate(border_requests)
            if request.get("left", {}).get("style") == "NONE"
            and request.get("right", {}).get("style") == "NONE"
            and request.get("innerVertical", {}).get("style") == "NONE"
            and request["range"].get("startRowIndex") == 0
            and request["range"].get("endRowIndex") == 10
        ]
        panel_border_positions = [
            index for index, request in enumerate(border_requests)
            if request["range"].get("startRowIndex") == 1
            and request["range"].get("startColumnIndex") in range(0, 59, 6)
            and request["range"].get("endColumnIndex") == request["range"].get("startColumnIndex") + 5
            and request.get("left", {}).get("style") == "SOLID_MEDIUM"
            and request.get("right", {}).get("style") == "SOLID_MEDIUM"
        ]
        self.assertEqual(len(panel_border_positions), 10)
        self.assertLess(max(spacer_clear_positions), min(panel_border_positions))
        self.assertTrue(any(
            request["range"].get("startRowIndex") == 6
            and request["range"].get("endRowIndex") == 10
            and request["range"].get("startColumnIndex") == 30
            and request["range"].get("endColumnIndex") == 59
            and request.get("innerVertical", {}).get("style") == "NONE"
            for request in border_requests
        ))
        gmm_table_grids = [
            request for request in border_requests
            if request["range"].get("startRowIndex") == 1
            and request["range"].get("endRowIndex") == 6
            and request["range"].get("startColumnIndex") in (30, 36, 42, 48, 54)
            and request["range"].get("endColumnIndex") == request["range"].get("startColumnIndex") + 5
            and request.get("innerHorizontal", {}).get("style") == "SOLID"
            and request.get("innerVertical", {}).get("style") == "SOLID"
        ]
        self.assertEqual(len(gmm_table_grids), 5)
        self.assertTrue(any(
            request["range"].get("startRowIndex") == 1
            and request["range"].get("endRowIndex") == 6
            and request["range"].get("startColumnIndex") == 54
            and request["range"].get("endColumnIndex") == 59
            and request.get("bottom", {}).get("style") == "SOLID_MEDIUM"
            for request in border_requests
        ))
        gmm_total_borders = [
            request for request in border_requests
            if request["range"].get("startRowIndex") == 5
            and request["range"].get("endRowIndex") == 6
            and request.get("bottom", {}).get("style") == "SOLID_MEDIUM"
            and request["range"].get("startColumnIndex", -1) >= 30
        ]
        self.assertEqual(
            {(item["range"]["startColumnIndex"], item["range"]["endColumnIndex"]) for item in gmm_total_borders},
            {(30, 35), (36, 41), (42, 47), (48, 53), (54, 59)},
        )
        self.assertTrue(any(
            request["range"].get("startRowIndex") == 9
            and request["range"].get("endRowIndex") == 10
            and request["range"].get("startColumnIndex") == 30
            and request["range"].get("endColumnIndex") == 59
            and request.get("bottom", {}).get("style") == "SOLID_THICK"
            for request in border_requests
        ))
        month_separators = [
            request for request in border_requests
            if request["range"].get("startRowIndex") == 10
            and request["range"].get("endRowIndex") == 11
            and request.get("bottom", {}).get("style") == "SOLID_THICK"
        ]
        self.assertEqual(
            {(request["range"]["startColumnIndex"], request["range"]["endColumnIndex"]) for request in month_separators},
            {(0, 29), (30, 59)},
        )
        self.assertFalse(any(
            request["range"].get("startColumnIndex", 0) <= 29
            < request["range"].get("endColumnIndex", 0)
            and request.get("bottom", {}).get("style") == "SOLID_THICK"
            for request in month_separators
        ))
        self.assertEqual(spreadsheet.batch_call_count, 3)
        self.assertEqual(result["report_month"], "2026-10")
        self.assertEqual(result["table_count"], 5)
        self.assertEqual(result["protected_through_month"], "2026-11")

        input_protections = [
            item for item in spreadsheet.protected_ranges
            if ":INPUT:" in item["description"]
        ]
        self.assertEqual(len(input_protections), 30)
        self.assertTrue(all(
            item["range"]["startColumnIndex"] % 6 == 2
            and item["range"]["endColumnIndex"] == item["range"]["startColumnIndex"] + 1
            for item in input_protections
        ))
        self.assertTrue(all(item["editors"]["users"] == ["finance@example.test", "writer@example.test"] for item in input_protections))
        computed_protection = next(
            item for item in spreadsheet.protected_ranges
            if item["description"].endswith(":COMPUTED")
        )
        self.assertEqual(computed_protection["range"], {"sheetId": worksheet.id})
        self.assertEqual(len(computed_protection["unprotectedRanges"]), 30)
        self.assertEqual(computed_protection["editors"]["users"], ["writer@example.test"])
        self.assertEqual(result["editable_input_range_count"], 30)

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

    def test_known_gmm_whitespace_merges_are_migrated(self):
        script = kestra_script_source()
        worksheet = FakeWorksheet()
        spreadsheet = FakeSpreadsheet(worksheet)
        client = FakeClient(spreadsheet)
        self.execute_script(
            script,
            synthetic_rows(),
            spreadsheet,
            client,
            self.make_environment(),
        )

        final_blank_merge = {
            "sheetId": worksheet.id,
            "startRowIndex": 6,
            "endRowIndex": 10,
            "startColumnIndex": 30,
            "endColumnIndex": 59,
        }
        spreadsheet.merges = [
            merge for merge in spreadsheet.merges if merge != final_blank_merge
        ]
        spreadsheet.merges.extend({
            "sheetId": worksheet.id,
            "startRowIndex": 6,
            "endRowIndex": 10,
            "startColumnIndex": panel_start + column_offset,
            "endColumnIndex": panel_start + column_offset + 1,
        } for panel_start in (30, 36, 42, 48, 54) for column_offset in range(5))

        result = self.execute_script(
            script,
            synthetic_rows(),
            spreadsheet,
            client,
            self.make_environment(),
        )

        self.assertEqual(result["report_month"], "2026-10")
        self.assertEqual(len(spreadsheet.merges), 13)
        self.assertIn(final_blank_merge, spreadsheet.merges)
        self.assertFalse(any(
            merge["startRowIndex"] == 6
            and merge["endRowIndex"] == 10
            and merge["startColumnIndex"] >= 30
            and merge["endColumnIndex"] == merge["startColumnIndex"] + 1
            for merge in spreadsheet.merges
        ))

    def test_partial_prior_gmm_merges_are_rejected(self):
        script = kestra_script_source()
        worksheet = FakeWorksheet()
        spreadsheet = FakeSpreadsheet(worksheet)
        client = FakeClient(spreadsheet)
        self.execute_script(
            script,
            synthetic_rows(),
            spreadsheet,
            client,
            self.make_environment(),
        )

        final_blank_merge = {
            "sheetId": worksheet.id,
            "startRowIndex": 6,
            "endRowIndex": 10,
            "startColumnIndex": 30,
            "endColumnIndex": 59,
        }
        spreadsheet.merges = [
            merge for merge in spreadsheet.merges if merge != final_blank_merge
        ]
        spreadsheet.merges.append({
            "sheetId": worksheet.id,
            "startRowIndex": 6,
            "endRowIndex": 10,
            "startColumnIndex": 30,
            "endColumnIndex": 31,
        })
        before_request_count = len(spreadsheet.batch_requests)

        with self.assertRaisesRegex(RuntimeError, "unmanaged merged range"):
            self.execute_script(
                script,
                synthetic_rows(),
                spreadsheet,
                client,
                self.make_environment(),
            )

        self.assertEqual(len(spreadsheet.batch_requests), before_request_count)

    def test_merge_overlapping_prior_month_boundary_is_rejected(self):
        script = kestra_script_source()
        worksheet = FakeWorksheet()
        spreadsheet = FakeSpreadsheet(worksheet)
        client = FakeClient(spreadsheet)
        self.execute_script(
            script,
            synthetic_rows(),
            spreadsheet,
            client,
            self.make_environment(),
        )
        spreadsheet.merges.append({
            "sheetId": worksheet.id,
            "startRowIndex": 11,
            "endRowIndex": 13,
            "startColumnIndex": 0,
            "endColumnIndex": 5,
        })
        before_request_count = len(spreadsheet.batch_requests)

        with self.assertRaisesRegex(RuntimeError, "unmanaged merged range"):
            self.execute_script(
                script,
                synthetic_rows(("2026-11-01",)),
                spreadsheet,
                client,
                self.make_environment("2026-11-01", month_index=1, max_month_index=1),
            )

        self.assertEqual(len(spreadsheet.batch_requests), before_request_count)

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
        self.assertEqual(value_write["range"]["startRowIndex"], 12)
        self.assertEqual(value_write["range"]["endRowIndex"], 22)
        self.assertEqual(worksheet.values[0][0], "prior month placeholder")
        self.assertEqual(worksheet.values[12][0], "")
        self.assertEqual(worksheet.values[13][0], "2026-11 | FEE NGRS - RECHARGEFEE (RP20/TRX)")
        self.assertEqual(result["month_index"], 1)

    def test_two_month_preview_preserves_both_stride_blocks(self):
        script = kestra_script_source()
        worksheet = FakeWorksheet()
        spreadsheet = FakeSpreadsheet(worksheet)
        client = FakeClient(spreadsheet)

        october = self.execute_script(
            script,
            synthetic_rows(),
            spreadsheet,
            client,
            self.make_environment(),
        )
        november = self.execute_script(
            script,
            synthetic_rows(("2026-11-01",)),
            spreadsheet,
            client,
            self.make_environment("2026-11-01", month_index=1, max_month_index=1),
        )

        self.assertEqual(october["report_month"], "2026-10")
        self.assertEqual(november["report_month"], "2026-11")
        self.assertEqual(worksheet.values[0][0], "MMPP")
        self.assertEqual(worksheet.values[0][30], "GMM")
        self.assertEqual(worksheet.values[12][0], "")
        self.assertEqual(worksheet.values[1][0], "2026-10 | FEE NGRS - RECHARGEFEE (RP20/TRX)")
        self.assertEqual(worksheet.values[13][0], "2026-11 | FEE NGRS - RECHARGEFEE (RP20/TRX)")
        self.assertFalse(any(str(value).strip() for row in worksheet.values[10:12] for value in row))
        self.assertTrue(worksheet.values[15][34].startswith('=IF(AG16="","",IF(AH16=0,"SESUAI"'))
        self.assertEqual(len(spreadsheet.protected_ranges), 31)
        self.assertEqual(november["editable_input_range_count"], 30)
        self.assertEqual(len(spreadsheet.conditional_formats), 2)
        self.assertEqual(sum(0 <= merge["startRowIndex"] < 10 for merge in spreadsheet.merges), 13)
        self.assertEqual(sum(12 <= merge["startRowIndex"] < 22 for merge in spreadsheet.merges), 11)

    def test_later_month_rewrite_removes_repeated_company_band(self):
        script = kestra_script_source()
        worksheet = FakeWorksheet()
        spreadsheet = FakeSpreadsheet(worksheet)
        client = FakeClient(spreadsheet)
        self.execute_script(script, synthetic_rows(), spreadsheet, client, self.make_environment())
        self.execute_script(
            script,
            synthetic_rows(("2026-11-01",)),
            spreadsheet,
            client,
            self.make_environment("2026-11-01", month_index=1, max_month_index=1),
        )

        worksheet.values[12][0] = "MMPP"
        worksheet.values[12][30] = "GMM"
        spreadsheet.merges.extend(({
            "sheetId": worksheet.id,
            "startRowIndex": 12,
            "endRowIndex": 13,
            "startColumnIndex": 0,
            "endColumnIndex": 29,
        }, {
            "sheetId": worksheet.id,
            "startRowIndex": 12,
            "endRowIndex": 13,
            "startColumnIndex": 30,
            "endColumnIndex": 59,
        }))

        result = self.execute_script(
            script,
            synthetic_rows(("2026-11-01",)),
            spreadsheet,
            client,
            self.make_environment("2026-11-01", month_index=1, max_month_index=1),
        )

        self.assertEqual(result["report_month"], "2026-11")
        self.assertEqual(worksheet.values[12][0], "")
        self.assertEqual(worksheet.values[12][30], "")
        self.assertEqual(worksheet.values[13][0], "2026-11 | FEE NGRS - RECHARGEFEE (RP20/TRX)")
        self.assertEqual(sum(12 <= merge["startRowIndex"] < 22 for merge in spreadsheet.merges), 11)
        self.assertEqual(len(spreadsheet.conditional_formats), 2)

    def test_legacy_manual_keterangan_blocks_rewrite(self):
        worksheet, spreadsheet = legacy_preview_workbook()
        worksheet.values[3][4] = "legacy manual note"
        client = FakeClient(spreadsheet)

        with self.assertRaisesRegex(RuntimeError, "legacy preview has manual input"):
            self.execute_script(
                kestra_script_source(),
                synthetic_rows(),
                spreadsheet,
                client,
                self.make_environment(),
            )

        self.assertEqual(spreadsheet.batch_requests, [])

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
        self.assertEqual(len(spreadsheet.protected_ranges), 31)
        self.assertFalse(any(
            item["description"].endswith("R05-11:C06-07")
            for item in spreadsheet.protected_ranges
        ))

    def test_synthetic_legacy_layout_is_cleared_before_new_month_block(self):
        worksheet, spreadsheet = legacy_preview_workbook()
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
        self.assertEqual(worksheet.values[0][30], "GMM")
        self.assertEqual(worksheet.values[1][0], "2026-10 | FEE NGRS - RECHARGEFEE (RP20/TRX)")
        self.assertEqual(len(worksheet.values), 10)
        self.assertTrue(any(
            request.get("updateCells", {}).get("range", {}).get("endRowIndex") == 10
            for request in spreadsheet.batch_requests
        ))
        self.assertFalse(any(
            merge["startRowIndex"] == 2 for merge in spreadsheet.merges
        ))

    def test_legacy_preview_with_manual_input_is_not_rewritten(self):
        worksheet, spreadsheet = legacy_preview_workbook()
        worksheet.values[3][2] = 123
        client = FakeClient(spreadsheet)

        with self.assertRaisesRegex(RuntimeError, "legacy preview has manual input"):
            self.execute_script(
                kestra_script_source(),
                synthetic_rows(),
                spreadsheet,
                client,
                self.make_environment(),
            )

        self.assertEqual(spreadsheet.batch_requests, [])

    def test_legacy_preview_with_next_month_data_is_not_shifted(self):
        worksheet, spreadsheet = legacy_preview_workbook()
        worksheet.values.extend([[
            "",
        ] * 47, ["next month content"] + [""] * 46])
        client = FakeClient(spreadsheet)

        with self.assertRaisesRegex(RuntimeError, "future month blocks contain data"):
            self.execute_script(
                kestra_script_source(),
                synthetic_rows(),
                spreadsheet,
                client,
                self.make_environment(),
            )

        self.assertEqual(spreadsheet.batch_requests, [])

    def test_legacy_next_month_data_outside_old_grid_is_not_shifted(self):
        worksheet, spreadsheet = legacy_preview_workbook()
        worksheet.values.extend([[""] * 47, [""] * 51])
        worksheet.values[11][50] = "next month content"
        client = FakeClient(spreadsheet)

        with self.assertRaisesRegex(RuntimeError, "future month blocks contain data"):
            self.execute_script(
                kestra_script_source(),
                synthetic_rows(),
                spreadsheet,
                client,
                self.make_environment(),
            )

        self.assertEqual(spreadsheet.batch_requests, [])

    def test_legacy_target_month_content_is_not_overwritten(self):
        worksheet, spreadsheet = legacy_preview_workbook()
        worksheet.values.extend([[""] * 47 for _ in range(12)])
        worksheet.values[21][0] = "new-stride target content"
        client = FakeClient(spreadsheet)

        with self.assertRaisesRegex(RuntimeError, "migration target month contains content"):
            self.execute_script(
                kestra_script_source(),
                synthetic_rows(months=("2026-11-01",)),
                spreadsheet,
                client,
                self.make_environment(
                    report_month="2026-11-01",
                    month_index=1,
                    max_month_index=1,
                ),
            )

        self.assertEqual(spreadsheet.batch_requests, [])

    def test_legacy_spacer_content_is_not_reformatted(self):
        worksheet, spreadsheet = legacy_preview_workbook()
        worksheet.values.extend([["spacer note"] + [""] * 46])
        client = FakeClient(spreadsheet)

        with self.assertRaisesRegex(RuntimeError, "legacy spacer or future month blocks"):
            self.execute_script(
                kestra_script_source(),
                synthetic_rows(),
                spreadsheet,
                client,
                self.make_environment(),
            )

        self.assertEqual(spreadsheet.batch_requests, [])

    def test_legacy_later_month_data_is_not_shifted(self):
        worksheet, spreadsheet = legacy_preview_workbook()
        worksheet.values.extend([[""] * 47 for _ in range(13)])
        worksheet.values[22][0] = "later month content"
        client = FakeClient(spreadsheet)

        with self.assertRaisesRegex(RuntimeError, "future month blocks contain data"):
            self.execute_script(
                kestra_script_source(),
                synthetic_rows(months=("2026-12-01",)),
                spreadsheet,
                client,
                self.make_environment(
                    report_month="2026-12-01",
                    month_index=2,
                    max_month_index=2,
                ),
            )

        self.assertEqual(spreadsheet.batch_requests, [])

    def test_legacy_preview_with_extra_columns_is_not_cleared(self):
        worksheet, spreadsheet = legacy_preview_workbook()
        worksheet.values[4].extend([""] * (51 - len(worksheet.values[4])))
        worksheet.values[4][50] = "unmanaged content"
        client = FakeClient(spreadsheet)

        with self.assertRaisesRegex(RuntimeError, "content outside its old layout"):
            self.execute_script(
                kestra_script_source(),
                synthetic_rows(),
                spreadsheet,
                client,
                self.make_environment(),
            )

        self.assertEqual(spreadsheet.batch_requests, [])

    def test_legacy_preview_with_columns_beyond_new_grid_is_not_cleared(self):
        worksheet, spreadsheet = legacy_preview_workbook()
        worksheet.col_count = 61
        worksheet.values[4].extend([""] * (61 - len(worksheet.values[4])))
        worksheet.values[4][60] = "unmanaged content"
        client = FakeClient(spreadsheet)

        with self.assertRaisesRegex(RuntimeError, "content outside its old layout"):
            self.execute_script(
                kestra_script_source(),
                synthetic_rows(months=("2026-11-01",)),
                spreadsheet,
                client,
                self.make_environment(
                    report_month="2026-11-01",
                    month_index=1,
                    max_month_index=1,
                ),
            )

        self.assertEqual(spreadsheet.batch_requests, [])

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
        self.assertEqual(len(input_adds), 15 * 21)
        self.assertGreater(parent_update, max(input_adds))
        self.assertEqual(worksheet.row_count, 20 * 12 + 11)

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
