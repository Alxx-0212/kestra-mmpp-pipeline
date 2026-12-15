"""Governed cell publication with explicit targets and read-only retries."""
from __future__ import annotations

import copy
import json
import math
import re
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import Timeout as RequestsTimeout

from .cell_calculation import build_cluster_report, recalculate_stale_history
from .cell_contracts import business_date, fingerprint
from .cell_database import validate_cluster_batch
from .cell_sheets import (
    DESCRIPTION_WIDTH_PX, REFERENCE_COLORS, cell_grid_capacity, column_letter,
    mandiri_reset_dates, render_cell_matrix, section_border_rows, section_fill,
)

GUARD_PREFIX = "FINPAY CELL REFRESH V1:"
MANAGED_PREFIX = "FINPAY CELL REPORT V1:"
MAX_REQUEST_BYTES = 1_500_000
PUBLICATION_METADATA_KEY = "finpay_cell_publication_v2"
_TRANSIENT_READ_STATUS_CODES = {408, 429, 500, 502, 503, 504}
_READ_RETRY_DELAYS = (2, 4, 8, 16, 32)
_MAX_READ_ATTEMPTS = len(_READ_RETRY_DELAYS) + 1
_MAX_RETRY_AFTER_SECONDS = 60
_FORMULA_WRITE_ROLES = frozenset({"summary", "invoice"})
_SAFE_API_STATUSES = frozenset({
    "ABORTED", "ALREADY_EXISTS", "CANCELLED", "DATA_LOSS", "DEADLINE_EXCEEDED",
    "FAILED_PRECONDITION", "INTERNAL", "INVALID_ARGUMENT", "NOT_FOUND",
    "OUT_OF_RANGE", "PERMISSION_DENIED", "RESOURCE_EXHAUSTED", "UNAUTHENTICATED",
    "UNAVAILABLE", "UNIMPLEMENTED", "UNKNOWN",
})
_SAFE_API_REASONS = frozenset({
    "accessNotConfigured", "backendError", "dailyLimitExceeded", "failedPrecondition",
    "forbidden", "insufficientPermissions", "internalError", "notFound", "quotaExceeded",
    "rateLimitExceeded", "resourceExhausted", "userRateLimitExceeded",
})
_SAFE_CELL_SHEET_PHASES = frozenset({
    "add_sheet", "add_sheet_readback", "date_block_batch_update",
    "date_block_prepare", "date_block_grid_readback", "date_block_protection_readback",
})
_SAFE_CELL_SHEET_REASONS = frozenset({
    "committed_worksheet_missing", "committed_worksheet_identity_conflict",
    "committed_sheet_snapshot_mismatch", "unpublished_worksheet_not_empty",
    "unpublished_worksheet_has_unmanaged_state", "unpublished_worksheet_grid_too_large",
    "date_block_batch_outcome_ambiguous", "date_block_readback_unavailable",
    "date_block_readback_mismatch", "date_block_protection_mismatch",
    "date_block_request_too_large", "date_block_protection_request_invalid",
})


def cell_sheet_validation_error(message, safe_reason):
    """Attach an allowlisted diagnostic code without logging raw target details."""
    if safe_reason not in _SAFE_CELL_SHEET_REASONS:
        raise ValueError("unknown safe cell Sheet failure reason")
    error = ValueError(message)
    error.safe_reason = safe_reason
    return error


def cell_sheet_publication_error(message, safe_phase, safe_reason, *, role=None,
                                 report_date=None, write_attempted=True):
    """Attach allowlisted, value-free diagnostics to a date-block failure."""
    if safe_phase not in _SAFE_CELL_SHEET_PHASES or safe_reason not in _SAFE_CELL_SHEET_REASONS:
        raise ValueError("unknown safe cell publication diagnostic")
    if role is not None and role not in {"summary", "invoice", "unusual", "reversal"}:
        raise ValueError("unknown cell publication role")
    if report_date is not None:
        report_date = business_date(report_date).isoformat()
    error = ValueError(message)
    error.safe_phase = safe_phase
    error.safe_reason = safe_reason
    error.write_attempted = bool(write_attempted)
    if role is not None:
        error.safe_role = role
    if report_date is not None:
        error.safe_report_date = report_date
    return error


def _read_with_retry(read_call):
    for attempt in range(_MAX_READ_ATTEMPTS):
        try:
            return read_call()
        except Exception as exc:
            response = getattr(exc, "response", None)
            status_code = getattr(response, "status_code", None)
            error = getattr(exc, "error", {})
            details = error.get("errors", []) if isinstance(error, dict) else []
            quota_limited = status_code == 403 and isinstance(details, list) and any(
                isinstance(item, dict) and item.get("domain") == "usageLimits"
                and item.get("reason") in {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"}
                for item in details
            )
            retryable_status = status_code in _TRANSIENT_READ_STATUS_CODES or quota_limited
            if (not retryable_status
                    and not isinstance(exc, (RequestsTimeout, RequestsConnectionError))):
                raise
            if attempt == len(_READ_RETRY_DELAYS):
                raise

            delay = _READ_RETRY_DELAYS[attempt]
            if retryable_status:
                headers = getattr(response, "headers", {})
                retry_after = next((value for key, value in headers.items()
                                    if str(key).lower() == "retry-after"), None)
                if retry_after is not None:
                    try:
                        delay = float(retry_after)
                    except (TypeError, ValueError):
                        raise exc from None
                    if (not math.isfinite(delay) or delay < 0
                            or delay > _MAX_RETRY_AFTER_SECONDS):
                        raise
            time.sleep(delay)


def safe_cell_sheet_error(exc, *, publication=False):
    """Return bounded exception-class and allowlisted API diagnostics only."""
    summary = {"error_types": []}
    seen = set()
    current = exc
    write_attempted = False
    retryable_exception = False

    for _ in range(8):
        if not isinstance(current, BaseException) or id(current) in seen:
            break
        seen.add(id(current))
        summary["error_types"].append(type(current).__name__)
        write_attempted = write_attempted or getattr(current, "write_attempted", False) is True
        retryable_exception = retryable_exception or isinstance(
            current, (RequestsTimeout, RequestsConnectionError),
        )

        safe_reason = getattr(current, "safe_reason", None)
        if ("safe_reason" not in summary and isinstance(safe_reason, str)
                and safe_reason in _SAFE_CELL_SHEET_REASONS):
            summary["safe_reason"] = safe_reason

        role = getattr(current, "safe_role", None)
        if ("role" not in summary
                and role in {"summary", "invoice", "unusual", "reversal"}):
            summary["role"] = role

        report_date = getattr(current, "safe_report_date", None)
        if "report_date" not in summary and isinstance(report_date, str):
            try:
                summary["report_date"] = business_date(report_date).isoformat()
            except ValueError:
                pass

        if "http_status" not in summary:
            response = getattr(current, "response", None)
            status_code = getattr(response, "status_code", None)
            if type(status_code) is int and 100 <= status_code <= 599:
                summary["http_status"] = status_code

        details = getattr(current, "errordict", None)
        if not isinstance(details, dict):
            details = getattr(current, "error", None)
        if isinstance(details, dict):
            status = details.get("status")
            if "api_status" not in summary and isinstance(status, str) and status in _SAFE_API_STATUSES:
                summary["api_status"] = status
            errors = details.get("errors", [])
            if "api_reason" not in summary and isinstance(errors, list):
                for item in errors[:8]:
                    reason = item.get("reason") if isinstance(item, dict) else None
                    if isinstance(reason, str) and reason in _SAFE_API_REASONS:
                        summary["api_reason"] = reason
                        break

        phase = getattr(current, "safe_phase", None)
        if ("setup_phase" not in summary and isinstance(phase, str)
                and phase in _SAFE_CELL_SHEET_PHASES):
            summary["setup_phase"] = phase

        current = getattr(current, "__cause__", None) or getattr(current, "__context__", None)

    if publication:
        summary["write_attempted"] = write_attempted
        summary["retryable_prewrite"] = not write_attempted and (
            summary.get("http_status") in _TRANSIENT_READ_STATUS_CODES
            or summary.get("api_reason") in {
                "quotaExceeded", "rateLimitExceeded", "userRateLimitExceeded",
            }
            or retryable_exception
        )
    return summary


def _marker_entries(metadata):
    entries = [item for item in metadata.get("developerMetadata", [])
               if item.get("metadataKey") == PUBLICATION_METADATA_KEY]
    if len(entries) > 1:
        raise ValueError("duplicate publication metadata requires reconciliation")
    return entries


def _marker_request(target, metadata, marker):
    entries = _marker_entries(metadata)
    value = json.dumps(marker, sort_keys=True, separators=(",", ":"))
    if entries:
        return {"updateDeveloperMetadata": {
            "dataFilters": [{"developerMetadataLookup": {"metadataId": entries[0]["metadataId"]}}],
            "developerMetadata": {"metadataValue": value}, "fields": "metadataValue",
        }}
    return {"createDeveloperMetadata": {"developerMetadata": {
        "metadataKey": PUBLICATION_METADATA_KEY, "metadataValue": value,
        "location": {"sheetId": target.worksheet_id}, "visibility": "DOCUMENT",
    }}}


def _verify_marker(metadata, expected):
    entries = _marker_entries(metadata)
    if not entries or json.loads(entries[0].get("metadataValue", "null")) != expected:
        raise ValueError("publication generation metadata readback mismatch")


def _status_requests(target, marker):
    pending = marker["status"] != "COMPLETE"
    color = {"red": 1, "green": 0.75, "blue": 0.15} if pending else {"red": 0.18, "green": 0.55, "blue": 0.30}
    note = (
        f"Sheet publication INCOMPLETE; epoch {marker['epoch']}. Amber tab: do not use this report."
        if pending else
        f"Sheet contents VERIFIED; epoch {marker['epoch']}. Green confirms Sheets only. "
        "Database completion is tracked separately; a reported pipeline failure requires operator reconciliation."
    )
    if marker["status"] == "DESIGN_PREVIEW":
        color = {"red": 0.20, "green": 0.45, "blue": 0.75}
        note = "SYNTHETIC DESIGN PREVIEW ONLY. No database publication was updated by this presentation change."
    return [
        {"updateSheetProperties": {"properties": {"sheetId": target.worksheet_id,
            "tabColorStyle": {"rgbColor": color}}, "fields": "tabColorStyle"}},
        {"updateCells": {"range": {"sheetId": target.worksheet_id, "startRowIndex": 0,
            "endRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": 1},
            "rows": [{"values": [{"note": note}]}], "fields": "note"}},
    ]


@dataclass(frozen=True)
class CellSheetTarget:
    spreadsheet_id: str
    worksheet_id: int
    writer_email: str
    finance_emails: tuple[str, ...]

    def validate(self, approved_targets):
        if self not in approved_targets or not self.spreadsheet_id:
            raise ValueError("explicit allowlisted cell worksheet target required")
        if type(self.worksheet_id) is not int or self.worksheet_id < 0:
            raise ValueError("worksheet ID must be explicit")
        if not self.writer_email or not self.finance_emails:
            raise ValueError("explicit writer and Finance editor identities required")


@dataclass(frozen=True)
class CellWorksheetTarget:
    """One pinned worksheet role within the separately approved v2 workbook."""
    role: str
    spreadsheet_id: str
    worksheet_id: int
    title: str
    writer_email: str
    finance_emails: tuple[str, ...]
    naming_scheme: str = "code"

    def sheet_target(self):
        if self.role not in {"summary", "invoice", "unusual", "reversal"}:
            raise ValueError("unknown cell worksheet role")
        if not self.spreadsheet_id or type(self.worksheet_id) is not int or self.worksheet_id < 0:
            raise ValueError("worksheet workbook/ID must be explicit")
        if not self.title or not self.writer_email or not self.finance_emails:
            raise ValueError("worksheet title and approved writers must be explicit")
        return CellSheetTarget(self.spreadsheet_id, self.worksheet_id,
                               self.writer_email, self.finance_emails)


class ExistingSheetAdapter:
    """Wrap an already-open approved worksheet; never discovers/creates/shares."""

    def __init__(self, spreadsheet, worksheet):
        self.spreadsheet = spreadsheet
        self.worksheet = worksheet
        self._owners = None

    @property
    def spreadsheet_id(self):
        return self.spreadsheet.id

    @property
    def worksheet_id(self):
        return self.worksheet.id

    def metadata(self):
        if self._owners is None:
            response = _read_with_retry(lambda: self.spreadsheet.client.request(
                "get", f"https://www.googleapis.com/drive/v3/files/{self.spreadsheet_id}",
                params={"fields": "id,owners(emailAddress)", "supportsAllDrives": "true"},
            ).json())
            if response.get("id") != self.spreadsheet_id:
                raise ValueError("spreadsheet ownership metadata identity mismatch")
            self._owners = [item["emailAddress"] for item in response.get("owners", [])]
        sheets = _read_with_retry(self.spreadsheet.fetch_sheet_metadata).get("sheets", [])
        result = dict(next(sheet for sheet in sheets if sheet["properties"]["sheetId"] == self.worksheet_id))
        result["implicitOwnerEmails"] = list(self._owners)
        return result

    def batch_update(self, requests):
        return self.spreadsheet.batch_update({"requests": requests})

    def read(self, rows, columns):
        return _read_with_retry(lambda: self.worksheet.get(
            f"A1:{column_letter(columns)}{rows}", value_render_option="FORMULA"))

    def read_range(self, start_row, end_row, columns, start_column=0):
        if (type(start_row) is not int or type(end_row) is not int or type(columns) is not int
                or start_row < 0 or not start_row < end_row <= 100_000
                or type(start_column) is not int or not 0 <= start_column < columns <= 100):
            raise ValueError("bounded worksheet value range is invalid")
        return _read_with_retry(lambda: self.worksheet.get(
            f"{column_letter(start_column + 1)}{start_row + 1}:{column_letter(columns)}{end_row}",
            value_render_option="FORMULA"))

    def read_style(self, rows, columns):
        """Read bounded formatting metadata, never values, formulas or other tabs."""
        if type(rows) is not int or type(columns) is not int or not 0 < rows <= 100_000 or not 0 < columns <= 100:
            raise ValueError("style read exceeds governed dimensions")
        title = self.worksheet.title.replace("'", "''")
        structure_fields = "spreadsheetId,sheets(properties(sheetId),merges,bandedRanges(range))"
        structure = _read_with_retry(lambda: self.spreadsheet.fetch_sheet_metadata(
            params={"fields": structure_fields}))
        if structure.get("spreadsheetId") != self.spreadsheet_id:
            raise ValueError("style spreadsheet identity mismatch")
        sheets = structure.get("sheets", [])
        matches = [sheet for sheet in sheets if sheet.get("properties", {}).get("sheetId") == self.worksheet_id]
        if len(matches) != 1 or any(sheet.get("data") for sheet in sheets):
            raise ValueError("style worksheet identity mismatch")
        merges = matches[0].get("merges", [])
        banding = matches[0].get("bandedRanges", [])
        fields = ("spreadsheetId,properties(defaultFormat),sheets(properties(sheetId,gridProperties),"
            "data(startRow,startColumn,columnMetadata(pixelSize),rowMetadata(pixelSize),"
            "rowData(values(effectiveFormat,userEnteredFormat))))")
        for start in range(0, rows, 100):
            stop = min(start + 100, rows)
            result = {"start": start, "formats": [[{} for _ in range(columns)] for _ in range(stop - start)],
                      "entered": [[{} for _ in range(columns)] for _ in range(stop - start)],
                      "widths": [None] * columns, "heights": [None] * (stop - start)}
            response = _read_with_retry(lambda: self.spreadsheet.fetch_sheet_metadata(params={"fields": fields,
                "ranges": f"'{title}'!A{start + 1}:{column_letter(columns)}{stop}"}))
            if response.get("spreadsheetId") != self.spreadsheet_id:
                raise ValueError("style spreadsheet identity mismatch")
            sheets = response.get("sheets", [])
            matches = [sheet for sheet in sheets if sheet["properties"]["sheetId"] == self.worksheet_id]
            if len(matches) != 1 or any(sheet.get("data") for sheet in sheets if sheet not in matches):
                raise ValueError("style worksheet identity mismatch")
            sheet = matches[0]
            result["grid"] = sheet["properties"].get("gridProperties", {})
            # Ranges clip grid data and also clip sheet-level merge/banding metadata.
            result["merges"] = merges
            result["banding"] = banding
            result["default"] = response.get("properties", {}).get("defaultFormat", {})
            for block in sheet.get("data", []):
                first, column = block.get("startRow", 0), block.get("startColumn", 0)
                if first != start or column != 0:
                    raise ValueError("unexpected style grid origin")
                for c, meta in enumerate(block.get("columnMetadata", [])):
                    if c >= columns:
                        raise ValueError("style column metadata exceeds requested range")
                    result["widths"][c] = meta.get("pixelSize")
                for offset, meta in enumerate(block.get("rowMetadata", [])):
                    if first + offset >= stop:
                        raise ValueError("style row metadata exceeds requested range")
                    result["heights"][offset] = meta.get("pixelSize")
                for offset, row in enumerate(block.get("rowData", [])):
                    if first + offset >= stop or len(row.get("values", [])) > columns:
                        raise ValueError("style cells exceed requested range")
                    for c, cell in enumerate(row.get("values", [])):
                        result["formats"][offset][c] = cell.get("effectiveFormat", {})
                        result["entered"][offset][c] = cell.get("userEnteredFormat", {})
            yield result


def _typed(value, *, allow_formulas=True):
    if value == "":
        return {}
    if type(value) is int and abs(value) <= 2 ** 53 - 1:
        return {"numberValue": value}
    if isinstance(value, str):
        return {"formulaValue" if allow_formulas and value.startswith("=") else "stringValue": value}
    raise ValueError("unsupported or inexact spreadsheet value")


def matrix_write_requests(values, sheet_id, *, start_row=0, rows_per_request=250, allow_formulas=True):
    if type(rows_per_request) is not int or rows_per_request < 1:
        raise ValueError("positive rows_per_request required")
    requests = []
    offset = 0
    while offset < len(values):
        count = min(rows_per_request, len(values) - offset)
        while True:
            chunk = values[offset:offset + count]
            request = {"updateCells": {
                "range": {"sheetId": sheet_id, "startRowIndex": start_row + offset,
                          "endRowIndex": start_row + offset + count,
                          "startColumnIndex": 0, "endColumnIndex": len(values[0])},
                "rows": [{"values": [{"userEnteredValue": _typed(value, allow_formulas=allow_formulas)} for value in row]} for row in chunk],
                "fields": "userEnteredValue",
            }}
            if len(json.dumps({"requests": [request]}).encode("utf-8")) <= MAX_REQUEST_BYTES:
                break
            if count == 1:
                raise ValueError("a spreadsheet row exceeds the bounded request size")
            count //= 2
        requests.append(request)
        offset += count
    return requests


def _legacy_sheet_report_date(value):
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        if 0 < value < 100000:
            return (date(1899, 12, 30) + timedelta(days=int(value))).isoformat()
        return None
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        return business_date(text).isoformat()
    except ValueError:
        pass
    for pattern in ("%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, pattern).date().isoformat()
        except ValueError:
            continue
    return None


def _legacy_column_a_spans(rows, first_data_row):
    spans = {}
    for index in range(first_data_row, len(rows)):
        row = rows[index]
        day = _sheet_report_date(row[0] if row else None)
        if day is None:
            continue
        if day in spans:
            start, count = spans[day]
            if index != start + count:
                raise ValueError("REPORT DATE rows are split into multiple blocks")
            spans[day] = (start, count + 1)
        else:
            spans[day] = (index, 1)
    return spans


def _legacy_matrix_date_block(role, matrix, report_date):
    values = matrix.get("values", matrix.get("rows"))
    if not isinstance(values, list) or not values:
        raise ValueError(f"{role} output matrix is empty")
    ranges = [item for item in matrix.get("date_ranges", [])
              if _sheet_report_date(item.get("report_date")) == report_date]
    if len(ranges) > 1:
        raise ValueError(f"{role} matrix has duplicate date ranges")
    if ranges:
        area = ranges[0]
        start = area["start_row"] - 1
        rows = values[start:area["end_row"]]
    else:
        indexes = [index for index, row in enumerate(values)
                   if row and _sheet_report_date(row[0]) == report_date]
        if not indexes:
            return [], None
        if indexes != list(range(indexes[0], indexes[-1] + 1)):
            raise ValueError(f"{role} date rows are not one contiguous block")
        start = indexes[0]
        rows = values[start:indexes[-1] + 1]
    if any(not row or _sheet_report_date(row[0]) != report_date for row in rows):
        raise ValueError(f"{role} date block lacks REPORT DATE values in column A")
    width = len(values[0])
    if any(len(row) != width for row in rows):
        raise ValueError(f"{role} date block is not rectangular")
    return [list(row) for row in rows], start


def _legacy_shift_date_block_formulas(rows, source_start, target_start):
    delta = target_start - source_start
    if not delta:
        return rows
    reference = re.compile(r"(?<![A-Za-z0-9_])(\$?[A-Z]{1,3})(\$?)(\d+)")

    def shift(value):
        if not isinstance(value, str) or not value.startswith("="):
            return value

        def replace(match):
            row = int(match.group(3))
            if source_start < row <= source_start + len(rows):
                return match.group(1) + match.group(2) + str(row + delta)
            return match.group(0)

        return reference.sub(replace, value)

    return [[shift(value) for value in row] for row in rows]


def _legacy_shift_format_request_rows(request, delta):
    operation = next(iter(request))
    if operation in ("repeatCell", "updateBorders"):
        area = request[operation]["range"]
        area["startRowIndex"] += delta
        area["endRowIndex"] += delta
    elif operation == "updateDimensionProperties":
        area = request[operation]["range"]
        if area.get("dimension") != "ROWS":
            return None
        area["startIndex"] += delta
        area["endIndex"] += delta
    elif operation == "autoResizeDimensions":
        area = request[operation]["dimensions"]
        if area.get("dimension") != "ROWS":
            return None
        area["startIndex"] += delta
        area["endIndex"] += delta
    else:
        return None
    return request


def _legacy_display_only_sheet_requests(target, metadata, has_publication_marker):
    writer = getattr(target, "writer_email", None)
    if not writer:
        raise ValueError("an explicit Sheet writer is required for display-only tabs")
    sheet_id = target.worksheet_id
    managed = [item for item in metadata.get("protectedRanges", [])
               if item.get("description", "").startswith(MANAGED_PREFIX)]
    computed = [item for item in managed if item.get("description") == MANAGED_PREFIX + "COMPUTED"]
    requests = []
    for item in managed:
        description = item.get("description", "")
        if description == MANAGED_PREFIX + "BANK INPUT" or description.startswith(GUARD_PREFIX):
            requests.append({"deleteProtectedRange": {"protectedRangeId": item["protectedRangeId"]}})
    protected = {
        "range": {"sheetId": sheet_id},
        "description": MANAGED_PREFIX + "COMPUTED",
        "warningOnly": False,
        "editors": {"users": [writer]},
        "unprotectedRanges": [],
    }
    if computed:
        current = computed[0]
        if (current.get("range") != protected["range"]
                or current.get("unprotectedRanges")
                or current.get("warningOnly", False)
                or current.get("editors", {}).get("users") != [writer]):
            requests.append({"updateProtectedRange": {
                "protectedRange": {"protectedRangeId": current["protectedRangeId"], **protected},
                "fields": "range,description,warningOnly,editors,unprotectedRanges",
            }})
        requests.extend({"deleteProtectedRange": {"protectedRangeId": item["protectedRangeId"]}}
                        for item in computed[1:])
    else:
        requests.append({"addProtectedRange": {"protectedRange": protected}})
    if has_publication_marker:
        requests.append({"updateSheetProperties": {
            "properties": {"sheetId": sheet_id}, "fields": "tabColorStyle",
        }})
        requests.append({"updateCells": {
            "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1,
                      "startColumnIndex": 0, "endColumnIndex": 1},
            "rows": [{"values": [{"note": ""}]}], "fields": "note",
        }})
    return requests


def _publish_cell_date_blocks_legacy(spreadsheet, targets, matrices, report_date, *, rows_per_request=200,
                                     metadata=None):
    """Rewrite one DB-derived report date in existing worksheets without a Sheet snapshot."""
    report_date = business_date(report_date).isoformat()
    if not targets or set(targets) != set(matrices):
        raise ValueError("date publication requires matching worksheet targets and matrices")
    spreadsheet_id = getattr(spreadsheet, "id", None)
    if not spreadsheet_id:
        raise ValueError("an explicit existing spreadsheet is required")
    if metadata is None:
        metadata = _read_with_retry(lambda: spreadsheet.fetch_sheet_metadata(params={
            "fields": ("spreadsheetId,sheets(properties(sheetId,title,gridProperties(rowCount,columnCount),tabColorStyle),"
                       "merges,basicFilter,"
                       "protectedRanges(protectedRangeId,description,range,unprotectedRanges,warningOnly,editors)),"
                       "developerMetadata(metadataId,metadataKey,location(sheetId))"),
        }))
    if metadata.get("spreadsheetId") != spreadsheet_id:
        raise ValueError("opened spreadsheet ID differs from configured target")
    sheet_properties = {item.get("properties", {}).get("sheetId"): item
                        for item in metadata.get("sheets", [])}
    roles = list(targets)
    titles = {}
    for role in roles:
        target = targets[role]
        if target.spreadsheet_id != spreadsheet_id or target.worksheet_id not in sheet_properties:
            raise ValueError(f"configured {role} worksheet is missing from the existing spreadsheet")
        properties = sheet_properties[target.worksheet_id].get("properties", {})
        if getattr(target, "title", None) and properties.get("title") != target.title:
            raise ValueError(f"configured {role} worksheet ID/title mismatch")
        titles[role] = properties["title"]

    column_ranges = ["'" + titles[role].replace("'", "''") + "'!A:A" for role in roles]
    column_result = _read_with_retry(lambda: spreadsheet.values_batch_get(
        column_ranges, params={"valueRenderOption": "UNFORMATTED_VALUE", "majorDimension": "ROWS"},
    )).get("valueRanges", [])
    if len(column_result) != len(roles):
        raise RuntimeError("Google Sheets returned an incomplete REPORT DATE column batch")

    plans = {}
    for role, column_range in zip(roles, column_result):
        matrix = matrices[role]
        rows, source_start = _matrix_date_block(role, matrix, report_date)
        date_ranges = matrix.get("date_ranges", [])
        first_data_row = (min(item["start_row"] for item in date_ranges) - 1
                          if date_ranges else {"summary": 3, "invoice": 2}.get(role, 1))
        spans = _column_a_spans(column_range.get("values", []), first_data_row)
        old = spans.get(report_date)
        new_count = len(rows)
        grid = sheet_properties[targets[role].worksheet_id].get("properties", {}).get("gridProperties", {})
        grid_rows = grid.get("rowCount")
        if type(grid_rows) is not int:
            raise ValueError(f"{role} worksheet grid row count is unavailable")
        grid_columns = grid.get("columnCount")
        if type(grid_columns) is not int:
            raise ValueError(f"{role} worksheet grid column count is unavailable")

        dimensions = []
        if old:
            data_start, old_count = old
            if new_count > old_count:
                dimensions.append({"insertDimension": {
                    "range": {"sheetId": targets[role].worksheet_id, "dimension": "ROWS",
                              "startIndex": data_start + old_count, "endIndex": data_start + new_count},
                    "inheritFromBefore": data_start + old_count > 0,
                }})
            elif new_count < old_count:
                dimensions.append({"deleteDimension": {
                    "range": {"sheetId": targets[role].worksheet_id, "dimension": "ROWS",
                              "startIndex": data_start + new_count, "endIndex": data_start + old_count},
                }})
        elif new_count:
            later = [(day, span) for day, span in spans.items() if day > report_date]
            earlier = [(day, span) for day, span in spans.items() if day < report_date]
            if later:
                insert_at = min(span[0] for _, span in later)
                separator_rows = 2 if role == "invoice" else 0
                data_start = insert_at
                inserted_count = new_count + separator_rows
            elif earlier:
                last_end = max(start + count for start, count in spans.values())
                separator_rows = 2 if role == "invoice" else 0
                insert_at = last_end
                data_start = insert_at + separator_rows
                inserted_count = new_count + separator_rows
            else:
                data_start = first_data_row
                insert_at = data_start
                inserted_count = new_count
            if inserted_count:
                dimensions.append({"insertDimension": {
                    "range": {"sheetId": targets[role].worksheet_id, "dimension": "ROWS",
                              "startIndex": insert_at, "endIndex": insert_at + inserted_count},
                    "inheritFromBefore": insert_at > 0,
                }})
        else:
            data_start = old[0] if old else first_data_row

        required_grid_rows = data_start + new_count
        required_insert_end = max((
            item["insertDimension"]["range"]["endIndex"]
            for item in dimensions if "insertDimension" in item
        ), default=0)
        required_grid_rows = max(required_grid_rows, required_insert_end)
        if required_grid_rows > grid_rows:
            dimensions.insert(0, {"appendDimension": {
                "sheetId": targets[role].worksheet_id, "dimension": "ROWS",
                "length": required_grid_rows - grid_rows,
            }})

        if rows:
            rows = _shift_date_block_formulas(rows, source_start, data_start)
        value_requests = matrix_write_requests(
            rows, targets[role].worksheet_id, start_row=data_start,
            rows_per_request=rows_per_request, allow_formulas=role in _FORMULA_WRITE_ROLES,
        ) if rows else []
        style_requests = []
        if rows and matrix.get("style_contract") and isinstance(targets[role], CellWorksheetTarget):
            from .cell_publication_v2 import _date_format_requests
            style_requests = _date_format_requests(role, targets[role], matrix, {
                "start_row": source_start, "row_count": new_count, "spacer_ranges": [],
            })
            delta = data_start - source_start
            style_requests = [shifted for request in style_requests
                              if (shifted := _shift_format_request_rows(request, delta)) is not None]
        plans[role] = {
            "dimensions": dimensions, "values": value_requests, "styles": style_requests,
            "markers": ([{"updateCells": {
                "range": {"sheetId": targets[role].worksheet_id,
                          "startRowIndex": data_start, "endRowIndex": data_start + new_count,
                          "startColumnIndex": 0, "endColumnIndex": 1},
                "rows": [{"values": [{"userEnteredValue": _typed(row[0], allow_formulas=False)}]}
                         for row in rows],
                "fields": "userEnteredValue",
            }}] if rows else []),
            "rows": rows, "start": data_start, "count": new_count,
            "title": titles[role], "grid_rows": grid_rows,
        }

    managed_requests = []
    for role in roles:
        target = targets[role]
        sheet = sheet_properties[target.worksheet_id]
        markers = [item for item in metadata.get("developerMetadata", [])
                   if item.get("metadataKey") == PUBLICATION_METADATA_KEY
                   and item.get("location", {}).get("sheetId") == target.worksheet_id]
        managed_requests.extend({"deleteDeveloperMetadata": {"dataFilter": {
            "developerMetadataLookup": {"metadataId": item["metadataId"]},
        }}} for item in markers)
        managed_requests.extend(_display_only_sheet_requests(target, sheet, bool(markers)))

    role_requests = {}
    all_requests = list(managed_requests)
    for role in roles:
        plan = plans[role]
        role_requests[role] = [
            *plan["dimensions"], *plan["layout_before"], *plan["preamble_values"],
            *plan["layout_after"], *plan["preamble_styles"], *plan["markers"],
            *plan["values"], *plan["styles"],
        ]
        all_requests.extend(role_requests[role])
    if any(len(json.dumps({"requests": [request]}).encode("utf-8")) > MAX_REQUEST_BYTES
           for request in all_requests):
        raise ValueError("one stateless date subrequest exceeds the configured request-size limit")

    sent_batches = 0

    def send(requests):
        nonlocal sent_batches
        if not requests:
            return
        if len(json.dumps({"requests": requests}).encode("utf-8")) > MAX_REQUEST_BYTES:
            raise ValueError("one date write batch exceeds the configured request-size limit")
        spreadsheet.batch_update({"requests": requests})
        sent_batches += 1

    if len(json.dumps({"requests": all_requests}).encode("utf-8")) <= MAX_REQUEST_BYTES:
        send(all_requests)
    else:
        headers = list(managed_requests)
        for role in roles:
            headers.extend(plans[role]["dimensions"])
            headers.extend(plans[role]["layout_before"])
            headers.extend(plans[role]["preamble_values"])
            headers.extend(plans[role]["layout_after"])
            headers.extend(plans[role]["preamble_styles"])
            headers.extend(plans[role]["markers"])
        if len(json.dumps({"requests": headers}).encode("utf-8")) <= MAX_REQUEST_BYTES:
            send(headers)
        else:
            if managed_requests:
                send(managed_requests)
            for role in roles:
                header = [
                    *plans[role]["dimensions"], *plans[role]["layout_before"],
                    *plans[role]["preamble_values"], *plans[role]["layout_after"],
                    *plans[role]["preamble_styles"], *plans[role]["markers"],
                ]
                if header:
                    send(header)
        for role in roles:
            pending = []
            for request in [*plans[role]["values"], *plans[role]["styles"]]:
                candidate = [*pending, request]
                if len(json.dumps({"requests": candidate}).encode("utf-8")) > MAX_REQUEST_BYTES:
                    send(pending)
                    pending = [request]
                else:
                    pending = candidate
            send(pending)

    read_ranges, readback_specs = [], []
    for role in roles:
        plan = plans[role]
        title = plan["title"].replace("'", "''")
        width = len(plan["matrix"].get("values", plan["matrix"].get("rows"))[0])
        if plan["preamble_count"]:
            read_ranges.append(f"'{title}'!A1:{column_letter(width)}{plan['preamble_count']}")
            readback_specs.append((role, "preamble"))
        if plan["count"]:
            first, last = plan["start"] + 1, plan["start"] + plan["count"]
            read_ranges.append(f"'{title}'!A{first}:{column_letter(width)}{last}")
        else:
            read_ranges.append(f"'{title}'!A{plan['preamble_count'] + 1}:A")
        readback_specs.append((role, "date"))
    readback = _read_with_retry(lambda: spreadsheet.values_batch_get(
        read_ranges, params={"valueRenderOption": "FORMULA", "majorDimension": "ROWS"},
    )).get("valueRanges", [])
    if len(readback) != len(readback_specs):
        raise RuntimeError("Google Sheets returned incomplete date-block readback")
    for (role, kind), value_range in zip(readback_specs, readback):
        plan = plans[role]
        if kind == "preamble":
            expected = plan["preamble_rows"]
            actual = _padded(value_range.get("values", []), len(expected),
                             len(plan["matrix"].get("values", plan["matrix"].get("rows"))[0]))
            if actual != expected:
                raise ValueError(f"{role} opening/header readback differs from DB-derived output")
        elif plan["count"]:
            actual = _padded(value_range.get("values", []), plan["count"], len(plan["rows"][0]))
            if actual != plan["rows"]:
                raise ValueError(f"{role} REPORT DATE block readback differs from DB-derived output")
        elif any(_sheet_report_date(row[0] if row else None) == report_date
                 for row in value_range.get("values", [])):
            raise ValueError(f"{role} REPORT DATE block remained after delete")
    return {"report_date": report_date, "roles": roles, "http_write_batches": sent_batches}
def _sheet_report_date(value):
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        if 0 < value < 100000:
            return (date(1899, 12, 30) + timedelta(days=int(value))).isoformat()
        return None
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return business_date(value.strip()).isoformat()
    except ValueError:
        pass
    for pattern in ("%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(value.strip(), pattern).date().isoformat()
        except ValueError:
            continue
    return None


def _column_a_spans(rows, first_data_row):
    spans = {}
    for index in range(first_data_row, len(rows)):
        row = rows[index]
        day = _sheet_report_date(row[0] if row else None)
        if day is None:
            continue
        if day in spans:
            start, count = spans[day]
            if index != start + count:
                raise ValueError("REPORT DATE rows are split into multiple blocks")
            spans[day] = (start, count + 1)
        else:
            spans[day] = (index, 1)
    return spans


def _matrix_date_block(role, matrix, report_date):
    values = matrix.get("values", matrix.get("rows"))
    if not isinstance(values, list) or not values:
        raise ValueError(f"{role} output matrix is empty")
    ranges = [item for item in matrix.get("date_ranges", [])
              if _sheet_report_date(item.get("report_date")) == report_date]
    if len(ranges) > 1:
        raise ValueError(f"{role} matrix has duplicate date ranges")
    if ranges:
        area = ranges[0]
        start = area["start_row"] - 1
        rows = values[start:area["end_row"]]
    else:
        indexes = [index for index, row in enumerate(values)
                   if row and _sheet_report_date(row[0]) == report_date]
        if not indexes:
            return [], None
        if indexes != list(range(indexes[0], indexes[-1] + 1)):
            raise ValueError(f"{role} date rows are not one contiguous block")
        start = indexes[0]
        rows = values[start:indexes[-1] + 1]
    if any(not row or _sheet_report_date(row[0]) != report_date for row in rows):
        raise ValueError(f"{role} date block lacks REPORT DATE values in column A")
    width = len(values[0])
    if any(len(row) != width for row in rows):
        raise ValueError(f"{role} date block is not rectangular")
    return [list(row) for row in rows], start


def _invoice_spacer_ranges(matrix, report_date):
    date_ranges = matrix.get("date_ranges", [])
    selected = [index for index, item in enumerate(date_ranges)
                if _sheet_report_date(item.get("report_date")) == report_date]
    if len(selected) > 1:
        raise ValueError("invoice matrix has duplicate date ranges")
    if not selected:
        return []

    index = selected[0]
    adjacent = []
    if index:
        adjacent.append((date_ranges[index - 1], date_ranges[index]))
    if index + 1 < len(date_ranges):
        adjacent.append((date_ranges[index], date_ranges[index + 1]))

    spacers = []
    for left, right in adjacent:
        # Date ranges use 1-based starts and exclusive end rows in matrix slices.
        start = left["end_row"]
        end = right["start_row"] - 1
        gap_rows = end - start
        if gap_rows == 0:
            continue
        if gap_rows != 2:
            raise ValueError("invoice day separators must contain exactly two rows")
        spacers.append((start, end))
    return spacers


def _bounded_date_write_batches(value_requests, style_requests, spacer_ranges, max_bytes):
    def size(requests):
        return len(json.dumps({"requests": requests}).encode("utf-8"))

    spacer_styles, remaining_styles = [], []
    for request in style_requests:
        operation = next(iter(request))
        area = request[operation].get("range", {}) if operation in ("repeatCell", "updateBorders") else {}
        if any(area.get("startRowIndex", 0) < end and area.get("endRowIndex", 0) > start
               for start, end in spacer_ranges):
            spacer_styles.append(request)
        else:
            remaining_styles.append(request)

    paired_index = None
    if spacer_styles:
        if not value_requests:
            raise ValueError("invoice spacer formatting requires a date value write")
        paired_index = min(
            range(len(value_requests)),
            key=lambda index: size([value_requests[index], *spacer_styles]),
        )
        if size([value_requests[paired_index], *spacer_styles]) > max_bytes:
            raise ValueError("invoice spacer formatting cannot share a bounded date write")

    units = []
    for index, request in enumerate(value_requests):
        unit = [request]
        if index == paired_index:
            unit.extend(spacer_styles)
        units.append(unit)
    units.extend([[request] for request in remaining_styles])

    batches, pending = [], []
    for unit in units:
        if size(unit) > max_bytes:
            raise ValueError("one date write batch exceeds the configured request-size limit")
        if pending and size([*pending, *unit]) > max_bytes:
            batches.append(pending)
            pending = []
        pending.extend(unit)
    if pending:
        batches.append(pending)
    return batches


def _shift_date_block_formulas(rows, source_start, target_start):
    delta = target_start - source_start
    if not delta:
        return rows
    reference = re.compile(r"(?<![A-Za-z0-9_])(\$?[A-Z]{1,3})(\$?)(\d+)")

    def shift(value):
        if not isinstance(value, str) or not value.startswith("="):
            return value

        def replace(match):
            row = int(match.group(3))
            if source_start < row <= source_start + len(rows):
                return match.group(1) + match.group(2) + str(row + delta)
            return match.group(0)

        return reference.sub(replace, value)

    return [[shift(value) for value in row] for row in rows]


def _shift_format_request_rows(request, delta):
    operation = next(iter(request))
    if operation in ("repeatCell", "updateBorders"):
        area = request[operation]["range"]
        area["startRowIndex"] += delta
        area["endRowIndex"] += delta
    elif operation == "updateDimensionProperties":
        area = request[operation]["range"]
        if area.get("dimension") != "ROWS":
            return None
        area["startIndex"] += delta
        area["endIndex"] += delta
    elif operation == "autoResizeDimensions":
        area = request[operation]["dimensions"]
        if area.get("dimension") != "ROWS":
            return None
        area["startIndex"] += delta
        area["endIndex"] += delta
    else:
        return None
    return request


def _display_only_sheet_requests(target, metadata, has_publication_marker):
    return _managed_sheet_protection_requests(
        target, metadata, [], has_publication_marker=has_publication_marker,
    )


def _is_full_sheet_range(area, sheet_id, grid=None):
    if not isinstance(area, dict) or area.get("sheetId") != sheet_id:
        return False
    grid = grid or {}
    end_row = area.get("endRowIndex")
    end_column = area.get("endColumnIndex")
    return (
        area.get("startRowIndex", 0) == 0
        and area.get("startColumnIndex", 0) == 0
        and (end_row is None or end_row >= grid.get("rowCount", end_row))
        and (end_column is None or end_column >= grid.get("columnCount", end_column))
    )


def _grid_signature(area, sheet_id):
    return (
        area.get("sheetId", sheet_id), area.get("startRowIndex", 0), area.get("endRowIndex"),
        area.get("startColumnIndex", 0), area.get("endColumnIndex"),
    )


def _grid_ranges_intersect(left, right, grid):
    if left.get("sheetId") != right.get("sheetId"):
        return False
    row_count = grid.get("rowCount", 2_147_483_647)
    column_count = grid.get("columnCount", 2_147_483_647)
    def bounds(area, start_key, end_key, limit):
        start = area.get(start_key, 0)
        end = area.get(end_key)
        return start, end if type(end) is int else limit

    left_rows = bounds(left, "startRowIndex", "endRowIndex", row_count)
    right_rows = bounds(right, "startRowIndex", "endRowIndex", row_count)
    left_columns = bounds(left, "startColumnIndex", "endColumnIndex", column_count)
    right_columns = bounds(right, "startColumnIndex", "endColumnIndex", column_count)
    return (
        left_rows[0] < right_rows[1] and right_rows[0] < left_rows[1]
        and left_columns[0] < right_columns[1] and right_columns[0] < left_columns[1]
    )


def _protection_range_within_rows(area, sheet_id, row_span, grid):
    if row_span is None or not isinstance(area, dict) or area.get("sheetId") != sheet_id:
        return False
    start, end = row_span
    area_start = area.get("startRowIndex", 0)
    area_end = area.get("endRowIndex", grid.get("rowCount"))
    if type(area_start) is not int or type(area_end) is not int:
        raise ValueError("managed input protection has unbounded row coordinates")
    overlaps = area_start < end and start < area_end
    if overlaps and (area_start < start or area_end > end):
        raise ValueError("managed input protection crosses the replaced date block")
    return overlaps


def _spreadsheet_implicit_owner_emails(spreadsheet, spreadsheet_id):
    test_owners = getattr(spreadsheet, "implicit_owner_emails", None)
    if test_owners is not None:
        return list(test_owners)
    client = getattr(spreadsheet, "client", None)
    if not spreadsheet_id or client is None:
        raise ValueError("spreadsheet owner metadata client is unavailable")

    def read_owners():
        response = client.request(
            "get", f"https://www.googleapis.com/drive/v3/files/{spreadsheet_id}",
            params={"fields": "id,owners(emailAddress)", "supportsAllDrives": "true"},
        )
        response.raise_for_status()
        return response.json()

    data = _read_with_retry(read_owners)
    if data.get("id") != spreadsheet_id:
        raise ValueError("spreadsheet owner metadata identity mismatch")
    return [item["emailAddress"] for item in data.get("owners", []) if item.get("emailAddress")]


def _managed_sheet_protection_requests(target, metadata, editable_ranges, *,
                                       has_publication_marker=False, date_input_ranges=None,
                                       replace_rows=None, row_mutations=(),
                                       implicit_owner_emails=()):
    writer = getattr(target, "writer_email", None)
    if not writer:
        raise ValueError("an explicit Sheet writer is required for computed tabs")
    date_scoped = date_input_ranges is not None
    date_input_ranges = list(date_input_ranges or [])
    if date_scoped and replace_rows is not None:
        if (not isinstance(replace_rows, (tuple, list)) or len(replace_rows) != 2
                or any(type(index) is not int for index in replace_rows)
                or replace_rows[0] >= replace_rows[1]):
            raise ValueError("replacement date row span is invalid")
    sheet_id = target.worksheet_id
    protections = metadata.get("protectedRanges", [])
    grid = metadata.get("properties", {}).get("gridProperties", {})
    computed = [item for item in protections
                if item.get("description") == MANAGED_PREFIX + "COMPUTED"]
    legacy_summary = (
        [item for item in protections
         if item.get("description") == "FinPay protected summary sheet"]
        if target.role == "summary" else []
    )
    legacy_full = [item for item in legacy_summary
                   if _is_full_sheet_range(item.get("range"), sheet_id, grid)]
    if legacy_summary and len(legacy_full) != len(legacy_summary):
        raise ValueError("legacy Summary protection is not a full-sheet range")
    if date_scoped and (
        len(computed) > 1 or len(legacy_full) > 1 or (computed and legacy_full)
    ):
        raise ValueError("multiple managed full-sheet protections exist")

    retained = computed[0] if computed else (legacy_full[0] if legacy_full else None)
    retained_id = retained.get("protectedRangeId") if retained else None
    if retained is not None and type(retained_id) is not int:
        raise ValueError("managed protection has no stable range ID")
    if date_scoped and target.role != "summary" and any(
        item.get("description") == MANAGED_PREFIX + "BANK INPUT" for item in protections
    ):
        raise ValueError("per-cell Finance input protection exists outside Summary")
    if date_scoped:
        _validate_untouched_date_protections(
            target, metadata, retained, editable_ranges, date_input_ranges,
            replace_rows, row_mutations, implicit_owner_emails,
        )

    delete = []
    for item in protections:
        description = item.get("description", "")
        is_input = description == MANAGED_PREFIX + "BANK INPUT"
        is_guard = description.startswith(GUARD_PREFIX)
        is_legacy_input = (
            target.role == "summary"
            and description.startswith("FinPay protected MANDIRI input row ")
        )
        duplicate_computed = (
            not date_scoped
            and description == MANAGED_PREFIX + "COMPUTED"
            and item.get("protectedRangeId") != retained_id
        )
        duplicate_legacy = (
            not date_scoped
            and description == "FinPay protected summary sheet"
            and item.get("protectedRangeId") != retained_id
        )
        replace_input = is_input and (
            not date_scoped
            or (target.role == "summary" and replace_rows is not None
                and _protection_range_within_rows(
                    item.get("range"), sheet_id, replace_rows, grid,
                ))
        )
        replace_legacy_input = is_legacy_input and (
            not date_scoped
            or (replace_rows is not None and _protection_range_within_rows(
                item.get("range"), sheet_id, replace_rows, grid,
            ))
        )
        if (replace_input or is_guard or replace_legacy_input
                or duplicate_computed or duplicate_legacy):
            delete.append(item)

    recognized_ids = {
        item.get("protectedRangeId") for item in protections
        if (item.get("description") == MANAGED_PREFIX + "COMPUTED"
            or item.get("description") == MANAGED_PREFIX + "BANK INPUT"
            or item.get("description", "").startswith(GUARD_PREFIX)
            or (target.role == "summary" and (
                item.get("description") == "FinPay protected summary sheet"
                or item.get("description", "").startswith("FinPay protected MANDIRI input row ")
            )))
    }
    for item in protections:
        if item.get("protectedRangeId") in recognized_ids:
            continue
        if (item.get("unprotectedRanges")
                and _is_full_sheet_range(item.get("range"), sheet_id, grid)):
            raise ValueError("unmanaged protection exposes additional sheet cells")
        if any(_grid_ranges_intersect(item.get("range", {}), expected, grid)
               for expected in editable_ranges):
            raise ValueError("unmanaged protection overlaps a Finance input cell")

    editors = {"users": [writer], "domainUsersCanEdit": False}
    protected = {
        "range": {"sheetId": sheet_id},
        "description": MANAGED_PREFIX + "COMPUTED",
        "warningOnly": False,
        "editors": editors,
        "unprotectedRanges": list(editable_ranges),
    }
    requests = [
        {"deleteProtectedRange": {"protectedRangeId": item["protectedRangeId"]}}
        for item in delete
    ]
    if retained_id is None:
        requests.append({"addProtectedRange": {"protectedRange": protected}})
    elif not date_scoped or (
        retained.get("description") != protected["description"]
        or not _is_full_sheet_range(retained.get("range"), sheet_id, grid)
        or retained.get("warningOnly", False) is not False
        or not _editors_match(
            retained.get("editors", {}), [writer], implicit_owner_emails,
        )
        or {_grid_signature(area, sheet_id)
            for area in retained.get("unprotectedRanges", [])}
        != {_grid_signature(area, sheet_id) for area in editable_ranges}
    ):
        requests.append({"updateProtectedRange": {
            "protectedRange": {"protectedRangeId": retained_id, **protected},
            "fields": "range,description,warningOnly,editors,unprotectedRanges",
        }})

    finance_editors = sorted(set((writer, *getattr(target, "finance_emails", ()))))
    for area in date_input_ranges if date_scoped else editable_ranges:
        requests.append({"addProtectedRange": {"protectedRange": {
            "range": area,
            "description": MANAGED_PREFIX + "BANK INPUT",
            "warningOnly": False,
            "editors": {"users": finance_editors, "domainUsersCanEdit": False},
        }}})

    if has_publication_marker:
        requests.extend([
            {"updateSheetProperties": {
                "properties": {"sheetId": sheet_id}, "fields": "tabColorStyle",
            }},
            {"updateCells": {
                "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1,
                          "startColumnIndex": 0, "endColumnIndex": 1},
                "rows": [{"values": [{"note": ""}]}], "fields": "note",
            }},
        ])
    return requests


def _mandiri_summary_rows(values):
    return [index for index, row in enumerate(values)
            if len(row) >= 3 and _sheet_report_date(row[0])
            and str(row[1]).strip().upper() == "CASH"
            and str(row[2]).strip().upper() == "MANDIRI"]


def _shift_row_index(row_index, requests):
    shifted = row_index
    for request in requests:
        operation, value = next(iter(request.items()))
        if operation not in {"insertDimension", "deleteDimension"}:
            continue
        area = value.get("range", {})
        if area.get("dimension") != "ROWS":
            continue
        start, end = area["startIndex"], area["endIndex"]
        if operation == "insertDimension":
            if shifted >= start:
                shifted += end - start
        elif start <= shifted < end:
            return None
        elif shifted >= end:
            shifted -= end - start
    return shifted


def _planned_summary_editable_ranges(target, plan, report_date):
    matrix = plan["matrix"]
    if matrix.get("style_contract", {}).get("role") != "summary":
        _validate_input_policy(matrix)
        return []
    date_ranges = _planned_summary_date_editable_ranges(target, plan, report_date)
    selected = [item for item in matrix.get("editable_inputs", [])
                if _sheet_report_date(item.get("report_date")) == report_date]
    old = plan.get("old")
    old_start, old_count = old if old else (None, 0)
    rows = set()
    for row_index in plan["existing_mandiri_rows"]:
        if old and old_start <= row_index < old_start + old_count:
            continue
        shifted = _shift_row_index(row_index, plan["dimensions"])
        if shifted is not None:
            rows.add(shifted)

    ranges = {(area["startRowIndex"], area["startColumnIndex"])
              for area in date_ranges}
    columns = {item["cell_code"]: item["column"] - 1 for item in selected}
    for row_index in rows:
        ranges.update((row_index, column) for column in columns.values())
    return [
        {"sheetId": target.worksheet_id, "startRowIndex": row, "endRowIndex": row + 1,
         "startColumnIndex": column, "endColumnIndex": column + 1}
        for row, column in sorted(ranges)
    ]


def _planned_summary_date_editable_ranges(target, plan, report_date):
    matrix = plan["matrix"]
    if matrix.get("style_contract", {}).get("role") != "summary":
        _validate_input_policy(matrix)
        return []
    _validate_input_policy(matrix)
    selected = [item for item in matrix.get("editable_inputs", [])
                if _sheet_report_date(item.get("report_date")) == report_date]
    cell_codes = {block.get("cell_code") for block in matrix.get("blocks", [])
                  if block.get("cell_code") is not None}
    selected_by_code = {item.get("cell_code"): item for item in selected}
    if (not cell_codes or len(selected_by_code) != len(selected)
            or set(selected_by_code) != cell_codes):
        raise ValueError("Summary matrix lacks one MANDIRI input per configured cell")

    ranges = set()
    for item in selected:
        matrix_row = item["row"] - 1
        row_offset = matrix_row - plan["source_start"]
        if not 0 <= row_offset < plan["count"]:
            raise ValueError("selected MANDIRI input falls outside the date block")
        ranges.add((plan["start"] + row_offset, item["column"] - 1))
    return [
        {"sheetId": target.worksheet_id, "startRowIndex": row, "endRowIndex": row + 1,
         "startColumnIndex": column, "endColumnIndex": column + 1}
        for row, column in sorted(ranges)
    ]


def _shift_protection_cell_range(area, sheet_id, row_mutations):
    if (not isinstance(area, dict) or area.get("sheetId") != sheet_id
            or type(area.get("startRowIndex")) is not int
            or area.get("endRowIndex") != area["startRowIndex"] + 1
            or type(area.get("startColumnIndex")) is not int
            or area.get("endColumnIndex") != area["startColumnIndex"] + 1):
        raise ValueError("per-cell protection has an unexpected range shape")
    row = _shift_row_index(area["startRowIndex"], row_mutations)
    if row is None:
        return None
    return {**area, "startRowIndex": row, "endRowIndex": row + 1}


def _validate_untouched_date_protections(
    target, metadata, retained, expected_ranges, date_input_ranges, replace_rows,
    row_mutations, implicit_owner_emails,
):
    """Prevent a date publish from silently repairing non-target protections."""
    sheet_id = target.worksheet_id
    expected = {_grid_signature(area, sheet_id) for area in expected_ranges}
    target_ranges = {_grid_signature(area, sheet_id) for area in date_input_ranges}
    if not target_ranges <= expected:
        raise ValueError("target-date input ranges are outside the expected policy")
    expected_other = expected - target_ranges
    grid = metadata.get("properties", {}).get("gridProperties", {})

    inputs = [item for item in metadata.get("protectedRanges", [])
              if (item.get("description") == MANAGED_PREFIX + "BANK INPUT"
                  or (target.role == "summary"
                      and item.get("description", "").startswith(
                          "FinPay protected MANDIRI input row ")))]
    actual_other = set()
    seen_managed, seen_legacy = set(), set()
    for item in inputs:
        description = item.get("description", "")
        is_legacy_input = description.startswith("FinPay protected MANDIRI input row ")
        area = item.get("range", {})
        if (replace_rows is not None
                and _protection_range_within_rows(area, sheet_id, replace_rows, grid)):
            continue
        if type(item.get("protectedRangeId")) is not int:
            raise ValueError("existing Finance input protection has no stable range ID")
        shifted = _shift_protection_cell_range(area, sheet_id, row_mutations)
        if shifted is None:
            raise ValueError("a non-target Finance input protection would be deleted")
        if (item.get("unprotectedRanges") or item.get("warningOnly", False) is not False
                or not _editors_match(
                    item.get("editors", {}),
                    [target.writer_email, *target.finance_emails], implicit_owner_emails,
                )):
            raise ValueError("a non-target Finance input protection differs from policy")
        signature = _grid_signature(shifted, sheet_id)
        seen = seen_legacy if is_legacy_input else seen_managed
        if signature in seen:
            raise ValueError("duplicate non-target Finance input protection exists")
        seen.add(signature)
        actual_other.add(signature)
    if actual_other != expected_other:
        raise ValueError("non-target Finance input protections differ; refusing a history-wide repair")

    if retained is None:
        if expected_other:
            raise ValueError("computed protection is missing for already-published dates")
        return

    actual_holes = []
    for area in retained.get("unprotectedRanges", []):
        if (replace_rows is not None
                and _protection_range_within_rows(area, sheet_id, replace_rows, grid)):
            continue
        shifted = _shift_protection_cell_range(area, sheet_id, row_mutations)
        if shifted is None:
            raise ValueError("a non-target computed exception would be deleted")
        actual_holes.append(_grid_signature(shifted, sheet_id))
    if len(actual_holes) != len(expected_other) or set(actual_holes) != expected_other:
        raise ValueError("non-target computed exceptions differ; refusing a history-wide repair")


def _summary_editable_ranges_from_readback(target, matrix, rows, start_row):
    if matrix.get("style_contract", {}).get("role") != "summary":
        _validate_input_policy(matrix)
        return []
    inputs = _expected_mandiri_editable_inputs(matrix)
    columns_by_code = {}
    for item in inputs:
        column = item["column"] - 1
        columns_by_code.setdefault(item["cell_code"], set()).add(column)
    expected_codes = {block.get("cell_code") for block in matrix.get("blocks", [])
                      if block.get("cell_code") is not None}
    if (set(columns_by_code) != expected_codes
            or any(len(columns) != 1 for columns in columns_by_code.values())):
        raise ValueError("Summary matrix lacks stable per-cell MANDIRI DEBET columns")
    ranges = set()
    for offset, row in enumerate(rows):
        if (len(row) < 3 or not _sheet_report_date(row[0])
                or str(row[1]).strip().upper() != "CASH"
                or str(row[2]).strip().upper() != "MANDIRI"):
            continue
        row_index = start_row + offset
        for columns in columns_by_code.values():
            ranges.add((row_index, next(iter(columns))))
    return [
        {"sheetId": target.worksheet_id, "startRowIndex": row, "endRowIndex": row + 1,
         "startColumnIndex": column, "endColumnIndex": column + 1}
        for row, column in sorted(ranges)
    ]


def _cell_layout_requests(target, matrix, sheet_metadata, preamble_count):
    contract = matrix.get("style_contract")
    if not contract:
        return [], []
    values = matrix.get("values", matrix.get("rows"))
    widths = contract.get("widths")
    if (not values or not isinstance(widths, list) or len(widths) != len(values[0])
            or any(type(width) is not int or width <= 0 for width in widths)):
        raise ValueError("cell style contract has invalid column widths")
    sheet_id = target.worksheet_id
    after_values = [{"updateSheetProperties": {"properties": {"sheetId": sheet_id,
        "gridProperties": {"frozenRowCount": contract["frozen_rows"],
                           "frozenColumnCount": contract["frozen_columns"],
                           "hideGridlines": True}},
        "fields": "gridProperties(frozenRowCount,frozenColumnCount,hideGridlines)"}}]
    for column, width in enumerate(widths):
        after_values.append({"updateDimensionProperties": {"range": {
            "sheetId": sheet_id, "dimension": "COLUMNS",
            "startIndex": column, "endIndex": column + 1,
        }, "properties": {"pixelSize": width}, "fields": "pixelSize"}})

    expected_merges = {tuple(area) for area in contract.get("merges", [])}
    existing_merges = sheet_metadata.get("merges", [])
    before_values = []
    for merge in existing_merges:
        box = (merge.get("startRowIndex", 0), merge.get("endRowIndex", 0),
               merge.get("startColumnIndex", 0), merge.get("endColumnIndex", 0))
        if box in expected_merges:
            before_values.append({"unmergeCells": {"range": {
                "sheetId": sheet_id, "startRowIndex": box[0], "endRowIndex": box[1],
                "startColumnIndex": box[2], "endColumnIndex": box[3],
            }}})
            continue
        if box[0] < preamble_count and box[1] > 0:
            if box[0] < 0 or box[1] > preamble_count:
                raise ValueError("an existing merge crosses the managed cell preamble")
            before_values.append({"unmergeCells": {"range": {
                "sheetId": sheet_id, "startRowIndex": box[0], "endRowIndex": box[1],
                "startColumnIndex": box[2], "endColumnIndex": box[3],
            }}})
    for box in sorted(expected_merges):
        if box[0] < 0 or box[1] > preamble_count or box[0] >= box[1]:
            raise ValueError("cell style merge falls outside the managed preamble")
        after_values.append({"mergeCells": {"range": {
            "sheetId": sheet_id, "startRowIndex": box[0], "endRowIndex": box[1],
            "startColumnIndex": box[2], "endColumnIndex": box[3],
        }, "mergeType": "MERGE_ALL"}})
    return before_values, after_values


def publish_cell_date_blocks(spreadsheet, targets, matrices, report_date, *, rows_per_request=200,
                             metadata=None):
    """Rewrite one DB-derived date block and reassert its shared preamble/layout."""
    report_date = business_date(report_date).isoformat()
    if not targets or set(targets) != set(matrices):
        raise ValueError("date publication requires matching worksheet targets and matrices")
    spreadsheet_id = getattr(spreadsheet, "id", None)
    if not spreadsheet_id:
        raise ValueError("an explicit existing spreadsheet is required")
    if metadata is not None and metadata.get("spreadsheetId") != spreadsheet_id:
        raise ValueError("opened spreadsheet ID differs from configured target")
    cached_owner_emails = metadata.get("implicitOwnerEmails") if metadata is not None else None
    # Callers may pass a pre-lock target snapshot; protection decisions use a fresh snapshot.
    metadata = _read_with_retry(lambda: spreadsheet.fetch_sheet_metadata(params={
        "fields": ("spreadsheetId,sheets(properties(sheetId,title,gridProperties(rowCount,columnCount),tabColorStyle),"
                   "merges,basicFilter,"
                   "protectedRanges(protectedRangeId,description,range,unprotectedRanges,warningOnly,editors)),"
                   "developerMetadata(metadataId,metadataKey,location(sheetId))"),
    }))
    if cached_owner_emails is not None:
        metadata["implicitOwnerEmails"] = cached_owner_emails
    if metadata.get("spreadsheetId") != spreadsheet_id:
        raise ValueError("opened spreadsheet ID differs from configured target")
    implicit_owner_emails = metadata.get("implicitOwnerEmails")
    if not implicit_owner_emails:
        implicit_owner_emails = _spreadsheet_implicit_owner_emails(spreadsheet, spreadsheet_id)
    sheet_properties = {item.get("properties", {}).get("sheetId"): item
                        for item in metadata.get("sheets", [])}
    roles = list(targets)
    titles = {}
    for role in roles:
        target = targets[role]
        if target.spreadsheet_id != spreadsheet_id or target.worksheet_id not in sheet_properties:
            raise ValueError(f"configured {role} worksheet is missing from the existing spreadsheet")
        properties = sheet_properties[target.worksheet_id].get("properties", {})
        if getattr(target, "title", None) and properties.get("title") != target.title:
            raise ValueError(f"configured {role} worksheet ID/title mismatch")
        titles[role] = properties["title"]

    column_ranges = [
        "'" + titles[role].replace("'", "''") + ("'!A:C" if role == "summary" else "'!A:A")
        for role in roles
    ]
    column_result = _read_with_retry(lambda: spreadsheet.values_batch_get(
        column_ranges, params={"valueRenderOption": "UNFORMATTED_VALUE", "majorDimension": "ROWS"},
    )).get("valueRanges", [])
    if len(column_result) != len(roles):
        raise RuntimeError("Google Sheets returned an incomplete REPORT DATE column batch")

    plans = {}
    for role, column_range in zip(roles, column_result):
        matrix = matrices[role]
        rows, source_start = _matrix_date_block(role, matrix, report_date)
        date_ranges = matrix.get("date_ranges", [])
        first_data_row = (min(item["start_row"] for item in date_ranges) - 1
                          if date_ranges else {"summary": 3, "invoice": 2}.get(role, 1))
        spans = _column_a_spans(column_range.get("values", []), first_data_row)
        old = spans.get(report_date)
        new_count = len(rows)
        grid = sheet_properties[targets[role].worksheet_id].get("properties", {}).get("gridProperties", {})
        grid_rows = grid.get("rowCount")
        if type(grid_rows) is not int:
            raise ValueError(f"{role} worksheet grid row count is unavailable")
        grid_columns = grid.get("columnCount")
        if type(grid_columns) is not int:
            raise ValueError(f"{role} worksheet grid column count is unavailable")

        dimensions = []
        if old:
            data_start, old_count = old
            if new_count > old_count:
                dimensions.append({"insertDimension": {
                    "range": {"sheetId": targets[role].worksheet_id, "dimension": "ROWS",
                              "startIndex": data_start + old_count, "endIndex": data_start + new_count},
                    "inheritFromBefore": data_start + old_count > 0,
                }})
            elif new_count < old_count:
                dimensions.append({"deleteDimension": {
                    "range": {"sheetId": targets[role].worksheet_id, "dimension": "ROWS",
                              "startIndex": data_start + new_count, "endIndex": data_start + old_count},
                }})
        elif new_count:
            later = [(day, span) for day, span in spans.items() if day > report_date]
            earlier = [(day, span) for day, span in spans.items() if day < report_date]
            if later:
                data_start = min(span[0] for _, span in later)
                inserted_count = new_count + (2 if role == "invoice" else 0)
                insert_at = data_start
            elif earlier:
                last_end = max(start + count for start, count in spans.values())
                separator_rows = 2 if role == "invoice" else 0
                insert_at = last_end
                data_start = insert_at + separator_rows
                inserted_count = new_count + separator_rows
            else:
                data_start = first_data_row
                insert_at = data_start
                inserted_count = new_count
            if inserted_count:
                dimensions.append({"insertDimension": {
                    "range": {"sheetId": targets[role].worksheet_id, "dimension": "ROWS",
                              "startIndex": insert_at, "endIndex": insert_at + inserted_count},
                    "inheritFromBefore": insert_at > 0,
                }})
        else:
            data_start = old[0] if old else first_data_row

        inserted_rows = sum(
            item["insertDimension"]["range"]["endIndex"]
            - item["insertDimension"]["range"]["startIndex"]
            for item in dimensions if "insertDimension" in item
        )
        deleted_rows = sum(
            item["deleteDimension"]["range"]["endIndex"]
            - item["deleteDimension"]["range"]["startIndex"]
            for item in dimensions if "deleteDimension" in item
        )
        final_grid_rows = grid_rows + inserted_rows - deleted_rows
        required_grid_rows = data_start + new_count
        if required_grid_rows > final_grid_rows:
            dimensions.insert(0, {"appendDimension": {
                "sheetId": targets[role].worksheet_id,
                "dimension": "ROWS",
                "length": required_grid_rows - final_grid_rows,
            }})
        required_grid_columns = len(matrix.get("values", matrix.get("rows"))[0])
        if required_grid_columns > grid_columns:
            dimensions.insert(0, {"appendDimension": {
                "sheetId": targets[role].worksheet_id,
                "dimension": "COLUMNS",
                "length": required_grid_columns - grid_columns,
            }})

        if rows:
            rows = _shift_date_block_formulas(rows, source_start, data_start)
        values = matrix.get("values", matrix.get("rows"))
        preamble_rows = [list(row) for row in values[:first_data_row]]
        spacer_ranges = _invoice_spacer_ranges(matrix, report_date) if role == "invoice" else []
        preamble_values = matrix_write_requests(
            preamble_rows, targets[role].worksheet_id, start_row=0,
            rows_per_request=rows_per_request, allow_formulas=role in _FORMULA_WRITE_ROLES,
        ) if preamble_rows else []
        layout_before, layout_after = _cell_layout_requests(
            targets[role], matrix, sheet_properties[targets[role].worksheet_id], first_data_row,
        )
        preamble_styles = []
        if preamble_rows and matrix.get("style_contract") and isinstance(targets[role], CellWorksheetTarget):
            from .cell_publication_v2 import _date_format_requests
            preamble_styles = [request for request in _date_format_requests(
                role, targets[role], matrix,
                {"start_row": 0, "row_count": first_data_row, "spacer_ranges": []},
            ) if "setBasicFilter" not in request]
        value_requests = matrix_write_requests(
            rows, targets[role].worksheet_id, start_row=data_start,
            rows_per_request=rows_per_request, allow_formulas=role in _FORMULA_WRITE_ROLES,
        ) if rows else []
        style_requests = []
        if rows and matrix.get("style_contract") and isinstance(targets[role], CellWorksheetTarget):
            from .cell_publication_v2 import _date_format_requests
            style_requests = _date_format_requests(role, targets[role], matrix, {
                "start_row": source_start, "row_count": new_count,
                "spacer_ranges": spacer_ranges,
            })
            delta = data_start - source_start
            style_requests = [shifted for request in style_requests
                              if (shifted := _shift_format_request_rows(request, delta)) is not None]

        plans[role] = {
            "dimensions": dimensions, "layout_before": layout_before,
            "layout_after": layout_after,
            "preamble_values": preamble_values, "preamble_styles": preamble_styles,
            "preamble_rows": preamble_rows, "preamble_count": first_data_row,
            "values": value_requests, "styles": style_requests,
            "target_spacer_ranges": [(start + data_start - source_start,
                                      end + data_start - source_start)
                                     for start, end in spacer_ranges]
                                    if rows and matrix.get("style_contract") else [],
            "markers": ([{"updateCells": {
                "range": {"sheetId": targets[role].worksheet_id,
                          "startRowIndex": data_start, "endRowIndex": data_start + new_count,
                          "startColumnIndex": 0, "endColumnIndex": 1},
                "rows": [{"values": [{"userEnteredValue": _typed(row[0], allow_formulas=False)}]}
                         for row in rows],
                "fields": "userEnteredValue",
            }}] if rows else []),
            "rows": rows, "start": data_start, "count": new_count,
            "source_start": source_start, "matrix": matrix, "title": titles[role],
            "sheet_id": targets[role].worksheet_id, "grid_rows": grid_rows,
            "old": old,
            "existing_mandiri_rows": (
                _mandiri_summary_rows(column_range.get("values", []))
                if role == "summary" else []
            ),
        }

    # Rebuild managed protections after row mutations so their coordinates match the final layout.
    managed_requests = []
    for role in roles:
        target = targets[role]
        sheet = sheet_properties[target.worksheet_id]
        markers = [item for item in metadata.get("developerMetadata", [])
                   if item.get("metadataKey") == PUBLICATION_METADATA_KEY
                   and item.get("location", {}).get("sheetId") == target.worksheet_id]
        managed_requests.extend({"deleteDeveloperMetadata": {"dataFilter": {
            "developerMetadataLookup": {"metadataId": item["metadataId"]},
        }}} for item in markers)
        plan = plans[role]
        try:
            plan["date_editable_ranges"] = (
                _planned_summary_date_editable_ranges(target, plan, report_date)
                if role == "summary" else []
            )
            plan["editable_ranges"] = (
                _planned_summary_editable_ranges(target, plan, report_date)
                if role == "summary" else []
            )
            replace_rows = None
            if role == "summary" and plan["old"]:
                replace_rows = (plan["old"][0], plan["old"][0] + plan["old"][1])
            managed_requests.extend(_managed_sheet_protection_requests(
                target, sheet, plan["editable_ranges"],
                has_publication_marker=bool(markers),
                date_input_ranges=plan["date_editable_ranges"],
                replace_rows=replace_rows,
                row_mutations=plan["dimensions"],
                implicit_owner_emails=implicit_owner_emails,
            ))
        except (KeyError, TypeError, ValueError) as exc:
            raise cell_sheet_publication_error(
                "managed protection request preparation failed",
                "date_block_prepare", "date_block_protection_request_invalid",
                role=role, report_date=report_date, write_attempted=False,
            ) from exc

    layout_requests_by_role, layout_requests, data_requests = {}, [], []
    for role in roles:
        plan = plans[role]
        role_layout_requests = [
            *plan["dimensions"], *plan["layout_before"], *plan["preamble_values"],
            *plan["layout_after"], *plan["preamble_styles"], *plan["markers"],
        ]
        layout_requests_by_role[role] = role_layout_requests
        layout_requests.extend(role_layout_requests)
        data_requests.extend([*plan["values"], *plan["styles"]])
    all_requests = [*layout_requests, *managed_requests, *data_requests]
    def request_size(requests):
        return len(json.dumps({"requests": requests}).encode("utf-8"))

    if any(request_size([request]) > MAX_REQUEST_BYTES for request in all_requests):
        raise cell_sheet_publication_error(
            "one stateless date subrequest exceeds the configured request-size limit",
            "date_block_batch_update", "date_block_request_too_large",
            report_date=report_date, write_attempted=False,
        )

    overflow_role_batches = None
    if len(json.dumps({"requests": all_requests}).encode("utf-8")) > MAX_REQUEST_BYTES:
        try:
            overflow_role_batches = {
                role: _bounded_date_write_batches(
                    plans[role]["values"], plans[role]["styles"],
                    plans[role]["target_spacer_ranges"], MAX_REQUEST_BYTES,
                )
                for role in roles
            }
        except (TypeError, ValueError) as exc:
            raise cell_sheet_publication_error(
                "date-block write requests cannot be split within the configured byte bound",
                "date_block_prepare", "date_block_request_too_large",
                report_date=report_date, write_attempted=False,
            ) from exc

    planned_batches = []
    if request_size(all_requests) <= MAX_REQUEST_BYTES:
        planned_batches.append(all_requests)
    else:
        headers = [*layout_requests, *managed_requests]
        if request_size(headers) <= MAX_REQUEST_BYTES:
            if headers:
                planned_batches.append(headers)
        else:
            planned_batches.extend(layout_requests_by_role[role]
                                   for role in roles if layout_requests_by_role[role])
            if managed_requests:
                planned_batches.append(managed_requests)
        if overflow_role_batches:
            planned_batches.extend(
                batch for role in roles for batch in overflow_role_batches[role] if batch
            )

    if any(request_size(batch) > MAX_REQUEST_BYTES for batch in planned_batches):
        raise cell_sheet_publication_error(
            "date-block write batches exceed the configured request-size limit",
            "date_block_prepare", "date_block_request_too_large",
            report_date=report_date, write_attempted=False,
        )

    sent_batches = 0
    write_attempted = False

    def send(requests):
        nonlocal sent_batches, write_attempted
        if not requests:
            return
        if request_size(requests) > MAX_REQUEST_BYTES:
            raise cell_sheet_publication_error(
                "one date write batch exceeds the configured request-size limit",
                "date_block_batch_update", "date_block_request_too_large",
                report_date=report_date, write_attempted=write_attempted,
            )
        write_attempted = True
        try:
            spreadsheet.batch_update({"requests": requests})
        except Exception as exc:
            raise cell_sheet_publication_error(
                "date-block write outcome is ambiguous",
                "date_block_batch_update", "date_block_batch_outcome_ambiguous",
                report_date=report_date, write_attempted=True,
            ) from exc
        sent_batches += 1

    for batch in planned_batches:
        send(batch)

    read_ranges, readback_specs = [], []
    for role in roles:
        plan = plans[role]
        title = plan["title"].replace("'", "''")
        width = len(plan["matrix"].get("values", plan["matrix"].get("rows"))[0])
        if plan["preamble_count"]:
            count = plan["preamble_count"]
            read_ranges.append(f"'{title}'!A1:{column_letter(width)}{count}")
            readback_specs.append({"role": role, "kind": "preamble", "start_row": 0,
                                   "count": count, "width": width})
        if plan["count"]:
            first, last = plan["start"] + 1, plan["start"] + plan["count"]
            read_ranges.append(f"'{title}'!A{first}:{column_letter(width)}{last}")
            readback_specs.append({"role": role, "kind": "date", "start_row": plan["start"],
                                   "count": plan["count"], "width": width})
        else:
            read_ranges.append(f"'{title}'!A{plan['preamble_count'] + 1}:A")
            readback_specs.append({"role": role, "kind": "absent",
                                   "start_row": plan["preamble_count"], "width": 1})
        if role == "summary":
            policy_start = plan["preamble_count"]
            read_ranges.append(f"'{title}'!A{policy_start + 1}:C")
            readback_specs.append({"role": role, "kind": "summary_policy",
                                   "start_row": policy_start, "width": 3})
        for start, end in plan["target_spacer_ranges"]:
            read_ranges.append(f"'{title}'!A{start + 1}:{column_letter(width)}{end}")
            readback_specs.append({"role": role, "kind": "spacer", "start_row": start,
                                   "count": end - start, "width": width})

    try:
        readback = _read_with_retry(lambda: spreadsheet.fetch_sheet_metadata(params={
            "includeGridData": True,
            "ranges": read_ranges,
            "fields": (
                "sheets(properties(sheetId,title,gridProperties(rowCount,columnCount)),"
                "protectedRanges(protectedRangeId,description,range,unprotectedRanges,warningOnly,editors),"
                "data(startRow,startColumn,rowData(values(userEnteredValue,effectiveFormat(backgroundColor)))))"
            ),
        }))
    except Exception as exc:
        raise cell_sheet_publication_error(
            "date-block readback was unavailable after the write attempt",
            "date_block_grid_readback", "date_block_readback_unavailable",
            report_date=report_date, write_attempted=write_attempted,
        ) from exc
    grid_blocks = {}
    readback_sheets = {}
    for sheet in readback.get("sheets", []):
        sheet_id = sheet.get("properties", {}).get("sheetId")
        readback_sheets[sheet_id] = sheet
        role = next((item for item in roles if plans[item]["sheet_id"] == sheet_id), None)
        if role is None:
            continue
        for block in sheet.get("data", []):
            grid_blocks.setdefault(
                (role, block.get("startRow", 0), block.get("startColumn", 0)), []
            ).append(block)

    for spec in readback_specs:
        role, kind = spec["role"], spec["kind"]
        plan = plans[role]
        block = _grid_block_for_spec(
            grid_blocks.get((role, spec["start_row"], 0), []), spec["width"],
        )
        grid_rows = block.get("rowData", [])
        actual_rows = [[_grid_cell_value(cell) for cell in row.get("values", [])]
                       for row in grid_rows]
        if kind == "summary_policy":
            try:
                plan["verified_editable_ranges"] = _summary_editable_ranges_from_readback(
                    targets[role], plan["matrix"], actual_rows, spec["start_row"],
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise cell_sheet_publication_error(
                    "Summary MANDIRI cells could not be derived from grid readback",
                    "date_block_protection_readback", "date_block_protection_mismatch",
                    role=role, report_date=report_date, write_attempted=write_attempted,
                ) from exc
        elif kind == "absent":
            if any(_sheet_report_date(row[0] if row else None) == report_date
                   for row in actual_rows):
                raise cell_sheet_publication_error(
                    "deleted date block remained during readback",
                    "date_block_grid_readback", "date_block_readback_mismatch",
                    role=role, report_date=report_date, write_attempted=write_attempted,
                )
        elif kind in ("preamble", "date"):
            expected = plan["preamble_rows"] if kind == "preamble" else plan["rows"]
            try:
                actual = _padded(actual_rows, spec["count"], spec["width"])
            except ValueError as exc:
                raise cell_sheet_publication_error(
                    "date-block readback dimensions were invalid",
                    "date_block_grid_readback", "date_block_readback_mismatch",
                    role=role, report_date=report_date, write_attempted=write_attempted,
                ) from exc
            if _normalize_formula_rows(actual) != _normalize_formula_rows(expected):
                raise cell_sheet_publication_error(
                    "date-block readback differs from DB-derived output",
                    "date_block_grid_readback", "date_block_readback_mismatch",
                    role=role, report_date=report_date, write_attempted=write_attempted,
                )
        else:
            for row_offset in range(spec["count"]):
                row = grid_rows[row_offset] if row_offset < len(grid_rows) else {}
                for column in range(spec["width"]):
                    cells = row.get("values", [])
                    cell = cells[column] if column < len(cells) else {}
                    color = cell.get("effectiveFormat", {}).get("backgroundColor")
                    if color and any(abs(color.get(channel, 0.0) - 1.0) > 1e-6
                                     for channel in ("red", "green", "blue")):
                        raise cell_sheet_publication_error(
                            "invoice spacer formatting differs from the white fill contract",
                            "date_block_grid_readback", "date_block_readback_mismatch",
                            role=role, report_date=report_date, write_attempted=write_attempted,
                        )

    try:
        protection_readback = _read_with_retry(lambda: spreadsheet.fetch_sheet_metadata(params={
            "fields": (
                "spreadsheetId,sheets(properties(sheetId,gridProperties(rowCount,columnCount)),"
                "protectedRanges(protectedRangeId,description,range,unprotectedRanges,warningOnly,editors))"
            ),
        }))
    except Exception as exc:
        raise cell_sheet_publication_error(
            "managed protection metadata was unavailable after the write attempt",
            "date_block_protection_readback", "date_block_protection_mismatch",
            report_date=report_date, write_attempted=write_attempted,
        ) from exc
    if protection_readback.get("spreadsheetId") != spreadsheet_id:
        raise cell_sheet_publication_error(
            "managed protection metadata belongs to a different spreadsheet",
            "date_block_protection_readback", "date_block_protection_mismatch",
            report_date=report_date, write_attempted=write_attempted,
        )
    protection_sheets = {
        item.get("properties", {}).get("sheetId"): item
        for item in protection_readback.get("sheets", [])
    }

    for role in roles:
        sheet_id = plans[role]["sheet_id"]
        grid_sheet = readback_sheets.get(sheet_id)
        protection_sheet = protection_sheets.get(sheet_id)
        if grid_sheet is None or protection_sheet is None:
            error = cell_sheet_publication_error(
                "published worksheet protection metadata was not returned",
                "date_block_protection_readback", "date_block_protection_mismatch",
                role=role, report_date=report_date, write_attempted=write_attempted,
            )
            raise error
        # GridData range reads can omit protections outside their requested ranges.
        sheet = {
            **grid_sheet,
            "properties": protection_sheet.get("properties", {}),
            "protectedRanges": protection_sheet.get("protectedRanges", []),
        }
        try:
            _verify_stateless_sheet_protections(
                targets[role], sheet,
                plans[role].get("verified_editable_ranges", plans[role]["editable_ranges"]),
                implicit_owner_emails=implicit_owner_emails,
                target_rows=(plans[role]["start"],
                             plans[role]["start"] + plans[role]["count"]),
            )
        except ValueError as exc:
            raise cell_sheet_publication_error(
                "managed worksheet protection readback differs from policy",
                "date_block_protection_readback", "date_block_protection_mismatch",
                role=role, report_date=report_date, write_attempted=write_attempted,
            ) from exc
    return {"report_date": report_date, "roles": roles, "http_write_batches": sent_batches}


def _grid_cell_value(cell):
    value = cell.get("userEnteredValue", {})
    for key in ("formulaValue", "stringValue", "numberValue", "boolValue"):
        if key in value:
            return value[key]
    return ""


def _grid_block_for_spec(blocks, expected_width):
    if not blocks:
        return {"rowData": []}
    return min(
        blocks,
        key=lambda block: min(
            (abs(len(row.get("values", [])) - expected_width)
             for row in block.get("rowData", [])),
            default=expected_width,
        ),
    )


def _normalize_formula_rows(rows):
    """Normalize Google Sheets quoting for the simple LinkAja sheet reference only."""
    return [
        [value.replace("'LinkAja'!", "LinkAja!")
         if isinstance(value, str) and value.startswith("=") else value
         for value in row]
        for row in rows
    ]


def _padded(rows, count, width):
    if len(rows) > count or any(len(row) > width for row in rows):
        raise ValueError("unexpected spreadsheet readback dimensions")
    if any(type(value) is bool for row in rows for value in row):
        raise ValueError("unexpected boolean in governed spreadsheet values")
    return [list(rows[index]) + [""] * (width - len(rows[index])) if index < len(rows)
            else [""] * width for index in range(count)]


def _manual_values(old_matrix, actual):
    result = {}
    if old_matrix is None:
        if any(any(value != "" for value in row) for row in actual):
            raise ValueError("non-empty worksheet has no governed cell publication baseline")
        return result
    width = len(old_matrix["values"][0])
    actual = _padded(actual, len(old_matrix["values"]), width)
    for entry in old_matrix["editable_inputs"]:
        value = actual[entry["row"] - 1][entry["column"] - 1]
        if value == entry["default"]:
            continue
        if isinstance(value, str) and re.fullmatch(r"-?\d+", value):
            value = int(value)
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        if type(value) is not int or abs(value) > 2 ** 53 - 1:
            raise ValueError("manual bank input is not an exact amount or recognized default")
        result[(entry["report_date"], entry["cell_code"])] = value
    return result


def _expected_mandiri_editable_inputs(matrix):
    if matrix.get("style_contract", {}).get("role") != "summary":
        return []
    debit_offset = 3 if matrix.get("layout_version") == 2 else 0
    values = matrix.get("values", [])
    blocks = matrix.get("blocks", [])
    return [
        {
            "row": row_index + 1,
            "column": block["start_column"] + debit_offset,
            "report_date": row[0],
            "cell_code": block["cell_code"],
        }
        for row_index, (row_key, row) in enumerate(zip(matrix.get("row_keys", []), values))
        if row_key == "CASH:cash:MANDIRI"
        for block in blocks
        if block.get("cell_code") is not None
    ]


def _validate_input_policy(matrix):
    """Permit only the per-cell Cash MANDIRI formula inputs in Summary matrices."""
    expected = _expected_mandiri_editable_inputs(matrix)
    actual = matrix.get("editable_inputs", [])
    if actual != expected:
        raise ValueError("only per-cell CASH MANDIRI debit cells may be editable")


def _protection_requests(target, matrix, metadata, guard_id):
    _validate_input_policy(matrix)
    managed = [item for item in metadata.get("protectedRanges", [])
               if item.get("description", "").startswith(MANAGED_PREFIX)
               and item["protectedRangeId"] != guard_id]
    requests = [{"deleteProtectedRange": {"protectedRangeId": item["protectedRangeId"]}} for item in managed]
    inputs = [{"sheetId": target.worksheet_id, "startRowIndex": item["row"] - 1,
               "endRowIndex": item["row"], "startColumnIndex": item["column"] - 1,
               "endColumnIndex": item["column"]} for item in matrix.get("editable_inputs", [])]
    requests.append({"updateProtectedRange": {"protectedRange": {
        "protectedRangeId": guard_id, "description": MANAGED_PREFIX + "COMPUTED",
        "warningOnly": False, "editors": {"users": [target.writer_email]},
        "unprotectedRanges": inputs,
    }, "fields": "description,warningOnly,editors,unprotectedRanges"}})
    for grid in inputs:
        requests.append({"addProtectedRange": {"protectedRange": {
            "range": grid, "description": MANAGED_PREFIX + "BANK INPUT",
            "warningOnly": False,
            "editors": {"users": sorted(set((target.writer_email, *target.finance_emails)))},
        }}})
    return requests


def _format_requests(target, matrix):
    if matrix.get("layout_version") in (3, 4, 5):
        return _compact_format_requests(target, matrix)
    width = len(matrix["values"][0])
    sheet_id = target.worksheet_id
    requests = [{"repeatCell": {
        "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 2,
                  "startColumnIndex": 0, "endColumnIndex": width},
        "cell": {"userEnteredFormat": {
            "backgroundColor": {"red": 0.14, "green": 0.24, "blue": 0.30},
            "textFormat": {"bold": True, "foregroundColor": {"red": 1, "green": 1, "blue": 1}},
        }}, "fields": "userEnteredFormat(backgroundColor,textFormat)",
    }}]
    block_borders = []
    for block in matrix["blocks"]:
        start = block["start_column"] - 1
        requests.append({"mergeCells": {
            "range": {"sheetId": sheet_id, "startRowIndex": 1, "endRowIndex": 2,
                      "startColumnIndex": 3 if start == 0 else start, "endColumnIndex": start + 6},
            "mergeType": "MERGE_ALL",
        }})
        for offset, pixels in enumerate((115, 100, 390, 130, 155, 150)):
            requests.append({"updateDimensionProperties": {
                "range": {"sheetId": sheet_id, "dimension": "COLUMNS",
                          "startIndex": start + offset, "endIndex": start + offset + 1},
                "properties": {"pixelSize": pixels}, "fields": "pixelSize",
            }})
        requests.append({"repeatCell": {
            "range": {"sheetId": sheet_id, "startRowIndex": 2, "endRowIndex": len(matrix["values"]),
                      "startColumnIndex": start + 3, "endColumnIndex": start + 6},
            "cell": {"userEnteredFormat": {"numberFormat": {"type": "NUMBER", "pattern": "#,##0"}}},
            "fields": "userEnteredFormat.numberFormat",
        }})
        edge = {"style": "SOLID_MEDIUM", "color": {"red": 0.14, "green": 0.24, "blue": 0.30}}
        for first, last in [(0, len(matrix["values"])), (0, 2), (2, 3), *[(item["start_row"] - 1, item["end_row"]) for item in matrix["date_ranges"]]]:
            block_borders.append({"updateBorders": {
                "range": {"sheetId": sheet_id, "startRowIndex": first, "endRowIndex": last,
                          "startColumnIndex": start, "endColumnIndex": start + 6},
                "left": edge, "right": edge, "top": edge, "bottom": edge,
            }})
    for spacer in (6, 13, 20):
        if spacer >= width:
            continue
        grid = {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": len(matrix["values"]),
                "startColumnIndex": spacer, "endColumnIndex": spacer + 1}
        requests.extend([
            {"repeatCell": {"range": grid, "cell": {"userEnteredFormat": {
                "backgroundColor": {"red": 1, "green": 1, "blue": 1},
            }}, "fields": "userEnteredFormat.backgroundColor"}},
            {"updateBorders": {"range": grid, **{side: {"style": "NONE"} for side in
                ("top", "bottom", "left", "right", "innerHorizontal", "innerVertical")}}},
            {"updateDimensionProperties": {"range": {"sheetId": sheet_id, "dimension": "COLUMNS",
                "startIndex": spacer, "endIndex": spacer + 1}, "properties": {"pixelSize": 24}, "fields": "pixelSize"}},
        ])
    requests.extend(block_borders)
    for item in matrix["editable_inputs"]:
        requests.append({"repeatCell": {
            "range": {"sheetId": sheet_id, "startRowIndex": item["row"] - 1,
                      "endRowIndex": item["row"], "startColumnIndex": item["column"] - 1,
                      "endColumnIndex": item["column"]},
            "cell": {"userEnteredFormat": {"backgroundColor": {"red": 1, "green": 0.95, "blue": 0.75}}},
            "fields": "userEnteredFormat.backgroundColor",
        }})
    return requests


def _rgb(hex_color):
    return dict(zip(("red", "green", "blue"), (int(hex_color[i:i + 2], 16) / 255 for i in (0, 2, 4))))


def _compact_format_requests(target, matrix):
    sheet, width, height = target.worksheet_id, len(matrix["values"][0]), len(matrix["values"])
    requests = []

    def grid(sr, er, sc, ec):
        return {"sheetId": sheet, "startRowIndex": sr, "endRowIndex": er,
                "startColumnIndex": sc, "endColumnIndex": ec}

    def format_range(area, value, fields):
        requests.append({"repeatCell": {"range": area, "cell": {"userEnteredFormat": value}, "fields": fields}})

    format_range(grid(0, height, 0, width), {"textFormat": {"fontFamily": "Arial", "fontSize": 10,
        "foregroundColor": _rgb(REFERENCE_COLORS["text"]), "bold": False},
        "horizontalAlignment": "LEFT", **({"verticalAlignment": "MIDDLE", "wrapStrategy": "CLIP"}
            if matrix.get("layout_version") in (4, 5) else {})},
        "userEnteredFormat" if matrix.get("layout_version") in (4, 5) else "userEnteredFormat(textFormat,horizontalAlignment)")
    format_range(grid(0, 2, 0, width), {"backgroundColor": _rgb(REFERENCE_COLORS["header"]),
        "horizontalAlignment": "CENTER", "verticalAlignment": "MIDDLE",
        **({"wrapStrategy": "CLIP"} if matrix.get("layout_version") in (4, 5) else {}),
        "textFormat": {"fontFamily": "Arial", "fontSize": 10, "bold": True,
                       "foregroundColor": _rgb("FFFFFF")}}, "userEnteredFormat")
    for index in range(2, height):
        format_range(grid(index, index + 1, 0, width), {"backgroundColor": _rgb(section_fill(matrix, index + 1))},
                     "userEnteredFormat.backgroundColor")
        key = matrix["row_keys"][index].split(":", 1)[0]
        if key in ("DETAIL", "MANDIRI") and key != matrix["row_keys"][index - 1].split(":", 1)[0]:
            format_range(grid(index, index + 1, 1, 2), {"backgroundColor": _rgb(REFERENCE_COLORS["section"]),
                "textFormat": {"bold": True, "foregroundColor": _rgb(REFERENCE_COLORS["text"]),
                    **({"fontFamily": "Arial", "fontSize": 10} if matrix.get("layout_version") in (4, 5) else {})}},
                "userEnteredFormat(backgroundColor,textFormat)")
    format_range(grid(0, height, 2, 3), {"wrapStrategy": "CLIP"}, "userEnteredFormat.wrapStrategy")
    for col, pixels in enumerate((115, 100, DESCRIPTION_WIDTH_PX)):
        requests.extend([
            {"updateDimensionProperties": {"range": {"sheetId": sheet, "dimension": "COLUMNS",
                "startIndex": col, "endIndex": col + 1}, "properties": {"pixelSize": pixels}, "fields": "pixelSize"}},
            {"mergeCells": {"range": grid(0, 2, col, col + 1), "mergeType": "MERGE_ALL"}},
        ])
    border = {"style": "SOLID_MEDIUM", "color": _rgb(REFERENCE_COLORS["header"])}
    areas = [(0, 3)]
    for block in matrix["blocks"]:
        start, end = block["start_column"] - 1, block["end_column"]
        areas.append((start, end))
        requests.append({"mergeCells": {"range": grid(0, 1, start, end), "mergeType": "MERGE_ALL"}})
        format_range(grid(2, height, start, end), {"horizontalAlignment": "RIGHT",
            "numberFormat": {"type": "NUMBER", "pattern": "#,##0"}},
            "userEnteredFormat(horizontalAlignment,numberFormat)")
        for col in range(start, end):
            requests.append({"updateDimensionProperties": {"range": {"sheetId": sheet, "dimension": "COLUMNS",
                "startIndex": col, "endIndex": col + 1}, "properties": {"pixelSize": 150}, "fields": "pixelSize"}})
    for spacer in (6, 10, 14):
        if spacer >= width:
            continue
        area = grid(0, height, spacer, spacer + 1)
        format_range(area, {"backgroundColor": _rgb("FFFFFF")}, "userEnteredFormat.backgroundColor")
        requests.append({"updateBorders": {"range": area, **{side: {"style": "NONE"} for side in
            ("top", "bottom", "left", "right", "innerHorizontal", "innerVertical")}}})
        requests.append({"updateDimensionProperties": {"range": {"sheetId": sheet, "dimension": "COLUMNS",
            "startIndex": spacer, "endIndex": spacer + 1}, "properties": {"pixelSize": 24}, "fields": "pixelSize"}})
    light = {"style": "SOLID", "color": _rgb("A5B2BF")}
    section_rows, subtotal_rows = section_border_rows(matrix)
    # Apply the reference grid before strong rules so reruns do not leave
    # old Cash or category borders from an earlier presentation.
    grid_requests = []
    for start, end in areas:
        grid_requests.append({"updateBorders": {"range": grid(0, height, start, end),
            **{side: light for side in ("top", "bottom", "left", "right", "innerHorizontal", "innerVertical")}}})
    requests.extend(grid_requests)
    for start, end in areas:
        requests.append({"updateBorders": {"range": grid(0, height, start, end), "left": border, "right": border}})
        requests.append({"updateBorders": {"range": grid(0, 2, start, end), "top": border, "bottom": border}})
        for row in section_rows:
            requests.append({"updateBorders": {"range": grid(row - 1, row, start, end), "top": border}})
    for block in matrix["blocks"]:
        for row in subtotal_rows:
            start = block["start_column"] - 1
            requests.append({"updateBorders": {"range": grid(row - 1, row, start, start + 1), "top": border}})
    return requests


def _verify_final_protections(target, matrix, metadata):
    _validate_input_policy(matrix)
    protections = metadata.get("protectedRanges", [])
    expected = [{"sheetId": target.worksheet_id, "startRowIndex": item["row"] - 1,
                 "endRowIndex": item["row"], "startColumnIndex": item["column"] - 1,
                 "endColumnIndex": item["column"]} for item in matrix.get("editable_inputs", [])]
    computed = [item for item in protections if item.get("description") == MANAGED_PREFIX + "COMPUTED"]
    inputs = [item for item in protections if item.get("description") == MANAGED_PREFIX + "BANK INPUT"]
    if len(computed) != 1 or len(inputs) != len(expected):
        raise ValueError("governed protection counts do not match committed layout")
    principal = computed[0]
    owners = metadata.get("implicitOwnerEmails", [])
    if principal.get("range") != {"sheetId": target.worksheet_id} or principal.get("warningOnly", False) is not False:
        raise ValueError("computed range protection was not confirmed")
    actual_holes = sorted(json.dumps(item, sort_keys=True) for item in principal.get("unprotectedRanges", []))
    expected_holes = sorted(json.dumps(item, sort_keys=True) for item in expected)
    if not _editors_match(principal.get("editors", {}), [target.writer_email], owners) or actual_holes != expected_holes:
        raise ValueError("computed/input protection policy mismatch")
    by_range = {json.dumps(item["range"], sort_keys=True): item for item in inputs}
    for grid in expected:
        item = by_range.get(json.dumps(grid, sort_keys=True), {})
        if item.get("unprotectedRanges") or item.get("warningOnly", False) is not False or not _editors_match(
            item.get("editors", {}), [target.writer_email, *target.finance_emails], owners,
        ):
            raise ValueError("Finance input editor protections were not confirmed")


def _editors_match(editors, users, implicit_owners=()):
    actual, expected, owners = set(editors.get("users", [])), set(users), set(implicit_owners)
    return (actual <= expected | owners and expected - owners <= actual
            and not editors.get("groups") and not editors.get("domainUsersCanEdit", False))


def _verify_stateless_sheet_protections(target, metadata, expected_ranges, *,
                                        implicit_owner_emails=(), target_rows=None):
    protections = metadata.get("protectedRanges", [])
    computed = [item for item in protections
                if item.get("description") == MANAGED_PREFIX + "COMPUTED"]
    inputs = [item for item in protections
              if item.get("description") == MANAGED_PREFIX + "BANK INPUT"]
    legacy_inputs = [item for item in protections
                     if (target.role == "summary"
                         and item.get("description", "").startswith(
                             "FinPay protected MANDIRI input row "))]
    sheet_id = target.worksheet_id
    if len(computed) != 1:
        raise ValueError("computed protection count differs from policy")
    expected = {_grid_signature(area, sheet_id) for area in expected_ranges}
    principal = computed[0]
    owners = list(implicit_owner_emails or metadata.get("implicitOwnerEmails", []))
    grid = metadata.get("properties", {}).get("gridProperties", {})
    if not _is_full_sheet_range(principal.get("range"), sheet_id, grid):
        raise ValueError("computed protection does not cover the sheet")
    if principal.get("warningOnly", False) is not False:
        raise ValueError("computed protection is warning-only")
    if not _editors_match(
        principal.get("editors", {}), [target.writer_email], owners,
    ):
        raise ValueError("computed protection editor set differs from policy")
    actual = {_grid_signature(area, sheet_id)
              for area in principal.get("unprotectedRanges", [])}
    if actual != expected:
        raise ValueError("computed protection holes differ from policy")

    editors = [target.writer_email, *target.finance_emails]
    actual_inputs, managed_inputs, legacy_ranges = set(), set(), set()
    for item in inputs:
        if (item.get("unprotectedRanges") or item.get("warningOnly", False) is not False
                or not _editors_match(item.get("editors", {}), editors,
                                      owners)):
            raise ValueError("per-cell Finance editor protection differs from policy")
        signature = _grid_signature(item.get("range", {}), sheet_id)
        if signature in managed_inputs:
            raise ValueError("duplicate per-cell Finance input protection exists")
        managed_inputs.add(signature)
        actual_inputs.add(signature)

    for item in legacy_inputs:
        if (target_rows is None or _protection_range_within_rows(
            item.get("range"), sheet_id, target_rows, grid,
        )):
            raise ValueError("legacy MANDIRI input protection remains on the target date")
        if type(item.get("protectedRangeId")) is not int:
            raise ValueError("legacy MANDIRI input protection has no stable range ID")
        area = _shift_protection_cell_range(item.get("range", {}), sheet_id, ())
        signature = _grid_signature(area, sheet_id)
        if signature not in expected:
            raise ValueError("legacy MANDIRI protection is outside the expected input policy")
        if (signature in legacy_ranges
                or item.get("unprotectedRanges")
                or item.get("warningOnly", False) is not False
                or not _editors_match(item.get("editors", {}), editors, owners)):
            raise ValueError("legacy MANDIRI input protection differs from policy")
        legacy_ranges.add(signature)
        actual_inputs.add(signature)
    if actual_inputs != expected:
        raise ValueError("per-cell input protection ranges differ from policy")

    managed_ids = {
        item.get("protectedRangeId") for item in [*computed, *inputs, *legacy_inputs]
    }
    for item in protections:
        description = item.get("description", "")
        if (description.startswith(GUARD_PREFIX)
                or (target.role == "summary"
                    and description == "FinPay protected summary sheet")):
            raise ValueError("legacy publisher protection remains on the cell-format sheet")
        if (item.get("protectedRangeId") not in managed_ids
                and item.get("unprotectedRanges")
                and _is_full_sheet_range(item.get("range"), sheet_id, grid)):
            raise ValueError("unmanaged protection exposes additional sheet cells")


def publish_cell_cluster(store, target, approved_targets, adapter, batch, config,
                         *, changed_dates, rows_per_request=250, additional_batches=None,
                         configuration_only=False):
    """Reject the retired snapshot/status publisher; use date-block publication."""
    raise RuntimeError(
        "stateful cell publication is retired; use finpay_pipeline.finpay_cluster_cell.publish_cell_sheets"
    )
    target.validate(approved_targets)
    validate_cluster_batch(batch, config.cells)
    if store.cluster_id != config.account[:-2] or store.target_id != target.spreadsheet_id:
        raise ValueError("publisher session/target identity mismatch")
    if (adapter.spreadsheet_id, adapter.worksheet_id) != (target.spreadsheet_id, target.worksheet_id):
        raise ValueError("opened spreadsheet/worksheet differs from approved IDs")
    if changed_dates != [batch[0]["report_date"]]:
        raise ValueError("publish one complete changed cluster date at a time")
    if configuration_only:
        old_sources = store.current_results(changed_dates[0], changed_dates[0])
        expected = {(item["identity"]["cell_code"], item["generation_id"]) for item in batch}
        actual = {(item["cell_code"], item["generation_id"]) for item in old_sources}
        if len(old_sources) != len(batch) or actual != expected:
            raise ValueError("configuration-only operation cannot import new source generations")
    if additional_batches is None:
        through = max(changed_dates[0], store.latest_report_date() or changed_dates[0])
        additional_batches = recalculate_stale_history(store, config, through, submitted_dates=set(changed_dates))
    for cohort in additional_batches:
        validate_cluster_batch(cohort, config.cells)

    def call(method, *args):
        store.assert_alive()
        response = method(*args)
        store.assert_alive()
        return response

    metadata = call(adapter.metadata)
    if metadata["properties"]["sheetId"] != target.worksheet_id:
        raise ValueError("metadata worksheet identity mismatch")
    protections = metadata.get("protectedRanges", [])
    marker_entries = _marker_entries(metadata)
    if marker_entries and json.loads(marker_entries[0].get("metadataValue", "null")).get("status") == "DESIGN_PREVIEW":
        raise ValueError("design preview needs an approved DB-backed baseline before normal publication")
    if any(item.get("description", "").startswith(GUARD_PREFIX) for item in protections):
        raise RuntimeError("orphaned refresh guard requires operator reconciliation")
    if any(not item.get("description", "").startswith(MANAGED_PREFIX) for item in protections):
        raise ValueError("worksheet contains unmanaged protection; use a dedicated approved worksheet")
    computed = [item for item in protections if item.get("description") == MANAGED_PREFIX + "COMPUTED"]
    if len(computed) > 1 or any(item.get("range") != {"sheetId": target.worksheet_id} for item in computed):
        raise ValueError("managed computed protection must cover the whole approved worksheet")
    operation_id = uuid.uuid4().hex
    store.begin_target_operation(operation_id)
    staged = None
    write_started = False
    try:
        guard_value = {"description": GUARD_PREFIX + operation_id, "warningOnly": False,
                       "editors": {"users": [target.writer_email]}, "unprotectedRanges": []}
        if computed:
            guard_id = computed[0]["protectedRangeId"]
            request = {"updateProtectedRange": {"protectedRange": {
                "protectedRangeId": guard_id, **guard_value,
            }, "fields": "description,warningOnly,editors,unprotectedRanges"}}
        else:
            request = {"addProtectedRange": {"protectedRange": {
                "range": {"sheetId": target.worksheet_id}, **guard_value,
            }}}
        lock_inputs = [{"updateProtectedRange": {"protectedRange": {
            "protectedRangeId": item["protectedRangeId"], "warningOnly": False,
            "editors": {"users": [target.writer_email]},
        }, "fields": "warningOnly,editors"}} for item in protections
            if item.get("description") == MANAGED_PREFIX + "BANK INPUT"]
        guard_reply = call(adapter.batch_update, [request, *lock_inputs])
        if not computed:
            guard_id = guard_reply["replies"][0]["addProtectedRange"]["protectedRange"]["protectedRangeId"]
        guarded = call(adapter.metadata)
        if not any(item.get("protectedRangeId") == guard_id
                   and item.get("range") == {"sheetId": target.worksheet_id}
                   and item.get("description") == GUARD_PREFIX + operation_id
                   and item.get("warningOnly", False) is False
                   and _editors_match(item.get("editors", {}), [target.writer_email], guarded.get("implicitOwnerEmails", []))
                   and not item.get("unprotectedRanges") for item in guarded.get("protectedRanges", [])):
            raise ValueError("temporary input protection was not confirmed")
        if any(item.get("unprotectedRanges") or not _editors_match(item.get("editors", {}), [target.writer_email], guarded.get("implicitOwnerEmails", []))
               for item in guarded.get("protectedRanges", []) if item.get("description") == MANAGED_PREFIX + "BANK INPUT"):
            raise ValueError("temporary bank input lock was not confirmed")
        previous = store.latest_publication()
        old_matrix = previous["snapshot"].get("matrix") if previous else None
        if old_matrix:
            actual = call(adapter.read, len(old_matrix["values"]), len(old_matrix["values"][0]))
        else:
            dimensions = metadata["properties"].get("gridProperties", {})
            actual = call(adapter.read, dimensions.get("rowCount", 1000), dimensions.get("columnCount", 27))
        manual = _manual_values(old_matrix, actual)
        audits = []

        def render_committed(session):
            through = max(changed_dates[0], session.latest_report_date() or changed_dates[0])
            current = session.current_results(config.first_report_date, through)
            identities = {cell.cell_code: cell.to_dict() for cell in config.cells}
            facts = [{"identity": identities[row["cell_code"]],
                      "report_date": row["report_date"].isoformat() if hasattr(row["report_date"], "isoformat") else row["report_date"],
                      "calculation_id": row["calculation_id"], "generation_id": row["generation_id"],
                      "config_id": row["config_id"], "calculation": row["result"]} for row in current]
            report = build_cluster_report(config, facts, through)
            all_changed = sorted(set(changed_dates) | set(session.dirty_dates()))
            reset_changed = sorted((set() if configuration_only else set(changed_dates))
                                   | set(session.dirty_dates(reset_only=True)))
            matrix = render_cell_matrix(report, manual_values=manual,
                                        reset_dates=mandiri_reset_dates(report, reset_changed) if reset_changed else set())
            audits.extend(matrix.pop("manual_reset_audit"))
            from .cell_calculation import affected_publication_range
            first, last = affected_publication_range(config.first_report_date, all_changed, through)
            generations = {}
            for fact in facts:
                generations.setdefault(fact["report_date"], []).append(fact["calculation_id"])
            return {"start": first, "end": last,
                    "snapshot": {"worksheet_id": target.worksheet_id, "matrix": matrix,
                                 "source_calculations": {day: fingerprint(sorted(ids)) for day, ids in generations.items()}},
                    "refresh_audit_required": bool(audits)}

        staged = store.commit_and_stage(batch, config.cells, render_committed, write_gsheet=True,
                                       additional_batches=additional_batches)
        committed = store.publication_snapshot(staged["epoch"])
        matrix = committed["snapshot"]["matrix"]
        if committed["snapshot"]["worksheet_id"] != target.worksheet_id or matrix.get("dummy"):
            raise ValueError("committed snapshot is not approved for this worksheet")
        for audit in audits:
            store.record_manual_reset(staged["epoch"], audit["cell_code"], audit["report_date"],
                                      audit["previous_value"], audit["replacement_value"])
        expected = copy.deepcopy(matrix["values"])
        marker = {"status": "PENDING", "epoch": staged["epoch"], "fingerprint": staged["fingerprint"]}
        if len(expected) > 100_000:
            raise ValueError("matrix exceeds bounded publication size")
        dimensions = guarded["properties"].get("gridProperties", {})
        managed_width = max(len(expected[0]), len(old_matrix["values"][0]) if old_matrix else 0)
        setup = [{"unmergeCells": {"range": {"sheetId": target.worksheet_id,
            "startRowIndex": 0, "endRowIndex": 3, "startColumnIndex": 0,
            "endColumnIndex": managed_width}}}, {"updateSheetProperties": {"properties": {
            "sheetId": target.worksheet_id, "gridProperties": {
                **cell_grid_capacity(len(expected), len(expected[0]), dimensions),
                "frozenRowCount": 2 if matrix.get("layout_version") == 3 else 1, "frozenColumnCount": 3,
            }}, "fields": "gridProperties(rowCount,columnCount,frozenRowCount,frozenColumnCount)"}}]
        # Stage DB state before any irreversible governed values mutation.
        if staged["status"] == "COMPLETE":
            marker["status"] = "COMPLETE"
            _verify_marker(call(adapter.metadata), marker)
            if _padded(call(adapter.read, len(expected), len(expected[0])), len(expected), len(expected[0])) != expected:
                raise ValueError("previous complete report no longer matches governed snapshot")
        else:
            store.begin_sheet_write(staged["epoch"])
            write_started = True
            call(adapter.batch_update, setup + [_marker_request(target, guarded, marker)] + _status_requests(target, marker))
            for index, request in enumerate(matrix_write_requests(expected, target.worksheet_id, rows_per_request=rows_per_request)):
                call(adapter.batch_update, [request])
                store.confirm_chunk(staged["epoch"], f"rows-{index}")
            if old_matrix and len(old_matrix["values"]) > len(expected):
                blank = [[""] * len(old_matrix["values"][0])]
                clear = matrix_write_requests(blank, target.worksheet_id, start_row=len(expected))[0]
                clear["updateCells"]["range"]["endRowIndex"] = len(old_matrix["values"])
                call(adapter.batch_update, [clear])
            if old_matrix and len(old_matrix["values"][0]) > len(expected[0]):
                call(adapter.batch_update, [{"updateCells": {
                    "range": {"sheetId": target.worksheet_id, "startRowIndex": 0,
                              "endRowIndex": max(len(expected), len(old_matrix["values"])),
                              "startColumnIndex": len(expected[0]), "endColumnIndex": managed_width},
                    "rows": [], "fields": "userEnteredValue,userEnteredFormat,note",
                }}, {"updateDimensionProperties": {"range": {"sheetId": target.worksheet_id,
                    "dimension": "COLUMNS", "startIndex": len(expected[0]), "endIndex": managed_width},
                    "properties": {"pixelSize": 100}, "fields": "pixelSize"}}])
            if _padded(call(adapter.read, len(expected), len(expected[0])), len(expected), len(expected[0])) != expected:
                raise ValueError("governed generation/value/formula readback mismatch")
            _verify_marker(call(adapter.metadata), marker)
        finish = [{"updateSheetProperties": {"properties": {"sheetId": target.worksheet_id,
            "gridProperties": cell_grid_capacity(len(expected), len(expected[0]), dimensions)},
            "fields": "gridProperties(rowCount,columnCount)"}}, {"unmergeCells": {"range": {"sheetId": target.worksheet_id,
            "startRowIndex": 0, "endRowIndex": 2, "startColumnIndex": 0,
            "endColumnIndex": len(expected[0])}}}]
        finish += _format_requests(target, matrix) + _protection_requests(target, matrix, guarded, guard_id)
        marker["status"] = "COMPLETE"
        finish.append(_marker_request(target, call(adapter.metadata), marker))
        finish.extend(_status_requests(target, marker))
        if len(json.dumps({"requests": finish}).encode("utf-8")) > MAX_REQUEST_BYTES:
            raise ValueError("protection/confirmation request exceeds publication size limit")
        call(adapter.batch_update, finish)
        final_metadata = call(adapter.metadata)
        if any(item.get("description", "").startswith(GUARD_PREFIX) for item in final_metadata.get("protectedRanges", [])):
            raise ValueError("temporary protection restoration was not confirmed")
        _verify_final_protections(target, matrix, final_metadata)
        _verify_marker(final_metadata, marker)
        if _padded(call(adapter.read, len(expected), len(expected[0])), len(expected), len(expected[0])) != expected:
            raise ValueError("final generation/formula readback mismatch")
        if staged["status"] != "COMPLETE":
            store.complete(staged["epoch"], verified_fingerprint=staged["fingerprint"])
        store.finish_target_operation(operation_id)
        return {**staged, "status": "COMPLETE"}
    except Exception as exc:
        # Never retry or remove a guard after an unconfirmed external mutation.
        # A dead connection leaves its durable IN_FLIGHT intent for recovery.
        try:
            if staged and write_started:
                store.mark_unknown(staged["epoch"], type(exc).__name__)
            store.finish_target_operation(operation_id, unknown_error=type(exc).__name__)
        except Exception:
            pass
        raise
