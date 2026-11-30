"""Encode and restore the existing Google Sheets matrix and style contract."""
from __future__ import annotations

import copy
import hashlib
import json

ROLES = {"summary", "invoice", "unusual", "reversal"}


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _matrix_fingerprint(layout: dict, rows: list[dict]) -> str:
    immutable = [{key: row[key] for key in (
        "RecordKey", "MatrixKey", "ClusterId", "ClusterAlias", "Company", "Role", "Epoch",
        "RowIndex", "ReportDate", "RowKey", "RowSection", "RowStripe", "ValuesJson",
        "PreviewJson", "StyleCodesJson",
    )} for row in rows]
    return hashlib.sha256(_json({"layout": layout, "rows": immutable}).encode("utf-8")).hexdigest()


def _row_date(matrix: dict, index: int):
    for area in matrix.get("date_ranges", []):
        if area["start_row"] - 1 <= index < area["end_row"]:
            return area["report_date"]
    values = matrix["values"][index]
    if values and isinstance(values[0], str) and len(values[0]) == 10 and values[0][4:5] == "-":
        return values[0]
    return ""


def _style_codes(matrix: dict, style_function=None) -> tuple[list[dict], list[list[int | None]]]:
    if style_function is None:
        from finpay_pipeline.cell_publication_v2 import _visible_style
        style_function = _visible_style
    catalog, indexes, rows = [], {}, []
    sections = {
        row: section
        for section in matrix.get("section_ranges", [])
        for row in range(section["start_row"] - 1, section["end_row"])
    }
    for row_index, row in enumerate(matrix["values"]):
        codes = []
        for column_index in range(len(row)):
            style = style_function(matrix, row_index, column_index, sections)
            if style is None:
                codes.append(None)
                continue
            key = _json(style)
            if key not in indexes:
                indexes[key] = len(catalog)
                catalog.append(style)
            codes.append(indexes[key])
        rows.append(codes)
    return catalog, rows


def encode_matrix(matrix: dict, *, company: str, cluster_id: str, cluster_alias: str,
                  epoch: int, style_function=None) -> tuple[dict, list[dict]]:
    if not isinstance(matrix, dict) or matrix.get("role") not in ROLES:
        raise ValueError("unsupported FinPay report matrix")
    if type(epoch) is not int or epoch <= 0:
        raise ValueError("publication epoch must be a positive integer")
    values = matrix.get("values")
    preview = matrix.get("numeric_preview", values)
    if (not isinstance(values, list) or not values or not isinstance(preview, list)
            or len(values) != len(preview) or any(not isinstance(row, list) for row in values + preview)
            or any(len(row) != len(values[0]) for row in values + preview)):
        raise ValueError("report matrix dimensions are invalid")
    role = matrix["role"]
    matrix_key = f"{cluster_id}:{role}"
    style_catalog, style_rows = _style_codes(matrix, style_function)
    layout = {key: copy.deepcopy(value) for key, value in matrix.items() if key not in {
        "values", "numeric_preview", "row_keys", "row_sections", "row_stripes", "manual_reset_audit",
    }}
    layout["style_catalog"] = style_catalog
    layout["row_count"] = len(values)
    layout["column_count"] = len(values[0])
    layout["_grist_has_numeric_preview"] = "numeric_preview" in matrix
    layout["_grist_has_row_keys"] = "row_keys" in matrix
    layout["_grist_has_row_sections"] = "row_sections" in matrix
    layout["_grist_has_row_stripes"] = "row_stripes" in matrix
    meta_record = {
        "RecordKey": f"{matrix_key}:{epoch}",
        "MatrixKey": matrix_key,
        "ClusterId": cluster_id,
        "ClusterAlias": cluster_alias,
        "Company": company,
        "Role": role,
        "Epoch": epoch,
        "Fingerprint": "",
        "Height": len(values),
        "Width": len(values[0]),
        "LayoutJson": _json(layout),
    }
    row_keys = matrix.get("row_keys", [])
    row_sections = matrix.get("row_sections", [])
    row_stripes = matrix.get("row_stripes", [])
    records = []
    for index, row in enumerate(values):
        date = _row_date(matrix, index)
        row_key = row_keys[index] if len(row_keys) == len(values) else f"ROW:{index + 1}"
        row_section = row_sections[index] if len(row_sections) == len(values) else ""
        stripe = row_stripes[index] if len(row_stripes) == len(values) else ""
        records.append({
            "RecordKey": f"{matrix_key}:{epoch}:{index + 1}",
            "MatrixKey": matrix_key,
            "ClusterId": cluster_id,
            "ClusterAlias": cluster_alias,
            "Company": company,
            "Role": role,
            "Epoch": epoch,
            "RowIndex": index + 1,
            "ReportDate": date,
            "RowKey": row_key,
            "RowSection": row_section,
            "RowStripe": stripe,
            "ValuesJson": _json(row),
            "PreviewJson": _json(preview[index]),
            "StyleCodesJson": _json(style_rows[index]),
        })
    meta_record["Fingerprint"] = _matrix_fingerprint(layout, records)
    return meta_record, records


def restore_matrix(meta_record: dict, row_records: list[dict]) -> dict:
    try:
        matrix = json.loads(meta_record["LayoutJson"])
        rows = sorted(row_records, key=lambda item: item["RowIndex"])
        if len(rows) != meta_record["Height"] or any(item["RowIndex"] != index + 1 for index, item in enumerate(rows)):
            raise ValueError("Grist report row sequence is incomplete")
        matrix["values"] = [json.loads(item["ValuesJson"]) for item in rows]
        matrix["numeric_preview"] = [json.loads(item["PreviewJson"]) for item in rows]
        matrix["row_keys"] = [item["RowKey"] for item in rows]
        if matrix.get("_grist_has_row_sections"):
            matrix["row_sections"] = [item["RowSection"] or None for item in rows]
        if matrix.get("_grist_has_row_stripes"):
            matrix["row_stripes"] = [item["RowStripe"] or None for item in rows]
        if len(matrix["values"][0]) != meta_record["Width"]:
            raise ValueError("Grist report row width differs from matrix metadata")
        layout = {key: value for key, value in matrix.items() if key not in {
            "values", "numeric_preview", "row_keys", "row_sections", "row_stripes", "manual_reset_audit",
        }}
        if _matrix_fingerprint(layout, rows) != meta_record["Fingerprint"]:
            raise ValueError("Grist matrix fingerprint does not match its rows")
        has_preview = matrix.pop("_grist_has_numeric_preview", False)
        has_row_keys = matrix.pop("_grist_has_row_keys", False)
        has_sections = matrix.pop("_grist_has_row_sections", False)
        has_stripes = matrix.pop("_grist_has_row_stripes", False)
        matrix.pop("style_catalog", None)
        matrix.pop("row_count", None)
        matrix.pop("column_count", None)
        if not has_preview:
            matrix.pop("numeric_preview", None)
        if not has_row_keys:
            matrix.pop("row_keys", None)
        if not has_sections:
            matrix.pop("row_sections", None)
        if not has_stripes:
            matrix.pop("row_stripes", None)
        return matrix
    except (KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("Grist report matrix is malformed") from exc


def manual_values_from_tables(matrix: dict, input_records: list[dict], reset_records: list[dict], *,
                              cluster_id: str, cluster_alias: str, company: str,
                              active_epoch: int) -> dict:
    allowed = {
        (entry["report_date"], entry["cell_code"])
        for entry in matrix.get("editable_inputs", [])
    }
    valid_cells = {item.get("cell_code") for item in matrix.get("blocks", []) if item.get("cell_code")}
    inputs_by_cell, input_signature = {}, {}
    seen_keys = set()
    for item in input_records:
        row_id = item.get("id")
        record = item.get("fields")
        if type(row_id) is not int or row_id <= 0 or not isinstance(record, dict):
            raise ValueError("Grist manual input record is malformed")
        key = record.get("RecordKey")
        report_date, cell_code = record.get("ReportDate"), record.get("CellCode")
        updated_epoch, value = record.get("UpdatedEpoch"), record.get("Value")
        expected_prefix = f"{cluster_id}:{report_date}:{cell_code}:"
        if (record.get("ClusterId") != cluster_id or record.get("ClusterAlias") != cluster_alias
                or record.get("Company") != company or cell_code not in valid_cells
                or not isinstance(report_date, str)
                or not isinstance(key, str) or not key.startswith(expected_prefix)
                or len(key) <= len(expected_prefix) or key in seen_keys
                or type(updated_epoch) is not int or updated_epoch < 0 or updated_epoch > active_epoch
                or (value is not None and (type(value) is not int or abs(value) > 9_007_199_254_740_991))):
            raise ValueError("Grist manual input record has an invalid identity or value")
        seen_keys.add(key)
        inputs_by_cell.setdefault((report_date, cell_code), []).append({
            "id": row_id,
            "report_date": report_date,
            "cell_code": cell_code,
            "value": value,
            "updated_epoch": updated_epoch,
            "updated_at": record.get("UpdatedAt", ""),
            "record_key": key,
        })
        input_signature[key] = {"id": row_id, "value": value, "updated_epoch": updated_epoch,
                                "updated_at": record.get("UpdatedAt", "")}

    reset_epochs, reset_signature, seen_resets = {}, {}, set()
    for item in reset_records:
        row_id = item.get("id")
        record = item.get("fields")
        if type(row_id) is not int or row_id <= 0 or not isinstance(record, dict):
            raise ValueError("Grist reset record is malformed")
        epoch = record.get("Epoch")
        if type(epoch) is not int or epoch <= 0:
            raise ValueError("Grist reset record epoch is invalid")
        if epoch > active_epoch:
            continue
        report_date, cell_code = record.get("ReportDate"), record.get("CellCode")
        key = record.get("RecordKey")
        if (record.get("ClusterId") != cluster_id or record.get("ClusterAlias") != cluster_alias
                or record.get("Company") != company or cell_code not in valid_cells
                or not isinstance(report_date, str)
                or key != f"{cluster_id}:{epoch}:{report_date}:{cell_code}"
                or key in seen_resets):
            raise ValueError("Grist reset record has an invalid identity")
        seen_resets.add(key)
        input_key = (report_date, cell_code)
        reset_epochs[input_key] = max(epoch, reset_epochs.get(input_key, 0))
        reset_signature[key] = {
            "epoch": epoch,
            "previous_value": record.get("PreviousValueJson"),
            "replacement_value": record.get("ReplacementValueJson"),
        }

    effective = {}
    for key, records in inputs_by_cell.items():
        eligible = [record for record in records if record["updated_epoch"] >= reset_epochs.get(key, 0)]
        if not eligible:
            continue
        record = max(eligible, key=lambda item: item["id"])
        if key in allowed and type(record["value"]) is int:
            effective.setdefault(key[0], {})[key[1]] = record["value"]
    return {"effective": effective, "inputs": input_signature, "resets": reset_signature}
