from __future__ import annotations

import io
import json
import shutil
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path

from finpay_pipeline_grist.grist_api import (
    MAX_REQUEST_BYTES,
    WRITE_BATCH_BYTES,
    GristAPIError,
    GristClient,
)
from finpay_pipeline_grist.matrix_codec import (
    encode_matrix,
    manual_values_from_tables,
    restore_matrix,
)
from finpay_pipeline_grist.summary_recalc import recalculate_summary_preview
from finpay_pipeline_grist.source_overlay import apply_source_overlay
from finpay_pipeline_grist.tables import (
    TABLES, company_for_cluster, document_for_cluster, validate_company_documents,
    validate_document_schema,
)

TEST_PALETTE = {
    "header": "1F4E78", "white": "FFFFFF", "black": "000000", "grid": "A5B2BF",
    "section": "CCE0F2", "detail": "F6F9FC", "mandiri": "E5EFF9", "cash": "F6EDFC",
    "cash_header": "D1E8CC", "cash_body": "EBF8E8", "sellthru_header": "DBE4FF",
    "sellthru_body": "EFF3FF", "accounting_header": "F9E5B2", "accounting_body": "FFF6D6",
    "stripe": "E5F0FF", "detail_grid": "D8DDE2",
}


class _Response:
    def __init__(self, body=b"{}"):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self):
        return self.body


class _Opener:
    def __init__(self, response=None, error=None):
        self.response = response or _Response()
        self.error = error
        self.requests = []

    def open(self, request, timeout):
        self.requests.append((request, timeout))
        if self.error:
            raise self.error
        return self.response


def _matrix():
    values = [
        ["REPORT DATE", "", "", "", "", ""],
        ["", "", "", "DATE", "DEBET", "KREDIT"],
        ["2026-10-01", "CASH", "MANDIRI", 0, "", ""],
    ]
    return {
        "role": "summary",
        "layout_version": 5,
        "values": values,
        "numeric_preview": [list(row) for row in values],
        "row_keys": ["HEADER:TITLE", "HEADER:COLUMNS", "CASH:cash:MANDIRI"],
        "row_stripes": ["white", "white", "cash"],
        "blocks": [{"cell_code": "412111", "start_column": 4, "end_column": 6}],
        "date_ranges": [{"report_date": "2026-10-01", "start_row": 3, "end_row": 3}],
        "editable_inputs": [{
            "report_date": "2026-10-01", "cell_code": "412111", "row": 3, "column": 4,
            "default": "PENDING NEXT DAY",
        }],
        "style_contract": {
            "schema_version": 1,
            "revision": "test",
            "role": "summary",
            "height": 3,
            "width": 6,
            "widths": [115, 100, 430, 150, 150, 150],
            "merges": [[0, 2, 0, 1], [0, 2, 1, 2], [0, 2, 2, 3], [0, 1, 3, 6]],
            "frozen_rows": 2,
            "frozen_columns": 3,
            "palette": dict(TEST_PALETTE),
        },
    }


def _style_function(matrix, row, column, sections):
    for first, last, left, right in matrix["style_contract"]["merges"]:
        if first <= row < last and left <= column < right and (row, column) != (first, left):
            return None
    return {"background": "FFFFFF", "foreground": "000000", "borders": {}}


class GristAPIClientTests(unittest.TestCase):
    def test_authentication_filter_and_no_offset_record_listing(self):
        opener = _Opener(_Response(json.dumps({"records": []}).encode()))
        client = GristClient("http://localhost:8484", "api-key", opener=opener)
        client.list_records("doc", "FinPayCellRows", {"ClusterId": ["412110"], "Epoch": [3]})
        request, timeout = opener.requests[0]
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)
        self.assertEqual(request.get_header("Authorization"), "Bearer api-key")
        self.assertEqual(json.loads(query["filter"][0]), {"ClusterId": ["412110"], "Epoch": [3]})
        self.assertEqual(query["limit"], ["250001"])
        self.assertNotIn("offset", query)
        self.assertEqual(timeout, 300)

    def test_deletes_use_the_documented_post_endpoint_and_array_body(self):
        opener = _Opener()
        client = GristClient("http://localhost:8484", "api-key", opener=opener)
        self.assertEqual(client.delete_records("doc", "FinPayCellRows", [3, 4]), 2)
        request, _ = opener.requests[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertTrue(request.full_url.endswith("/records/delete"))
        self.assertEqual(json.loads(request.data), [3, 4])

    def test_write_chunks_respect_the_internal_request_budget(self):
        opener = _Opener()
        client = GristClient("http://localhost:8484", "api-key", opener=opener)
        records = [{"fields": {"RecordKey": str(index), "Payload": "x" * 400_000}} for index in range(2)]
        self.assertEqual(client.create_records("doc", "FinPayCellRows", records), 2)
        self.assertEqual(len(opener.requests), 2)
        for request, _ in opener.requests:
            self.assertLessEqual(len(request.data), WRITE_BATCH_BYTES)
            self.assertLess(len(request.data), MAX_REQUEST_BYTES)

    def test_http_error_does_not_expose_response_body_or_api_key(self):
        opener = _Opener(error=urllib.error.HTTPError(
            "https://grist.test", 401, "Unauthorized", {}, io.BytesIO(b"private response"),
        ))
        client = GristClient("https://grist.test", "hidden-key", opener=opener)
        with self.assertRaises(GristAPIError) as raised:
            client.request("GET", "/api/docs/doc/tables")
        self.assertIn("HTTP 401", str(raised.exception))
        self.assertNotIn("private response", str(raised.exception))
        self.assertNotIn("hidden-key", str(raised.exception))


class GristMatrixTests(unittest.TestCase):
    def test_document_preflight_checks_table_columns_and_types(self):
        class Client:
            def tables(self, document_id):
                return [{"id": table_id} for table_id in TABLES]

            def columns(self, document_id, table_id):
                return [{"id": key, "fields": {"type": value}} for key, value in TABLES[table_id].items()]

        self.assertEqual(validate_document_schema(Client(), "doc")["status"], "READY")

        class WrongType(Client):
            def columns(self, document_id, table_id):
                columns = super().columns(document_id, table_id)
                if table_id == "FinPayCellRows":
                    columns[0]["fields"]["type"] = "Numeric"
                return columns

        with self.assertRaisesRegex(ValueError, "incompatible column type"):
            validate_document_schema(WrongType(), "doc")

    def test_round_trip_preserves_layout_styles_and_zero_manual_inputs(self):
        matrix = _matrix()
        meta, rows = encode_matrix(
            matrix, company="MMPP", cluster_id="412110", cluster_alias="PKY",
            epoch=1, style_function=_style_function,
        )
        restored = restore_matrix(meta, rows)
        state = manual_values_from_tables(
            restored,
            [{"id": 1, "fields": {"RecordKey": "412110:2026-10-01:412111:input-1", "ClusterId": "412110",
              "ClusterAlias": "PKY", "Company": "MMPP", "ReportDate": "2026-10-01",
              "CellCode": "412111", "Value": 0, "UpdatedEpoch": 1, "UpdatedAt": "2026-10-01T00:00:00Z"}}],
            [], cluster_id="412110", cluster_alias="PKY", company="MMPP", active_epoch=1,
        )
        self.assertEqual(restored, matrix)
        self.assertEqual(state["effective"], {"2026-10-01": {"412111": 0}})
        self.assertIsNone(json.loads(rows[1]["StyleCodesJson"])[1])
        self.assertNotIn("ManualInputsJson", rows[2])

    def test_reset_epoch_masks_old_input_until_finance_reenters(self):
        matrix = _matrix()
        inputs = [{"id": 1, "fields": {
            "RecordKey": "412110:2026-10-01:412111:input-1", "ClusterId": "412110",
            "ClusterAlias": "PKY", "Company": "MMPP", "ReportDate": "2026-10-01",
            "CellCode": "412111", "Value": 100, "UpdatedEpoch": 0, "UpdatedAt": "old",
        }}]
        reset = [{"id": 2, "fields": {
            "RecordKey": "412110:1:2026-10-01:412111", "ClusterId": "412110",
            "ClusterAlias": "PKY", "Company": "MMPP", "Epoch": 1,
            "ReportDate": "2026-10-01", "CellCode": "412111",
            "PreviousValueJson": "100", "ReplacementValueJson": "null",
        }}]
        state = manual_values_from_tables(
            matrix,
            inputs,
            reset,
            cluster_id="412110", cluster_alias="PKY", company="MMPP", active_epoch=1,
        )
        self.assertEqual(state["effective"], {})

        inputs[0]["fields"]["Value"] = 250
        inputs[0]["fields"]["UpdatedEpoch"] = 1
        state = manual_values_from_tables(
            matrix,
            inputs,
            reset,
            cluster_id="412110", cluster_alias="PKY", company="MMPP", active_epoch=1,
        )
        self.assertEqual(state["effective"], {"2026-10-01": {"412111": 250}})

    def test_append_only_same_cell_edits_resolve_by_grist_record_id(self):
        inputs = []
        for row_id, event, value in ((10, "event-a", 100), (11, "event-b", 250)):
            inputs.append({"id": row_id, "fields": {
                "RecordKey": f"412110:2026-10-01:412111:{event}", "ClusterId": "412110",
                "ClusterAlias": "PKY", "Company": "MMPP", "ReportDate": "2026-10-01",
                "CellCode": "412111", "Value": value, "UpdatedEpoch": 1, "UpdatedAt": "now",
            }})
        state = manual_values_from_tables(
            _matrix(), inputs, [], cluster_id="412110", cluster_alias="PKY",
            company="MMPP", active_epoch=1,
        )
        self.assertEqual(state["effective"], {"2026-10-01": {"412111": 250}})

    def test_late_pre_reset_event_does_not_hide_post_reset_reentry(self):
        inputs = []
        for row_id, event, value, epoch in (
                (1, "old", 100, 0), (3, "late-old", 200, 0), (2, "reentry", 250, 1)):
            inputs.append({"id": row_id, "fields": {
                "RecordKey": f"412110:2026-10-01:412111:{event}", "ClusterId": "412110",
                "ClusterAlias": "PKY", "Company": "MMPP", "ReportDate": "2026-10-01",
                "CellCode": "412111", "Value": value, "UpdatedEpoch": epoch, "UpdatedAt": event,
            }})
        resets = [{"id": 4, "fields": {
            "RecordKey": "412110:1:2026-10-01:412111", "ClusterId": "412110",
            "ClusterAlias": "PKY", "Company": "MMPP", "Epoch": 1,
            "ReportDate": "2026-10-01", "CellCode": "412111",
            "PreviousValueJson": "100", "ReplacementValueJson": "null",
        }}]
        state = manual_values_from_tables(
            _matrix(), inputs, resets, cluster_id="412110", cluster_alias="PKY",
            company="MMPP", active_epoch=1,
        )
        self.assertEqual(state["effective"], {"2026-10-01": {"412111": 250}})

    def test_round_trip_rejects_generated_value_tampering(self):
        meta, rows = encode_matrix(
            _matrix(), company="MMPP", cluster_id="412110", cluster_alias="PKY", epoch=1,
            style_function=_style_function,
        )
        rows[2]["PreviewJson"] = json.dumps(["2026-10-01", "CASH", "MANDIRI", 999, "", ""])
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            restore_matrix(meta, rows)

    def test_active_cell_source_overlay_is_exact_and_idempotent(self):
        repo = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as scratch:
            target = Path(scratch)
            for name in ("classification.py", "cell_calculation.py"):
                shutil.copyfile(repo / "finpay_pipeline" / "cell_format" / name, target / name)
            self.assertFalse(apply_source_overlay(target))
            classification = (target / "classification.py").read_text(encoding="utf-8")
            calculation = (target / "cell_calculation.py").read_text(encoding="utf-8")
            self.assertIn("allow_unknown_disbursement_remarks: bool = False", classification)
            self.assertIn("transaction == 'DISBURSEMENT'", classification)
            self.assertIn("allow_unknown_disbursement_remarks=True", calculation)
            self.assertFalse(apply_source_overlay(target))

    def test_company_routing_fails_closed_for_unknown_clusters(self):
        self.assertEqual(company_for_cluster("412110"), "MMPP")
        self.assertEqual(document_for_cluster("422040", "mmpp-doc", "gmm-doc"), ("GMM", "gmm-doc"))
        with self.assertRaisesRegex(ValueError, "distinct"):
            validate_company_documents("same-doc", "same-doc")
        with self.assertRaises(ValueError):
            company_for_cluster("999999")

    def test_cash_preview_matches_the_mandiri_running_total_rules(self):
        matrix = {
            "role": "summary",
            "layout_version": 5,
            "row_keys": [
                "MANDIRI:net:Total", "CASH:cash:RUNNING TOTAL", "CASH:cash:MANDIRI",
                "CASH:cash:SELISIH", "DETAIL:CASHOUT APOLLO", "MANDIRI:net:Total",
                "CASH:cash:RUNNING TOTAL", "CASH:cash:MANDIRI", "CASH:cash:SELISIH",
                "DETAIL:CASHOUT APOLLO",
            ],
            "date_ranges": [
                {"report_date": "2026-10-01", "start_row": 1, "end_row": 5},
                {"report_date": "2026-10-02", "start_row": 6, "end_row": 10},
            ],
            "blocks": [{"cell_code": "412111", "start_column": 4, "end_column": 6}],
            "numeric_preview": [["", "", "", 0, 0, "", ""] for _ in range(10)],
        }
        matrix["numeric_preview"][0][3] = 100
        matrix["numeric_preview"][5][3] = 200
        matrix["numeric_preview"][9][4] = 150
        preview = recalculate_summary_preview(matrix, {("2026-10-01", "412111"): 0})
        self.assertEqual(preview[1][3], 100)
        self.assertEqual(preview[2][3], 0)
        self.assertEqual(preview[3][4], "PENDING TRANSFER")
        self.assertEqual(preview[6][3], 300)


if __name__ == "__main__":
    unittest.main()
