import json
import re
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from finpay_pipeline.finpay_cluster_cell.cell_publication import (
    CellWorksheetTarget, _bounded_date_write_batches, _display_only_sheet_requests,
    _expected_mandiri_editable_inputs, _invoice_spacer_ranges, publish_cell_date_blocks,
)


class FakeSpreadsheet:
    def __init__(self, targets, rows_by_role):
        self.id = "test-sheet"
        self.targets = targets
        self.rows = {role: [list(row) for row in rows] for role, rows in rows_by_role.items()}
        self.protections = {role: [] for role in targets}
        self.metadata = []
        self.batches = []
        self.row_count = {role: 2000 for role in targets}
        self.column_count = {role: 32 for role in targets}
        self.merges = {role: [] for role in targets}
        self.grid_properties = {role: {} for role in targets}
        self.column_widths = {role: {} for role in targets}
        self.cell_formats = {role: {} for role in targets}
        self.metadata_fetches = 0
        self.grid_data_reads = 0
        self.unscoped_protection_reads = 0
        self.unscoped_protection_params = []
        self.range_scoped_protection_readback = False
        self.canonicalize_linkaja_sheet_reference = False
        self.next_protected_range_id = 1
        self.implicit_owner_emails = []

    def fetch_sheet_metadata(self, params=None):
        self.metadata_fetches += 1
        if params and params.get("includeGridData"):
            self.grid_data_reads += 1
        else:
            self.unscoped_protection_reads += 1
            self.unscoped_protection_params.append(dict(params or {}))
        sheets = []
        for role, target in self.targets.items():
            protected_ranges = list(self.protections[role])
            if params and params.get("includeGridData") and self.range_scoped_protection_readback:
                protected_ranges = [item for item in protected_ranges
                                    if item.get("description") != "FINPAY CELL REPORT V1:BANK INPUT"]
            sheet = {
                "properties": {
                    "sheetId": target.worksheet_id,
                    "title": target.title,
                    "gridProperties": {
                        "rowCount": self.row_count[role],
                        "columnCount": self.column_count[role],
                    },
                },
                "protectedRanges": protected_ranges,
                "merges": list(self.merges[role]),
            }
            if params and params.get("includeGridData"):
                ranges = params.get("ranges", [])
                if isinstance(ranges, str):
                    ranges = [ranges]
                data = []
                for a1_range in ranges:
                    match = re.fullmatch(r"'((?:[^']|'')*)'!([A-Z]+)(\d*)[: ]([A-Z]+)?(\d*)", a1_range)
                    if not match or match.group(1).replace("''", "'") != target.title:
                        continue
                    start_column = _column_index(match.group(2))
                    end_column = _column_index(match.group(4) or match.group(2)) + 1
                    start_row = int(match.group(3) or "1") - 1
                    if match.group(5):
                        end_row = int(match.group(5))
                    else:
                        end_row = max((index + 1 for index, row in enumerate(self.rows[role])
                                       if any(value not in ("", None) for value in row)), default=start_row)
                    row_data = []
                    for row_index in range(start_row, end_row):
                        source = self.rows[role][row_index] if row_index < len(self.rows[role]) else []
                        cells = []
                        for column in range(start_column, end_column):
                            value = source[column] if column < len(source) else ""
                            cell = {}
                            if value not in ("", None):
                                if isinstance(value, str):
                                    key = "formulaValue" if value.startswith("=") else "stringValue"
                                    cell["userEnteredValue"] = {key: value}
                                elif type(value) in (int, float):
                                    cell["userEnteredValue"] = {"numberValue": value}
                                else:
                                    cell["userEnteredValue"] = {"stringValue": str(value)}
                            entered_format = self.cell_formats[role].get((row_index, column), {})
                            if entered_format:
                                cell["userEnteredFormat"] = entered_format
                            cell["effectiveFormat"] = entered_format or {
                                "backgroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0}
                            }
                            cells.append(cell)
                        row_data.append({"values": cells})
                    data.append({"startRow": start_row, "startColumn": start_column,
                                 "rowData": row_data})
                sheet["data"] = data
            sheets.append(sheet)
        return {"spreadsheetId": self.id, "sheets": sheets,
                "developerMetadata": list(self.metadata)}

    def values_batch_get(self, ranges, params=None):
        result = []
        for a1_range in ranges:
            match = re.fullmatch(r"'((?:[^']|'')*)'!([A-Z]+)(\d*)[: ]([A-Z]+)?(\d*)", a1_range)
            if not match:
                raise AssertionError(f"unexpected range: {a1_range}")
            title = match.group(1).replace("''", "'")
            role = next(role for role, target in self.targets.items() if target.title == title)
            start_column = _column_index(match.group(2))
            end_column = _column_index(match.group(4) or match.group(2)) + 1
            start_row = int(match.group(3) or "1") - 1
            if match.group(5):
                end_row = int(match.group(5))
            else:
                end_row = max((index + 1 for index, row in enumerate(self.rows[role])
                               if any(value not in ("", None) for value in row)), default=0)
            values = []
            for row_index in range(start_row, end_row):
                row = self.rows[role][row_index] if row_index < len(self.rows[role]) else []
                values.append(row[start_column:end_column] if row else [])
            result.append({"range": a1_range, "values": values})
        return {"valueRanges": result}

    def batch_update(self, body):
        requests = body["requests"]
        self.batches.append(requests)
        for request in requests:
            operation, value = next(iter(request.items()))
            if operation == "appendDimension":
                role = self._role_for_id(value["sheetId"])
                dimension = value["dimension"]
                if dimension == "ROWS":
                    self.row_count[role] += value["length"]
                else:
                    self.column_count[role] += value["length"]
            elif operation in ("insertDimension", "deleteDimension"):
                span = value["range"]
                role = self._role_for_id(span["sheetId"])
                start, end = span["startIndex"], span["endIndex"]
                self._shift_protection_rows(
                    role, start, end, inserting=operation == "insertDimension",
                )
                if operation == "insertDimension":
                    self.rows[role][start:start] = [[""] * self.column_count[role] for _ in range(end - start)]
                    self.row_count[role] += end - start
                else:
                    del self.rows[role][start:end]
                    self.row_count[role] -= end - start
            elif operation == "updateCells":
                grid = value["range"]
                role = self._role_for_id(grid["sheetId"])
                start_row, start_col = grid["startRowIndex"], grid["startColumnIndex"]
                while len(self.rows[role]) < start_row + len(value["rows"]):
                    self.rows[role].append([""] * self.column_count[role])
                for row_offset, row_data in enumerate(value["rows"]):
                    target_row = self.rows[role][start_row + row_offset]
                    for column_offset, cell_data in enumerate(row_data.get("values", [])):
                        cell = cell_data.get("userEnteredValue")
                        column = start_col + column_offset
                        while len(target_row) <= column:
                            target_row.append("")
                        if cell is None or not cell:
                            target_row[column] = ""
                        else:
                            entered_value = next(iter(cell.values()))
                            if (self.canonicalize_linkaja_sheet_reference
                                    and "formulaValue" in cell):
                                entered_value = entered_value.replace("'LinkAja'!", "LinkAja!")
                            target_row[column] = entered_value
            elif operation == "addProtectedRange":
                role = self._role_for_id(value["protectedRange"]["range"]["sheetId"])
                used_ids = {item["protectedRangeId"] for items in self.protections.values()
                            for item in items if "protectedRangeId" in item}
                while self.next_protected_range_id in used_ids:
                    self.next_protected_range_id += 1
                protected = dict(value["protectedRange"])
                if self.implicit_owner_emails:
                    editors = protected.get("editors", {})
                    protected["editors"] = {
                        **editors,
                        "users": sorted(set(editors.get("users", []))
                                         | set(self.implicit_owner_emails)),
                    }
                self.protections[role].append({
                    **protected,
                    "protectedRangeId": self.next_protected_range_id,
                })
                self.next_protected_range_id += 1
            elif operation == "updateProtectedRange":
                protected_id = value["protectedRange"]["protectedRangeId"]
                role = next(role for role, items in self.protections.items()
                            if any(item.get("protectedRangeId") == protected_id for item in items))
                index = next(i for i, item in enumerate(self.protections[role])
                             if item.get("protectedRangeId") == protected_id)
                protected = dict(value["protectedRange"])
                if self.implicit_owner_emails:
                    editors = protected.get("editors", {})
                    protected["editors"] = {
                        **editors,
                        "users": sorted(set(editors.get("users", []))
                                         | set(self.implicit_owner_emails)),
                    }
                self.protections[role][index] = {
                    **self.protections[role][index], **protected,
                    "protectedRangeId": protected_id,
                }
            elif operation == "deleteProtectedRange":
                protected_id = value["protectedRangeId"]
                for role in self.protections:
                    self.protections[role] = [item for item in self.protections[role]
                                              if item["protectedRangeId"] != protected_id]
            elif operation == "deleteDeveloperMetadata":
                metadata_id = value["dataFilter"]["developerMetadataLookup"]["metadataId"]
                self.metadata = [item for item in self.metadata if item["metadataId"] != metadata_id]
            elif operation == "updateSheetProperties":
                role = self._role_for_id(value["properties"]["sheetId"])
                self.grid_properties[role].update(value["properties"].get("gridProperties", {}))
            elif operation == "updateDimensionProperties":
                dimension = value["range"]["dimension"]
                if dimension == "COLUMNS":
                    role = self._role_for_id(value["range"]["sheetId"])
                    self.column_widths[role][value["range"]["startIndex"]] = value["properties"]["pixelSize"]
            elif operation == "mergeCells":
                role = self._role_for_id(value["range"]["sheetId"])
                self.merges[role].append(dict(value["range"]))
            elif operation == "unmergeCells":
                role = self._role_for_id(value["range"]["sheetId"])
                self.merges[role] = [item for item in self.merges[role]
                                     if item != value["range"]]
            elif operation == "repeatCell":
                area = value["range"]
                role = self._role_for_id(area["sheetId"])
                background = value.get("cell", {}).get("userEnteredFormat", {}).get("backgroundColor")
                if background is not None:
                    for row in range(area.get("startRowIndex", 0), area.get("endRowIndex", len(self.rows[role]))):
                        for column in range(area.get("startColumnIndex", 0),
                                            area.get("endColumnIndex", self.column_count[role])):
                            self.cell_formats[role][(row, column)] = {"backgroundColor": background}
            elif operation in ("updateBorders", "autoResizeDimensions", "setBasicFilter"):
                continue
            else:
                raise AssertionError(f"unexpected batch request: {operation}")
        return {"replies": [{} for _ in requests]}

    def _role_for_id(self, sheet_id):
        return next(role for role, target in self.targets.items() if target.worksheet_id == sheet_id)

    def _shift_protection_rows(self, role, start, end, *, inserting):
        amount = end - start

        def shift(area, drop_deleted):
            if area.get("sheetId") != self.targets[role].worksheet_id:
                return area
            row_start, row_end = area.get("startRowIndex"), area.get("endRowIndex")
            if type(row_start) is not int or type(row_end) is not int:
                return area
            area = dict(area)
            if inserting:
                if row_start >= start:
                    area["startRowIndex"] = row_start + amount
                    area["endRowIndex"] = row_end + amount
                elif row_end > start:
                    area["endRowIndex"] = row_end + amount
                return area
            if row_start >= end:
                area["startRowIndex"] = row_start - amount
                area["endRowIndex"] = row_end - amount
            elif row_end > start:
                if row_start >= start and row_end <= end:
                    if drop_deleted:
                        return None
                    area["startRowIndex"] = start
                    area["endRowIndex"] = start + max(1, row_end - row_start)
                elif row_start < start and row_end > end:
                    area["endRowIndex"] = row_end - amount
                elif row_start < start:
                    area["endRowIndex"] = start
                else:
                    area["startRowIndex"] = start
                    area["endRowIndex"] = row_end - amount
            return area

        for item in self.protections[role]:
            item["range"] = shift(item.get("range", {}), False)
            item["unprotectedRanges"] = [
                shifted for area in item.get("unprotectedRanges", [])
                if (shifted := shift(area, True)) is not None
            ]


def _column_index(letters):
    value = 0
    for letter in letters:
        value = value * 26 + ord(letter) - 64
    return value - 1


def _target(role, sheet_id, title):
    return CellWorksheetTarget(role, "test-sheet", sheet_id, title,
                               "writer@example.test", ("viewer@example.test",))


def _matrix(role, dates, rows_per_date):
    header_rows = {"summary": 3, "invoice": 2}.get(role, 1)
    width = {"summary": 6, "invoice": 4}.get(role, 3)
    values = [[""] * width for _ in range(header_rows)]
    if role == "summary":
        values[0][:3] = ["REPORT DATE", "SECTION", "KETERANGAN"]
    else:
        values[0][0] = "REPORT DATE"
    date_ranges = []
    for day in dates:
        if role == "invoice" and date_ranges:
            values.extend([[""] * width for _ in range(2)])
        start = len(values) + 1
        for row_index in range(rows_per_date[day]):
            if role == "summary":
                values.append([day, "DETAIL", f"row-{row_index}", 10, 2,
                               f"=F{len(values)}+D{len(values) + 1}-E{len(values) + 1}"])
            else:
                values.append([day, f"row-{row_index}", 10, 2][:width])
        if rows_per_date[day]:
            date_ranges.append({"report_date": day, "start_row": start,
                                "end_row": len(values)})
    headers = values[:header_rows] if role in ("summary", "invoice") else values[0]
    return {"values": values, "date_ranges": date_ranges, "headers": headers}


def _per_cell_summary_matrix(dates):
    width = 11
    values = [
        ["REPORT DATE", "SECTION", "KETERANGAN", "C1 | CELL 412111", "", "", "",
         "C2 | CELL 412112", "", "", ""],
        ["", "", "", "DEBET", "KREDIT", "SALDO", "", "DEBET", "KREDIT", "SALDO", ""],
        ["OPENING", "CASH", "Opening balance", 0, 0, 0, "", 0, 0, 0, ""],
    ]
    row_keys = ["TITLE", "HEADERS", "OPENING"]
    date_ranges = []
    for day in dates:
        start_row = len(values) + 1
        values.extend([
            [day, "CASH", "MANDIRI", "=IFERROR(SUM(1,2),0)", 0, 0, "",
             "=IFERROR(SUM(1,2),0)", 0, 0, ""],
            [day, "CASH", "TRANSFER MASUK DARI FINPAY", 0, 1, 0, "", 0, 1, 0, ""],
        ])
        row_keys.extend(["CASH:cash:MANDIRI", "CASH:cash:TRANSFER MASUK DARI FINPAY"])
        date_ranges.append({"report_date": day, "start_row": start_row, "end_row": len(values)})
    matrix = {
        "values": values,
        "row_keys": row_keys,
        "date_ranges": date_ranges,
        "blocks": [
            {"cell_code": "412111", "start_column": 4, "end_column": 7},
            {"cell_code": "412112", "start_column": 8, "end_column": 11},
        ],
        "layout_version": 5,
        "style_contract": {
            "role": "summary", "widths": [100] * width,
            "frozen_rows": 2, "frozen_columns": 3, "merges": [],
        },
    }
    matrix["editable_inputs"] = _expected_mandiri_editable_inputs(matrix)
    return matrix


def _detail_history_matrix(report_date, later_date):
    headers = ["REPORT DATE", "CELL", "NO", "TRANSACTION DATE", "TRANSACTION ID",
               "BASE ID", "TRANSACTION", "KREDIT", "DEBET", "SALDO AWAL",
               "SALDO AKHIR", "NOMOR RS", "REMARKS", "REASON"]

    def row(day, label):
        return [day, label, 1, *([""] * (len(headers) - 3))]

    values = [headers, row(report_date, "replacement-0"), row(report_date, "replacement-1"),
              row(later_date, "later")]
    return {"values": values, "rows": values, "headers": headers}


class StatelessCellDateWriterTests(unittest.TestCase):
    def setUp(self):
        self.targets = {
            "summary": _target("summary", 11, "Summary"),
            "invoice": _target("invoice", 12, "Invoice"),
            "unusual": _target("unusual", 13, "Unusual"),
            "reversal": _target("reversal", 14, "Reversal"),
        }

    def test_rewrites_only_matching_date_blocks_and_batches_roles(self):
        old = "2026-11-13"
        day = "2026-11-14"
        matrices = {
            "summary": _matrix("summary", [old, day], {old: 2, day: 2}),
            "invoice": _matrix("invoice", [old, day], {old: 1, day: 2}),
            "unusual": _matrix("unusual", [old, day], {old: 1, day: 2}),
            "reversal": _matrix("reversal", [old], {old: 1}),
        }
        initial = {
            "summary": matrices["summary"]["values"][:5] + [[day, "DETAIL", "old", 1, 0, 1]],
            "invoice": matrices["invoice"]["values"][:4] + [[day, "old", 1, 0]],
            "unusual": matrices["unusual"]["values"][:2] + [[day, "old", 1]],
            "reversal": matrices["reversal"]["values"],
        }
        spreadsheet = FakeSpreadsheet(self.targets, initial)
        result = publish_cell_date_blocks(spreadsheet, self.targets, matrices, day)

        self.assertEqual(result["report_date"], day)
        self.assertEqual(result["roles"], list(self.targets))
        self.assertEqual(len(spreadsheet.batches), 1)
        self.assertEqual(
            {row[2] for row in spreadsheet.rows["summary"] if len(row) > 2 and row[0] == day},
            {"row-0", "row-1"},
        )
        self.assertEqual(sum(row[0] == old for row in spreadsheet.rows["summary"]), 2)
        self.assertEqual(sum(row[0] == day for row in spreadsheet.rows["invoice"]), 2)
        self.assertEqual(sum(row[0] == day for row in spreadsheet.rows["unusual"]), 2)
        self.assertEqual(sum(row[0] == day for row in spreadsheet.rows["reversal"]), 0)
        self.assertTrue(all(
            any(item.get("description") == "FINPAY CELL REPORT V1:COMPUTED"
                and not item.get("unprotectedRanges") for item in spreadsheet.protections[role])
            for role in self.targets
        ))

    def test_summary_protection_tracks_only_cell_mandiri_debet_inputs(self):
        old, day = "2026-11-13", "2026-11-14"
        targets = {
            "summary": SimpleNamespace(
                role="summary", spreadsheet_id="test-sheet", worksheet_id=11, title="Summary",
                writer_email="writer@example.test", finance_emails=("viewer@example.test",),
            ),
            "invoice": _target("invoice", 12, "Invoice"),
            "unusual": _target("unusual", 13, "Unusual"),
            "reversal": _target("reversal", 14, "Reversal"),
        }
        summary = _per_cell_summary_matrix([old, day])
        matrices = {"summary": summary}
        for role in ("invoice", "unusual", "reversal"):
            matrices[role] = _matrix(role, [old, day], {old: 1, day: 1})
        spreadsheet = FakeSpreadsheet(targets, {
            role: [row[:] for row in matrix["values"]]
            for role, matrix in matrices.items()
        })
        spreadsheet.implicit_owner_emails = ["owner@example.test"]
        spreadsheet.protections["summary"] = [
            {
                "protectedRangeId": 102,
                "description": "FINPAY CELL REPORT V1:BANK INPUT",
                "range": {"sheetId": 11, "startRowIndex": 3, "endRowIndex": 4,
                          "startColumnIndex": 3, "endColumnIndex": 4},
                "warningOnly": False,
                "editors": {"users": ["writer@example.test", "viewer@example.test"]},
            },
            {
                "protectedRangeId": 106,
                "description": "FINPAY CELL REPORT V1:BANK INPUT",
                "range": {"sheetId": 11, "startRowIndex": 3, "endRowIndex": 4,
                          "startColumnIndex": 7, "endColumnIndex": 8},
                "warningOnly": False,
                "editors": {"users": ["writer@example.test", "viewer@example.test"]},
            },
            {
                "protectedRangeId": 103,
                "description": "FinPay protected summary sheet",
                "range": {"sheetId": 11},
                "unprotectedRanges": [
                    {"sheetId": 11, "startRowIndex": 3, "endRowIndex": 4,
                     "startColumnIndex": 3, "endColumnIndex": 4},
                    {"sheetId": 11, "startRowIndex": 3, "endRowIndex": 4,
                     "startColumnIndex": 7, "endColumnIndex": 8},
                ],
                "warningOnly": False,
                "editors": {"users": ["writer@example.test"]},
            },
            {
                "protectedRangeId": 104,
                "description": "FinPay protected MANDIRI input row 4",
                "range": {"sheetId": 11, "startRowIndex": 3, "endRowIndex": 4,
                          "startColumnIndex": 3, "endColumnIndex": 4},
                "warningOnly": False,
                "editors": {"users": ["writer@example.test", "viewer@example.test"]},
            },
            {
                "protectedRangeId": 105,
                "description": "User-managed note protection",
                "range": {"sheetId": 11, "startRowIndex": 0, "endRowIndex": 1,
                          "startColumnIndex": 1, "endColumnIndex": 2},
                "warningOnly": False,
                "editors": {"users": ["writer@example.test"]},
            },
            {
                "protectedRangeId": 107,
                "description": "FinPay protected MANDIRI input row 6",
                "range": {"sheetId": 11, "startRowIndex": 5, "endRowIndex": 6,
                          "startColumnIndex": 3, "endColumnIndex": 4},
                "warningOnly": False,
                "editors": {"users": ["writer@example.test", "viewer@example.test"]},
            },
        ]
        spreadsheet.next_protected_range_id = 108
        metadata = spreadsheet.fetch_sheet_metadata()
        metadata["implicitOwnerEmails"] = []

        publish_cell_date_blocks(spreadsheet, targets, matrices, day, metadata=metadata)

        expected = {
            (3, 4, 3, 4), (3, 4, 7, 8),
            (5, 6, 3, 4), (5, 6, 7, 8),
        }
        protected = spreadsheet.protections["summary"]
        computed = [item for item in protected
                    if item.get("description") == "FINPAY CELL REPORT V1:COMPUTED"]
        inputs = [item for item in protected
                  if item.get("description") == "FINPAY CELL REPORT V1:BANK INPUT"]
        def grid_signatures(items):
            return {
                (item.get("startRowIndex", 0), item.get("endRowIndex"),
                 item.get("startColumnIndex", 0), item.get("endColumnIndex"))
                for item in items
            }

        self.assertEqual(len(computed), 1)
        self.assertEqual(computed[0].get("protectedRangeId"), 103)
        self.assertEqual(grid_signatures(computed[0].get("unprotectedRanges", [])), expected)
        self.assertEqual(grid_signatures([item.get("range", {}) for item in inputs]), expected)
        self.assertTrue(all(
            set(item.get("editors", {}).get("users", [])) - {"owner@example.test"}
            == {"writer@example.test", "viewer@example.test"}
            for item in inputs
        ))
        self.assertTrue(any(item.get("description") == "User-managed note protection"
                            for item in protected))
        self.assertTrue(any(item.get("protectedRangeId") == 104
                            and item.get("description") == "FinPay protected MANDIRI input row 4"
                            for item in protected))
        self.assertFalse(any(item.get("description") == "FinPay protected MANDIRI input row 6"
                             or item.get("description") == "FinPay protected summary sheet"
                             for item in protected))
        self.assertTrue(any("updateProtectedRange" in request
                            and request["updateProtectedRange"]["protectedRange"]["protectedRangeId"] == 103
                            for request in spreadsheet.batches[0]))
        self.assertTrue({102, 106} <= {item.get("protectedRangeId") for item in protected})

        old_target_ids = {
            item["protectedRangeId"] for item in protected
            if item.get("description") == "FINPAY CELL REPORT V1:BANK INPUT"
            and item.get("range", {}).get("startRowIndex") == 5
        }
        old_date_ids = {102, 106}
        spreadsheet.batches.clear()
        publish_cell_date_blocks(spreadsheet, targets, matrices, day)

        protected = spreadsheet.protections["summary"]
        new_target_ids = {
            item["protectedRangeId"] for item in protected
            if item.get("description") == "FINPAY CELL REPORT V1:BANK INPUT"
            and item.get("range", {}).get("startRowIndex") == 5
        }
        self.assertEqual(len(new_target_ids), 2)
        self.assertTrue(old_date_ids <= {item.get("protectedRangeId") for item in protected})
        self.assertTrue(old_target_ids.isdisjoint(new_target_ids))
        second_batch = spreadsheet.batches[0]
        deleted_ids = {request["deleteProtectedRange"]["protectedRangeId"]
                       for request in second_batch if "deleteProtectedRange" in request}
        self.assertEqual(deleted_ids, old_target_ids)
        self.assertFalse(any("updateProtectedRange" in request for request in second_batch))

    def test_new_date_adds_only_target_date_protections(self):
        old, day = "2026-11-13", "2026-11-14"
        summary = _per_cell_summary_matrix([old, day])
        matrices = {"summary": summary}
        for role in ("invoice", "unusual", "reversal"):
            matrices[role] = _matrix(role, [old, day], {old: 1, day: 1})
        initial = {
            "summary": [row[:] for row in summary["values"][:5]],
            "invoice": [row[:] for row in matrices["invoice"]["values"][:3]],
            "unusual": [row[:] for row in matrices["unusual"]["values"][:2]],
            "reversal": [row[:] for row in matrices["reversal"]["values"][:2]],
        }
        spreadsheet = FakeSpreadsheet(self.targets, initial)
        historical_ranges = [
            {"sheetId": 11, "startRowIndex": 3, "endRowIndex": 4,
             "startColumnIndex": column, "endColumnIndex": column + 1}
            for column in (3, 7)
        ]
        spreadsheet.protections["summary"] = [
            {"protectedRangeId": 201, "description": "FINPAY CELL REPORT V1:COMPUTED",
             "range": {"sheetId": 11}, "unprotectedRanges": historical_ranges,
             "warningOnly": False, "editors": {"users": ["writer@example.test"]}},
            *[{
                "protectedRangeId": 202 + index,
                "description": "FINPAY CELL REPORT V1:BANK INPUT",
                "range": area, "warningOnly": False,
                "editors": {"users": ["writer@example.test", "viewer@example.test"]},
            } for index, area in enumerate(historical_ranges)],
        ]
        spreadsheet.next_protected_range_id = 204

        publish_cell_date_blocks(spreadsheet, self.targets, matrices, day)

        summary_protections = spreadsheet.protections["summary"]
        historical_ids = {202, 203}
        self.assertTrue(historical_ids <= {
            item.get("protectedRangeId") for item in summary_protections
        })
        self.assertEqual(sum(
            item.get("description") == "FINPAY CELL REPORT V1:BANK INPUT"
            for item in summary_protections
        ), 4)
        requests = spreadsheet.batches[0]
        deleted_ids = {request["deleteProtectedRange"]["protectedRangeId"]
                       for request in requests if "deleteProtectedRange" in request}
        self.assertTrue(historical_ids.isdisjoint(deleted_ids))
        self.assertEqual(sum("addProtectedRange" in request for request in requests), 5)

    def test_new_date_preserves_legacy_only_historical_inputs(self):
        old, day = "2026-11-13", "2026-11-14"
        summary = _per_cell_summary_matrix([old, day])
        matrices = {"summary": summary}
        for role in ("invoice", "unusual", "reversal"):
            matrices[role] = _matrix(role, [old, day], {old: 1, day: 1})
        initial = {
            role: [row[:] for row in matrix["values"] if row[0] != day]
            for role, matrix in matrices.items()
        }
        spreadsheet = FakeSpreadsheet(self.targets, initial)
        historical_inputs = [
            {"sheetId": 11, "startRowIndex": 3, "endRowIndex": 4,
             "startColumnIndex": column, "endColumnIndex": column + 1}
            for column in (3, 7)
        ]
        spreadsheet.protections["summary"] = [
            {"protectedRangeId": 801, "description": "FINPAY CELL REPORT V1:COMPUTED",
             "range": {"sheetId": 11}, "unprotectedRanges": historical_inputs,
             "warningOnly": False, "editors": {"users": ["writer@example.test"]}},
            *[{
                "protectedRangeId": 802 + index,
                "description": "FinPay protected MANDIRI input row 4",
                "range": area,
                "warningOnly": False,
                "editors": {"users": ["writer@example.test", "viewer@example.test"]},
            } for index, area in enumerate(historical_inputs)],
        ]
        spreadsheet.next_protected_range_id = 804

        publish_cell_date_blocks(spreadsheet, self.targets, matrices, day)

        protected = spreadsheet.protections["summary"]
        legacy_ids = {item.get("protectedRangeId") for item in protected
                      if item.get("description", "").startswith(
                          "FinPay protected MANDIRI input row ")}
        self.assertEqual(legacy_ids, {802, 803})
        legacy_ranges = {
            (item["range"]["startRowIndex"], item["range"]["startColumnIndex"])
            for item in protected if item.get("protectedRangeId") in legacy_ids
        }
        self.assertEqual(legacy_ranges, {(3, 3), (3, 7)})
        target_ranges = {
            (item["range"]["startRowIndex"], item["range"]["startColumnIndex"])
            for item in protected
            if item.get("description") == "FINPAY CELL REPORT V1:BANK INPUT"
        }
        self.assertEqual(target_ranges, {(5, 3), (5, 7)})
        deleted_ids = {request["deleteProtectedRange"]["protectedRangeId"]
                       for request in spreadsheet.batches[0]
                       if "deleteProtectedRange" in request}
        self.assertTrue(legacy_ids.isdisjoint(deleted_ids))

    def test_oversized_managed_batch_fails_before_row_mutation(self):
        day = "2026-11-14"
        matrices = {role: _matrix(role, [day], {day: 1}) for role in self.targets}
        matrices["summary"] = _per_cell_summary_matrix([day])
        initial = {role: [row[:] for row in matrix["values"]]
                   for role, matrix in matrices.items()}
        initial["summary"].append([day, "DETAIL", "old-extra-row", 0, 0, 0, "", 0, 0, 0, ""])
        spreadsheet = FakeSpreadsheet(self.targets, initial)
        original_rows = {role: [row[:] for row in rows]
                         for role, rows in spreadsheet.rows.items()}
        managed_requests = [
            {"deleteProtectedRange": {"protectedRangeId": 1000 + index}}
            for index in range(100)
        ]
        max_bytes = 5000
        request_sizes = [len(json.dumps({"requests": [request]}).encode("utf-8"))
                         for request in managed_requests]
        self.assertLessEqual(max(request_sizes), max_bytes)
        self.assertGreater(
            len(json.dumps({"requests": managed_requests}).encode("utf-8")), max_bytes,
        )

        with patch("finpay_pipeline.finpay_cluster_cell.cell_publication.MAX_REQUEST_BYTES", max_bytes), \
                patch("finpay_pipeline.finpay_cluster_cell.cell_publication._managed_sheet_protection_requests",
                      side_effect=lambda target, *args, **kwargs:
                      managed_requests if target.role == "summary" else []), \
                patch("finpay_pipeline.finpay_cluster_cell.cell_publication._cell_layout_requests",
                      return_value=([], [])), \
                patch("finpay_pipeline.finpay_cluster_cell.cell_publication.matrix_write_requests",
                      return_value=[]), \
                patch("finpay_pipeline.finpay_cluster_cell.cell_publication_v2._date_format_requests",
                      return_value=[]):
            with self.assertRaisesRegex(ValueError, "date-block write batches exceed") as raised:
                publish_cell_date_blocks(spreadsheet, self.targets, matrices, day)

        self.assertFalse(raised.exception.write_attempted)
        self.assertEqual(spreadsheet.batches, [])
        self.assertEqual(spreadsheet.rows, original_rows)

    def test_missing_historical_protection_fails_before_any_write(self):
        old, day = "2026-11-13", "2026-11-14"
        summary = _per_cell_summary_matrix([old, day])
        matrices = {"summary": summary}
        for role in ("invoice", "unusual", "reversal"):
            matrices[role] = _matrix(role, [old, day], {old: 1, day: 1})
        spreadsheet = FakeSpreadsheet(self.targets, {
            role: [row[:] for row in matrix["values"]]
            for role, matrix in matrices.items()
        })
        expected_inputs = [
            {"sheetId": 11, "startRowIndex": row, "endRowIndex": row + 1,
             "startColumnIndex": column, "endColumnIndex": column + 1}
            for row in (3, 5) for column in (3, 7)
        ]
        spreadsheet.protections["summary"] = [{
            "protectedRangeId": 401,
            "description": "FINPAY CELL REPORT V1:COMPUTED",
            "range": {"sheetId": 11},
            "unprotectedRanges": expected_inputs,
            "warningOnly": False,
            "editors": {"users": ["writer@example.test"]},
        }]
        spreadsheet.protections["summary"].extend({
            "protectedRangeId": 402 + index,
            "description": "FINPAY CELL REPORT V1:BANK INPUT",
            "range": area,
            "warningOnly": False,
            "editors": {"users": ["writer@example.test", "viewer@example.test"]},
        } for index, area in enumerate(expected_inputs[2:]))

        with self.assertRaisesRegex(ValueError, "managed protection request preparation failed"):
            publish_cell_date_blocks(spreadsheet, self.targets, matrices, day)

        self.assertEqual(spreadsheet.batches, [])

    def test_stale_metadata_cannot_authorize_a_write(self):
        old, day = "2026-11-13", "2026-11-14"
        summary = _per_cell_summary_matrix([old, day])
        matrices = {"summary": summary}
        for role in ("invoice", "unusual", "reversal"):
            matrices[role] = _matrix(role, [old, day], {old: 1, day: 1})
        spreadsheet = FakeSpreadsheet(self.targets, {
            role: [row[:] for row in matrix["values"]]
            for role, matrix in matrices.items()
        })
        expected_inputs = [
            {"sheetId": 11, "startRowIndex": row, "endRowIndex": row + 1,
             "startColumnIndex": column, "endColumnIndex": column + 1}
            for row in (3, 5) for column in (3, 7)
        ]
        spreadsheet.protections["summary"] = [
            {"protectedRangeId": 501, "description": "FINPAY CELL REPORT V1:COMPUTED",
             "range": {"sheetId": 11}, "unprotectedRanges": expected_inputs,
             "warningOnly": False, "editors": {"users": ["writer@example.test"]}},
            *[{
                "protectedRangeId": 502 + index,
                "description": "FINPAY CELL REPORT V1:BANK INPUT",
                "range": area, "warningOnly": False,
                "editors": {"users": ["writer@example.test", "viewer@example.test"]},
            } for index, area in enumerate(expected_inputs)],
        ]
        stale_metadata = spreadsheet.fetch_sheet_metadata()
        stale_metadata["implicitOwnerEmails"] = []
        spreadsheet.protections["summary"] = [
            item for item in spreadsheet.protections["summary"]
            if item.get("protectedRangeId") != 502
        ]
        reads_before_publish = spreadsheet.metadata_fetches

        with self.assertRaisesRegex(ValueError, "managed protection request preparation failed") as raised:
            publish_cell_date_blocks(
                spreadsheet, self.targets, matrices, day, metadata=stale_metadata,
            )

        self.assertFalse(raised.exception.write_attempted)
        self.assertEqual(spreadsheet.metadata_fetches, reads_before_publish + 1)
        self.assertEqual(spreadsheet.batches, [])

    def test_duplicate_parent_protections_fail_before_any_write(self):
        day = "2026-11-14"
        summary = _per_cell_summary_matrix([day])
        matrices = {"summary": summary}
        for role in ("invoice", "unusual", "reversal"):
            matrices[role] = _matrix(role, [day], {day: 1})
        parent_cases = {
            "duplicate managed": [
                {"protectedRangeId": 601, "description": "FINPAY CELL REPORT V1:COMPUTED",
                 "range": {"sheetId": 11}, "warningOnly": False,
                 "editors": {"users": ["writer@example.test"]}},
                {"protectedRangeId": 602, "description": "FINPAY CELL REPORT V1:COMPUTED",
                 "range": {"sheetId": 11, "startRowIndex": 0, "endRowIndex": 10},
                 "warningOnly": True, "editors": {"users": ["other@example.test"]}},
            ],
            "duplicate legacy": [
                {"protectedRangeId": 603, "description": "FinPay protected summary sheet",
                 "range": {"sheetId": 11}, "warningOnly": False,
                 "editors": {"users": ["writer@example.test"]}},
                {"protectedRangeId": 604, "description": "FinPay protected summary sheet",
                 "range": {"sheetId": 11}, "warningOnly": False,
                 "editors": {"users": ["other@example.test"]}},
            ],
            "mixed managed and legacy": [
                {"protectedRangeId": 605, "description": "FINPAY CELL REPORT V1:COMPUTED",
                 "range": {"sheetId": 11}, "warningOnly": False,
                 "editors": {"users": ["writer@example.test"]}},
                {"protectedRangeId": 606, "description": "FinPay protected summary sheet",
                 "range": {"sheetId": 11}, "warningOnly": False,
                 "editors": {"users": ["writer@example.test"]}},
            ],
        }

        for label, parents in parent_cases.items():
            with self.subTest(label=label):
                spreadsheet = FakeSpreadsheet(self.targets, {
                    role: [row[:] for row in matrix["values"]]
                    for role, matrix in matrices.items()
                })
                spreadsheet.protections["summary"] = parents
                with self.assertRaisesRegex(
                    ValueError, "managed protection request preparation failed",
                ):
                    publish_cell_date_blocks(spreadsheet, self.targets, matrices, day)
                self.assertEqual(spreadsheet.batches, [])

    def test_legacy_display_only_path_keeps_duplicate_parent_cleanup(self):
        target = self.targets["summary"]
        metadata = {
            "properties": {
                "sheetId": target.worksheet_id,
                "gridProperties": {"rowCount": 2000, "columnCount": 32},
            },
            "protectedRanges": [
                {"protectedRangeId": 701,
                 "description": "FINPAY CELL REPORT V1:COMPUTED",
                 "range": {"sheetId": target.worksheet_id}, "warningOnly": False,
                 "editors": {"users": ["writer@example.test"]}},
                {"protectedRangeId": 702,
                 "description": "FINPAY CELL REPORT V1:COMPUTED",
                 "range": {"sheetId": target.worksheet_id}, "warningOnly": False,
                 "editors": {"users": ["other@example.test"]}},
                {"protectedRangeId": 703,
                 "description": "FinPay protected summary sheet",
                 "range": {"sheetId": target.worksheet_id}, "warningOnly": False,
                 "editors": {"users": ["writer@example.test"]}},
            ],
        }

        requests = _display_only_sheet_requests(target, metadata, False)

        deleted_ids = {request["deleteProtectedRange"]["protectedRangeId"]
                       for request in requests if "deleteProtectedRange" in request}
        self.assertEqual(deleted_ids, {702, 703})
        self.assertTrue(any(
            request.get("updateProtectedRange", {}).get("protectedRange", {}).get(
                "protectedRangeId",
            ) == 701
            for request in requests
        ))
        self.assertFalse(any("addProtectedRange" in request for request in requests))

    def test_rerun_row_resize_preserves_other_date_protection_ids(self):
        old, day, later = "2026-11-13", "2026-11-14", "2026-11-15"
        summary = _per_cell_summary_matrix([old, day, later])
        matrices = {"summary": summary}
        for role in ("invoice", "unusual", "reversal"):
            matrices[role] = _matrix(role, [old, day, later], {
                old: 1, day: 1, later: 1,
            })
        initial = {role: [row[:] for row in matrix["values"]]
                   for role, matrix in matrices.items()}
        initial["summary"].insert(
            7, [day, "DETAIL", "extra-old-row", 0, 0, 0, "", 0, 0, 0, ""],
        )
        spreadsheet = FakeSpreadsheet(self.targets, initial)
        history = [(3, 201), (8, 205)]
        old_inputs = []
        for row_index, first_id in history:
            for offset, column in enumerate((3, 7)):
                protection_id = first_id + offset
                old_inputs.append(protection_id)
                spreadsheet.protections["summary"].append({
                    "protectedRangeId": protection_id,
                    "description": "FINPAY CELL REPORT V1:BANK INPUT",
                    "range": {"sheetId": 11, "startRowIndex": row_index,
                              "endRowIndex": row_index + 1,
                              "startColumnIndex": column, "endColumnIndex": column + 1},
                    "warningOnly": False,
                    "editors": {"users": ["writer@example.test", "viewer@example.test"]},
                })
        day_ids = [203, 204]
        spreadsheet.protections["summary"].insert(0, {
            "protectedRangeId": 200,
            "description": "FINPAY CELL REPORT V1:COMPUTED",
            "range": {"sheetId": 11},
            "unprotectedRanges": [
                {"sheetId": 11, "startRowIndex": row_index, "endRowIndex": row_index + 1,
                 "startColumnIndex": column, "endColumnIndex": column + 1}
                for row_index in (3, 5, 8) for column in (3, 7)
            ],
            "warningOnly": False,
            "editors": {"users": ["writer@example.test"]},
        })
        for offset, column in enumerate((3, 7)):
            spreadsheet.protections["summary"].append({
                "protectedRangeId": day_ids[offset],
                "description": "FINPAY CELL REPORT V1:BANK INPUT",
                "range": {"sheetId": 11, "startRowIndex": 5, "endRowIndex": 6,
                          "startColumnIndex": column, "endColumnIndex": column + 1},
                "warningOnly": False,
                "editors": {"users": ["writer@example.test", "viewer@example.test"]},
            })
        spreadsheet.next_protected_range_id = 206

        publish_cell_date_blocks(spreadsheet, self.targets, matrices, day)

        protections = spreadsheet.protections["summary"]
        retained_ids = {item.get("protectedRangeId") for item in protections}
        self.assertTrue(set(old_inputs) <= retained_ids)
        self.assertTrue(set(day_ids).isdisjoint(retained_ids))
        self.assertEqual(
            {item["range"]["startRowIndex"] for item in protections
             if item.get("protectedRangeId") in {205, 206}},
            {7},
        )
        requests = spreadsheet.batches[0]
        deleted_ids = {request["deleteProtectedRange"]["protectedRangeId"]
                       for request in requests if "deleteProtectedRange" in request}
        self.assertEqual(deleted_ids, set(day_ids))

    def test_protection_verification_uses_unscoped_metadata_readback(self):
        old, day = "2026-11-13", "2026-11-14"
        summary = _per_cell_summary_matrix([old, day])
        matrices = {"summary": summary}
        for role in ("invoice", "unusual", "reversal"):
            matrices[role] = _matrix(role, [old, day], {old: 1, day: 1})
        spreadsheet = FakeSpreadsheet(self.targets, {
            role: [row[:] for row in matrix["values"]]
            for role, matrix in matrices.items()
        })
        expected_inputs = [
            {"sheetId": 11, "startRowIndex": row, "endRowIndex": row + 1,
             "startColumnIndex": column, "endColumnIndex": column + 1}
            for row in (3, 5) for column in (3, 7)
        ]
        spreadsheet.protections["summary"] = [
            {"protectedRangeId": 301, "description": "FINPAY CELL REPORT V1:COMPUTED",
             "range": {"sheetId": 11}, "unprotectedRanges": expected_inputs,
             "warningOnly": False, "editors": {"users": ["writer@example.test"]}},
            *[{
                "protectedRangeId": 302 + index,
                "description": "FINPAY CELL REPORT V1:BANK INPUT",
                "range": area, "warningOnly": False,
                "editors": {"users": ["writer@example.test", "viewer@example.test"]},
            } for index, area in enumerate(expected_inputs)],
        ]
        spreadsheet.next_protected_range_id = 306
        spreadsheet.range_scoped_protection_readback = True
        metadata = spreadsheet.fetch_sheet_metadata()
        spreadsheet.unscoped_protection_reads = 0
        spreadsheet.unscoped_protection_params = []

        publish_cell_date_blocks(spreadsheet, self.targets, matrices, day, metadata=metadata)

        summary_inputs = [item for item in spreadsheet.protections["summary"]
                          if item.get("description") == "FINPAY CELL REPORT V1:BANK INPUT"]
        self.assertEqual(spreadsheet.unscoped_protection_reads, 2)
        self.assertEqual(len(spreadsheet.unscoped_protection_params), 2)
        self.assertTrue(all("includeGridData" not in params
                            and "ranges" not in params
                            for params in spreadsheet.unscoped_protection_params))
        self.assertEqual(len(summary_inputs), 4)

    def test_invoice_formula_readback_accepts_sheets_unquoted_linkaja_reference(self):
        day = "2026-11-14"
        matrices = {role: _matrix(role, [day], {day: 1}) for role in self.targets}
        formula = (
            "=IFERROR(SUMIF(INDEX('LinkAja'!$A:$ZZ,0,MATCH(\"BOLMONG - 422040\","
            "'LinkAja'!$1:$1,0)),TEXT(DATE(2026,11,14),\"dd/mm/yyyy\"),"
            "INDEX('LinkAja'!$A:$ZZ,0,MATCH(\"CELL 422041\",'LinkAja'!$2:$2,0))),0)"
        )
        matrices["invoice"]["values"][2][3] = formula
        initial = {
            role: matrix["values"][:{"summary": 3, "invoice": 2}.get(role, 1)]
            for role, matrix in matrices.items()
        }
        spreadsheet = FakeSpreadsheet(self.targets, initial)
        spreadsheet.canonicalize_linkaja_sheet_reference = True

        result = publish_cell_date_blocks(spreadsheet, self.targets, matrices, day)

        self.assertEqual(result["http_write_batches"], 1)
        self.assertEqual(spreadsheet.rows["invoice"][2][3], formula.replace("'LinkAja'!", "LinkAja!"))

    def test_invoice_formula_cells_are_written_as_formulas(self):
        day = "2026-11-14"
        matrices = {role: _matrix(role, [day], {day: 1}) for role in self.targets}
        formula = (
            "=IFERROR(SUMIF(INDEX('LinkAja'!$A:$ZZ,0,MATCH(\"BOLMONG - 422040\","
            "'LinkAja'!$1:$1,0)),TEXT(DATE(2026,11,14),\"dd/mm/yyyy\"),"
            "INDEX('LinkAja'!$A:$ZZ,0,MATCH(\"CELL 422041\",'LinkAja'!$2:$2,0))),0)"
        )
        matrices["invoice"]["values"][2][3] = formula
        initial = {
            role: matrix["values"][:{"summary": 3, "invoice": 2}.get(role, 1)]
            for role, matrix in matrices.items()
        }
        spreadsheet = FakeSpreadsheet(self.targets, initial)

        publish_cell_date_blocks(spreadsheet, self.targets, matrices, day)

        invoice_formula_values = [
            cell.get("userEnteredValue", {}).get("formulaValue")
            for batch in spreadsheet.batches for request in batch
            for row_data in request.get("updateCells", {}).get("rows", [])
            for cell in row_data.get("values", [])
            if cell.get("userEnteredValue", {}).get("formulaValue")
        ]
        self.assertIn(formula, invoice_formula_values)

    def test_republishing_a_date_restores_formula_after_temporary_mandiri_edit(self):
        day = "2026-11-14"
        formula = "=IFERROR(SUM(1,2),0)"
        matrices = {role: _matrix(role, [day], {day: 1}) for role in self.targets}
        matrices["summary"]["values"][3] = [day, "CASH", "MANDIRI", formula, 0, 0]
        initial = {
            role: matrix["values"][:{"summary": 3, "invoice": 2}.get(role, 1)]
            for role, matrix in matrices.items()
        }
        spreadsheet = FakeSpreadsheet(self.targets, initial)

        publish_cell_date_blocks(spreadsheet, self.targets, matrices, day)
        self.assertEqual(spreadsheet.rows["summary"][3][3], formula)

        spreadsheet.rows["summary"][3][3] = 987654
        publish_cell_date_blocks(spreadsheet, self.targets, matrices, day)

        self.assertEqual(spreadsheet.rows["summary"][3][3], formula)

    def test_invoice_spacers_are_whitened_in_the_existing_batch_update(self):
        days = ["2026-11-13", "2026-11-14", "2026-11-15"]
        matrices = {
            role: _matrix(role, days, {day: 1 for day in days})
            for role in self.targets
        }
        invoice = matrices["invoice"]
        invoice["style_contract"] = {
            "widths": [100] * len(invoice["values"][0]),
            "frozen_rows": 2,
            "frozen_columns": 0,
            "merges": [],
        }
        initial = {role: [row[:] for row in matrix["values"]]
                   for role, matrix in matrices.items()}
        spreadsheet = FakeSpreadsheet(self.targets, initial)
        spacer_ranges = _invoice_spacer_ranges(invoice, days[1])
        accounting = {"red": 249 / 255, "green": 229 / 255, "blue": 178 / 255}
        white = {"red": 1.0, "green": 1.0, "blue": 1.0}
        width = len(invoice["values"][0])
        for start, end in spacer_ranges:
            for row in range(start, end):
                for column in range(width):
                    spreadsheet.cell_formats["invoice"][(row, column)] = {
                        "backgroundColor": accounting,
                    }

        def white_spacer_requests(role, target, matrix, patch):
            if role != "invoice":
                return []
            return [{"repeatCell": {
                "range": {"sheetId": target.worksheet_id, "startRowIndex": start,
                          "endRowIndex": end, "startColumnIndex": 0,
                          "endColumnIndex": len(matrix["values"][0])},
                "cell": {"userEnteredFormat": {"backgroundColor": white}},
                "fields": "userEnteredFormat.backgroundColor",
            }} for start, end in patch["spacer_ranges"]]

        with patch("finpay_pipeline.finpay_cluster_cell.cell_publication_v2._date_format_requests",
                   side_effect=white_spacer_requests):
            result = publish_cell_date_blocks(spreadsheet, self.targets, matrices, days[1])

        self.assertEqual(result["http_write_batches"], 1)
        self.assertEqual(len(spreadsheet.batches), 1)
        for start, end in spacer_ranges:
            for row in range(start, end):
                self.assertEqual(
                    spreadsheet.cell_formats["invoice"][(row, 0)]["backgroundColor"], white,
                )
        self.assertTrue(any(
            request.get("repeatCell", {}).get("cell", {}).get("userEnteredFormat", {}).get("backgroundColor") == white
            for request in spreadsheet.batches[0]
        ))
        self.assertEqual(spreadsheet.grid_data_reads, 1)

    def test_invoice_spacer_griddata_readback_rejects_accounting_fill(self):
        days = ["2026-11-13", "2026-11-14", "2026-11-15"]
        matrices = {
            role: _matrix(role, days, {day: 1 for day in days})
            for role in self.targets
        }
        invoice = matrices["invoice"]
        invoice["style_contract"] = {
            "widths": [100] * len(invoice["values"][0]),
            "frozen_rows": 2,
            "frozen_columns": 0,
            "merges": [],
        }
        spreadsheet = FakeSpreadsheet(
            self.targets,
            {role: [row[:] for row in matrix["values"]]
             for role, matrix in matrices.items()},
        )
        accounting = {"red": 249 / 255, "green": 229 / 255, "blue": 178 / 255}

        def accounting_spacer_requests(role, target, matrix, patch):
            if role != "invoice":
                return []
            return [{"repeatCell": {
                "range": {"sheetId": target.worksheet_id, "startRowIndex": start,
                          "endRowIndex": end, "startColumnIndex": 0,
                          "endColumnIndex": len(matrix["values"][0])},
                "cell": {"userEnteredFormat": {"backgroundColor": accounting}},
                "fields": "userEnteredFormat.backgroundColor",
            }} for start, end in patch["spacer_ranges"]]

        with patch("finpay_pipeline.finpay_cluster_cell.cell_publication_v2._date_format_requests",
                   side_effect=accounting_spacer_requests):
            with self.assertRaisesRegex(ValueError, "invoice spacer formatting differs from the white fill contract") as raised:
                publish_cell_date_blocks(spreadsheet, self.targets, matrices, days[1])
        self.assertEqual(raised.exception.safe_reason, "date_block_readback_mismatch")
        self.assertTrue(raised.exception.write_attempted)
        self.assertEqual(spreadsheet.grid_data_reads, 1)

    def test_overflow_batches_keep_spacer_styles_with_a_date_value_write(self):
        value_requests = [
            {"updateCells": {"range": {"sheetId": 12, "startRowIndex": index,
                                        "endRowIndex": index + 1, "startColumnIndex": 0,
                                        "endColumnIndex": 4}, "rows": [], "fields": "userEnteredValue"}}
            for index in (30, 31)
        ]
        spacer_fill = {"repeatCell": {
            "range": {"sheetId": 12, "startRowIndex": 10, "endRowIndex": 12,
                      "startColumnIndex": 0, "endColumnIndex": 11},
            "cell": {"userEnteredFormat": {"backgroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0}}},
            "fields": "userEnteredFormat.backgroundColor",
        }}
        spacer_border = {"updateBorders": {
            "range": {"sheetId": 12, "startRowIndex": 10, "endRowIndex": 12,
                      "startColumnIndex": 0, "endColumnIndex": 11},
            "top": {"style": "NONE"}, "bottom": {"style": "NONE"},
        }}
        unrelated_style = {"repeatCell": {
            "range": {"sheetId": 12, "startRowIndex": 30, "endRowIndex": 31,
                      "startColumnIndex": 0, "endColumnIndex": 4},
            "cell": {"userEnteredFormat": {"horizontalAlignment": "RIGHT"}},
            "fields": "userEnteredFormat.horizontalAlignment",
        }}
        paired = [value_requests[0], spacer_fill, spacer_border]
        max_bytes = len(json.dumps({"requests": paired}).encode("utf-8"))

        batches = _bounded_date_write_batches(
            value_requests, [spacer_fill, spacer_border, unrelated_style], [(10, 12)], max_bytes,
        )

        self.assertGreater(len(batches), 1)
        self.assertEqual(batches[0], paired)
        self.assertTrue(any(value_requests[1] in batch for batch in batches))
        self.assertTrue(any(unrelated_style in batch for batch in batches))

    def test_publisher_overflow_keeps_invoice_spacer_fill_with_date_values(self):
        days = ["2026-11-13", "2026-11-14", "2026-11-15"]
        matrices = {
            role: _matrix(role, days, {day: 8 for day in days})
            for role in self.targets
        }
        invoice = matrices["invoice"]
        invoice["style_contract"] = {
            "widths": [100] * len(invoice["values"][0]),
            "frozen_rows": 2,
            "frozen_columns": 0,
            "merges": [],
        }
        spreadsheet = FakeSpreadsheet(
            self.targets,
            {role: [row[:] for row in matrix["values"]]
             for role, matrix in matrices.items()},
        )
        spacer_ranges = _invoice_spacer_ranges(invoice, days[1])
        white = {"red": 1.0, "green": 1.0, "blue": 1.0}
        width = len(invoice["values"][0])

        def white_spacer_requests(role, target, matrix, patch):
            if role != "invoice":
                return []
            return [{"repeatCell": {
                "range": {"sheetId": target.worksheet_id, "startRowIndex": start,
                          "endRowIndex": end, "startColumnIndex": 0,
                          "endColumnIndex": len(matrix["values"][0])},
                "cell": {"userEnteredFormat": {"backgroundColor": white}},
                "fields": "userEnteredFormat.backgroundColor",
            }} for start, end in patch["spacer_ranges"]]

        date_range = next(item for item in invoice["date_ranges"]
                          if item["report_date"] == days[1])
        date_start = date_range["start_row"] - 1
        date_end = date_range["end_row"]
        with patch("finpay_pipeline.finpay_cluster_cell.cell_publication.MAX_REQUEST_BYTES", 6000), \
                patch("finpay_pipeline.finpay_cluster_cell.cell_publication_v2._date_format_requests",
                      side_effect=white_spacer_requests):
            result = publish_cell_date_blocks(
                spreadsheet, self.targets, matrices, days[1], rows_per_request=1,
            )

        self.assertGreater(result["http_write_batches"], 1)
        white_spacer_batches = []
        for batch in spreadsheet.batches:
            has_white_spacer = any(
                request.get("repeatCell", {}).get("range", {}).get("startRowIndex") == start
                and request.get("repeatCell", {}).get("range", {}).get("endRowIndex") == end
                and request.get("repeatCell", {}).get("cell", {}).get("userEnteredFormat", {}).get("backgroundColor") == white
                for request in batch for start, end in spacer_ranges
            )
            has_date_values = any(
                request.get("updateCells", {}).get("range", {}).get("sheetId") == self.targets["invoice"].worksheet_id
                and date_start <= request["updateCells"]["range"].get("startRowIndex", -1) < date_end
                and request["updateCells"]["range"].get("endColumnIndex") == width
                for request in batch
            )
            if has_white_spacer and has_date_values:
                white_spacer_batches.append(batch)
        self.assertTrue(white_spacer_batches)

    def test_missing_date_appends_once_and_repeat_rewrite_does_not_duplicate(self):
        day = "2026-11-14"
        matrices = {
            "summary": _matrix("summary", [day], {day: 1}),
            "invoice": _matrix("invoice", [day], {day: 1}),
            "unusual": _matrix("unusual", [day], {day: 1}),
            "reversal": _matrix("reversal", [day], {day: 0}),
        }
        initial = {
            "summary": matrices["summary"]["values"][:3],
            "invoice": matrices["invoice"]["values"][:2],
            "unusual": matrices["unusual"]["values"][:1],
            "reversal": matrices["reversal"]["values"][:1],
        }
        spreadsheet = FakeSpreadsheet(self.targets, initial)

        publish_cell_date_blocks(spreadsheet, self.targets, matrices, day)
        first_rows = {role: [row[:] for row in spreadsheet.rows[role]] for role in self.targets}
        publish_cell_date_blocks(spreadsheet, self.targets, matrices, day)

        self.assertEqual(sum(row[0] == day for row in spreadsheet.rows["summary"]), 1)
        self.assertEqual(sum(row[0] == day for row in spreadsheet.rows["invoice"]), 1)
        self.assertEqual(sum(row[0] == day for row in spreadsheet.rows["unusual"]), 1)
        self.assertEqual(spreadsheet.rows, first_rows)

    def test_empty_tabs_receive_summary_opening_and_static_layout(self):
        day = "2026-10-01"
        matrices = {
            role: _matrix(role, [day], {day: 1})
            for role in self.targets
        }
        summary = matrices["summary"]
        summary["values"][2][:6] = [day, "OPENING", "OPENING BALANCE", 0, 0, 1000]
        for role, matrix in matrices.items():
            width = len(matrix["values"][0])
            matrix["style_contract"] = {
                "widths": [100] * width,
                "frozen_rows": 2 if role in ("summary", "invoice") else 1,
                "frozen_columns": 3 if role == "summary" else 0,
                "merges": [[0, 2, 0, 1]] if role == "summary" else [],
            }
        spreadsheet = FakeSpreadsheet(self.targets, {role: [] for role in self.targets})
        for role in self.targets:
            spreadsheet.column_count[role] = 2

        with patch("finpay_pipeline.finpay_cluster_cell.cell_publication_v2._date_format_requests", return_value=[]):
            publish_cell_date_blocks(spreadsheet, self.targets, matrices, day)

        self.assertEqual(spreadsheet.rows["summary"][0][:3],
                         ["REPORT DATE", "SECTION", "KETERANGAN"])
        self.assertEqual(spreadsheet.rows["summary"][2][:6],
                         [day, "OPENING", "OPENING BALANCE", 0, 0, 1000])
        self.assertEqual(spreadsheet.column_count["summary"], 6)
        self.assertEqual(spreadsheet.grid_properties["summary"]["frozenColumnCount"], 3)
        self.assertEqual(len(spreadsheet.merges["summary"]), 1)
        self.assertEqual(spreadsheet.column_widths["summary"], {index: 100 for index in range(6)})

    def test_detail_history_without_date_ranges_rewrites_first_block_idempotently(self):
        day, later = "2026-10-01", "2026-10-02"
        matrices = {
            role: _matrix(role, [day, later], {day: 1, later: 1})
            for role in self.targets
        }
        matrices["unusual"] = _detail_history_matrix(day, later)
        initial = {role: [row[:] for row in matrix["values"]]
                   for role, matrix in matrices.items()}
        unusual_headers = matrices["unusual"]["headers"]
        unusual_width = len(unusual_headers)
        initial["unusual"] = [
            unusual_headers,
            [day, "old", 1, *([""] * (unusual_width - 3))],
            [later, "keep", 1, *([""] * (unusual_width - 3))],
        ]
        spreadsheet = FakeSpreadsheet(self.targets, initial)

        publish_cell_date_blocks(spreadsheet, self.targets, matrices, day)
        first_rows = [row[:] for row in spreadsheet.rows["unusual"]]
        publish_cell_date_blocks(spreadsheet, self.targets, matrices, day)

        detail_rows = [row for row in spreadsheet.rows["unusual"] if row and row[0] in (day, later)]
        self.assertEqual([row[:2] for row in detail_rows], [
            [day, "replacement-0"], [day, "replacement-1"], [later, "keep"],
        ])
        self.assertEqual(spreadsheet.rows["unusual"], first_rows)


if __name__ == "__main__":
    unittest.main()
