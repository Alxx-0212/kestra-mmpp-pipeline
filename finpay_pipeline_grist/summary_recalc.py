"""Immediate Grist-widget recalculation for the existing MANDIRI cash rows."""
from __future__ import annotations

from collections.abc import Mapping


MAX_SAFE_INTEGER = 9_007_199_254_740_991


def recalculate_summary_preview(matrix: dict, manual_values: Mapping[tuple[str, str], int]) -> list[list]:
    if matrix.get("role") != "summary" or matrix.get("layout_version") != 5:
        raise ValueError("immediate cash recalculation requires summary layout v5")
    rows = matrix.get("numeric_preview")
    row_keys = matrix.get("row_keys")
    ranges = matrix.get("date_ranges")
    blocks = matrix.get("blocks")
    if (not isinstance(rows, list) or not rows or len(row_keys or []) != len(rows)
            or not isinstance(ranges, list) or not ranges or not isinstance(blocks, list)):
        raise ValueError("summary cash recalculation metadata is incomplete")
    preview = [list(row) for row in rows]
    block_by_cell = {item.get("cell_code"): item for item in blocks if item.get("cell_code")}
    if not block_by_cell or len(block_by_cell) != len([item for item in blocks if item.get("cell_code")]):
        raise ValueError("summary cell blocks are not unique")
    running = dict.fromkeys(block_by_cell, 0)
    prior_bank = dict.fromkeys(block_by_cell, 0)
    indexed_ranges = []
    for area in ranges:
        first, last = area.get("start_row", 0) - 1, area.get("end_row", 0)
        if (not isinstance(area.get("report_date"), str) or first < 0 or last <= first or last > len(rows)):
            raise ValueError("summary date range is invalid")
        current = {row_keys[row]: row for row in range(first, last)}
        if len(current) != last - first:
            raise ValueError("summary date row keys are not unique")
        for key in ("MANDIRI:net:Total", "CASH:cash:RUNNING TOTAL", "CASH:cash:MANDIRI", "CASH:cash:SELISIH"):
            if key not in current:
                raise ValueError("summary cash row is missing")
        indexed_ranges.append((area["report_date"], current))

    for day_index, (report_date, positions) in enumerate(indexed_ranges):
        next_positions = indexed_ranges[day_index + 1][1] if day_index + 1 < len(indexed_ranges) else None
        for cell_code, block in block_by_cell.items():
            debit_column = block["start_column"] - 1
            credit_column = debit_column + 1
            total = preview[positions["MANDIRI:net:Total"]][debit_column]
            if type(total) is not int or abs(total) > MAX_SAFE_INTEGER:
                raise ValueError("summary MANDIRI total is not an exact integer")
            default_bank = "PENDING NEXT DAY"
            if next_positions is not None and "DETAIL:CASHOUT APOLLO" in next_positions:
                next_range_start = indexed_ranges[day_index + 1][1]["DETAIL:CASHOUT APOLLO"]
                default_bank = preview[next_range_start][credit_column]
            bank = manual_values.get((report_date, cell_code), default_bank)
            if type(bank) is int and abs(bank) > MAX_SAFE_INTEGER:
                raise ValueError("manual MANDIRI input exceeds exact integer range")
            if not (type(bank) is int or bank == "PENDING NEXT DAY"):
                raise ValueError("manual MANDIRI input has an unsupported value")
            current_running = total if type(prior_bank[cell_code]) is int and prior_bank[cell_code] > 0 else running[cell_code] + total
            if abs(current_running) > MAX_SAFE_INTEGER:
                raise ValueError("cash running total exceeds exact integer range")
            difference = bank - current_running if type(bank) is int and bank != 0 else ""
            status = ("PENDING TRANSFER" if difference == "" else "SESUAI" if difference == 0
                      else "LEBIH BAYAR" if difference > 0 else "KURANG BAYAR")
            preview[positions["CASH:cash:RUNNING TOTAL"]][debit_column:debit_column + 3] = [current_running, "", ""]
            preview[positions["CASH:cash:MANDIRI"]][debit_column:debit_column + 3] = [bank, "", ""]
            preview[positions["CASH:cash:SELISIH"]][debit_column:debit_column + 3] = [difference, status, ""]
            running[cell_code] = current_running
            prior_bank[cell_code] = bank
    return preview
