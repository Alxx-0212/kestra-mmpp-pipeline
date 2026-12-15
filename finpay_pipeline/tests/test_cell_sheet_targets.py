"""Offline coverage for configurable cell-format spreadsheet targets."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from finpay_pipeline.finpay_cluster_cell import bulk_pipeline, pipeline, settings
from finpay_pipeline.finpay_cluster_cell.settings import account_settings, selected_clusters
from finpay_pipeline.finpay_cluster_cell.cell_invoice_sheets import (
    LINKAJA_CELL_HEADER_ROW_COUNT,
    LINKAJA_SHEET_NAME,
    linkaja_cell_header_merge_ranges,
    linkaja_cell_header_values,
)
from finpay_pipeline.finpay_cluster_cell.cell_workflow import make_cell_sheet_client
from finpay_pipeline.finpay_cluster_cell.cell_publication import (
    cell_sheet_publication_error, cell_sheet_validation_error, safe_cell_sheet_error,
)
from finpay_pipeline.finpay_cluster_cell.cell_publication_v2 import ROLES, cell_worksheet_title


CLUSTER = "412110"
ACCOUNT = CLUSTER + "_B"
BASE_ENV = {
    "CELL_FORMAT_WRITER_EMAIL": "writer@example.test",
    "CELL_FORMAT_FINANCE_EMAILS": "finance-a@example.test, finance-b@example.test",
}


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class APIError(Exception):
    def __init__(self, status_code, *, errordict=None, message="synthetic API error"):
        super().__init__(message)
        self.response = SimpleNamespace(status_code=status_code, headers={})
        self.errordict = errordict or {}
        self.error = self.errordict


def _raise_next(failures):
    if failures:
        raise failures.pop(0)


class FakeWorksheet:
    def __init__(self, worksheet_id, title, values=None, *, row_count=1000, column_count=26):
        self.id = worksheet_id
        self.title = title
        self.values = [] if values is None else values
        self.protected_ranges = []
        self.developer_metadata = []
        self.merged_ranges = []
        self.row_count = row_count
        self.column_count = column_count
        self.frozen_row_count = 0

    def get(self, range_name, value_render_option=None):
        if range_name == "A1:ZZ3":
            return self.values[:3]
        return self.values

    def get_all_values(self):
        return [list(row) for row in self.values]


def _linkaja_source_sheet(sheet_id=950):
    worksheet = FakeWorksheet(sheet_id, LINKAJA_SHEET_NAME, linkaja_cell_header_values())
    worksheet.protected_ranges = [{
        "protectedRangeId": sheet_id,
        "description": "FINPAY CELL LINKAJA WIDE SOURCE",
        "range": {"sheetId": sheet_id},
        "warningOnly": False,
        "editors": {"users": ["writer@example.test"], "domainUsersCanEdit": False},
        "unprotectedRanges": [],
    }]
    return worksheet


class FakeHttpClient:
    def __init__(self, request_handler):
        self.request_handler = request_handler

    def request(self, method, url, **kwargs):
        return self.request_handler(method, url, **kwargs)


class FakeWorkbook:
    def __init__(self, spreadsheet_id, title, worksheets=(), permissions=()):
        self.id = spreadsheet_id
        self.title = title
        self._worksheets = list(worksheets)
        self.permissions = list(permissions)
        self.shares = []
        self.add_requests = []
        self.fail_add = None
        self.metadata_failures = []
        self.metadata_calls = 0
        self.permission_failures = []
        self.worksheet_listing_failures = []
        self.worksheet_lookup_failures = []
        self.response_sheet_id = None
        self.duplicate_title_after_add = False
        self.next_sheet_id = 1000
        self.next_protected_range_id = 2000
        self.batch_requests = []
        self.client = FakeHttpClient(self._metadata_request)

    def _metadata_request(self, method, url, **kwargs):
        if method != "get" or url != f"https://www.googleapis.com/drive/v3/files/{self.id}":
            raise AssertionError("unexpected fake Drive metadata request")
        owners = [
            {"emailAddress": item["emailAddress"]}
            for item in self.permissions
            if item.get("role") == "owner" and item.get("emailAddress")
        ]
        return FakeResponse({"id": self.id, "owners": owners})

    def fetch_sheet_metadata(self, params=None):
        _raise_next(self.metadata_failures)
        self.metadata_calls += 1
        owner_emails = {
            item["emailAddress"] for item in self.permissions
            if item.get("role") == "owner" and item.get("emailAddress")
        }
        return {
            "spreadsheetId": self.id,
            "properties": {"title": self.title},
            "sheets": [{
                "properties": {
                    "sheetId": item.id, "title": item.title,
                    "gridProperties": {"rowCount": item.row_count, "columnCount": item.column_count},
                },
                "merges": item.merged_ranges,
                "protectedRanges": [
                    {
                        **protection,
                        "editors": {
                            **protection.get("editors", {}),
                            "users": sorted(set(protection.get("editors", {}).get("users", []))
                                            | owner_emails),
                        },
                    }
                    for protection in item.protected_ranges
                ],
                "developerMetadata": item.developer_metadata,
            }
                       for item in self._worksheets],
        }

    def worksheets(self):
        _raise_next(self.worksheet_listing_failures)
        return list(self._worksheets)

    def get_worksheet_by_id(self, worksheet_id):
        _raise_next(self.worksheet_lookup_failures)
        return next((item for item in self._worksheets if item.id == worksheet_id), None)

    def batch_update(self, body):
        requests = body["requests"]
        self.batch_requests.append(body)
        if self.fail_add == "before":
            self.fail_add = None
            raise TimeoutError("synthetic addSheet timeout")
        replies = []
        for request in requests:
            if "updateSheetProperties" in request:
                properties = request["updateSheetProperties"]["properties"]
                worksheet = next(item for item in self._worksheets if item.id == properties["sheetId"])
                if "title" in properties:
                    worksheet.title = properties["title"]
                grid = properties.get("gridProperties", {})
                worksheet.row_count = grid.get("rowCount", worksheet.row_count)
                worksheet.column_count = grid.get("columnCount", worksheet.column_count)
                worksheet.frozen_row_count = grid.get("frozenRowCount", worksheet.frozen_row_count)
                continue
            if "updateCells" in request:
                update = request["updateCells"]
                sheet_id = update["range"]["sheetId"]
                worksheet = next(item for item in self._worksheets if item.id == sheet_id)
                start_row = update["range"].get("startRowIndex", 0)
                start_column = update["range"].get("startColumnIndex", 0)
                while len(worksheet.values) < start_row + len(update.get("rows", [])):
                    worksheet.values.append([])
                for row_offset, row_data in enumerate(update.get("rows", [])):
                    target = worksheet.values[start_row + row_offset]
                    for column_offset, cell_data in enumerate(row_data.get("values", [])):
                        column = start_column + column_offset
                        while len(target) <= column:
                            target.append("")
                        entered = cell_data.get("userEnteredValue", {})
                        target[column] = next(iter(entered.values()), "")
                continue
            if "addProtectedRange" in request:
                protected = dict(request["addProtectedRange"]["protectedRange"])
                sheet_id = protected["range"]["sheetId"]
                worksheet = next(item for item in self._worksheets if item.id == sheet_id)
                used_ids = {entry["protectedRangeId"] for item in self._worksheets
                            for entry in item.protected_ranges if "protectedRangeId" in entry}
                while self.next_protected_range_id in used_ids:
                    self.next_protected_range_id += 1
                protected["protectedRangeId"] = self.next_protected_range_id
                self.next_protected_range_id += 1
                worksheet.protected_ranges.append(protected)
                continue
            if "updateProtectedRange" in request:
                protected = request["updateProtectedRange"]["protectedRange"]
                protected_id = protected["protectedRangeId"]
                worksheet = next(item for item in self._worksheets
                                 if any(entry.get("protectedRangeId") == protected_id
                                        for entry in item.protected_ranges))
                index = next(i for i, entry in enumerate(worksheet.protected_ranges)
                             if entry.get("protectedRangeId") == protected_id)
                worksheet.protected_ranges[index] = {
                    **worksheet.protected_ranges[index], **protected,
                }
                continue
            if "deleteProtectedRange" in request:
                protected_id = request["deleteProtectedRange"]["protectedRangeId"]
                for worksheet in self._worksheets:
                    worksheet.protected_ranges = [
                        entry for entry in worksheet.protected_ranges
                        if entry.get("protectedRangeId") != protected_id
                    ]
                continue
            if "mergeCells" in request:
                merged = request["mergeCells"]
                worksheet = next(
                    item for item in self._worksheets
                    if item.id == merged["range"]["sheetId"]
                )
                worksheet.merged_ranges.append(merged["range"])
                continue
            if "deleteSheet" in request:
                sheet_id = request["deleteSheet"]["sheetId"]
                self._worksheets = [item for item in self._worksheets if item.id != sheet_id]
                continue
            properties = request["addSheet"]["properties"]
            self.add_requests.append(dict(properties))
            if any(item.title == properties["title"] for item in self._worksheets):
                raise ValueError("duplicate worksheet title")
            worksheet_id = properties.get("sheetId")
            if worksheet_id is None:
                worksheet_id = self.next_sheet_id
                self.next_sheet_id += 1
            if any(item.id == worksheet_id for item in self._worksheets):
                raise ValueError("duplicate worksheet ID")
            grid = properties.get("gridProperties", {})
            self._worksheets.append(FakeWorksheet(
                worksheet_id,
                properties["title"],
                row_count=grid.get("rowCount", 1000),
                column_count=grid.get("columnCount", 26),
            ))
            self._worksheets[-1].frozen_row_count = grid.get("frozenRowCount", 0)
            if self.duplicate_title_after_add:
                self._worksheets.append(FakeWorksheet(worksheet_id + 1, properties["title"]))
            response_id = worksheet_id if self.response_sheet_id is None else self.response_sheet_id
            replies.append({"addSheet": {"properties": {"sheetId": response_id}}})
        if self.fail_add == "after":
            self.fail_add = None
            raise TimeoutError("synthetic addSheet response timeout")
        return {"replies": replies}

    def share(self, email, *, perm_type, role, notify):
        self.shares.append((email, perm_type, role, notify))
        self.permissions.append({"emailAddress": email, "role": role})

    def list_permissions(self):
        _raise_next(self.permission_failures)
        return list(self.permissions)


class FakeClient:
    def __init__(self, workbooks=()):
        self.workbooks = {book.id: book for book in workbooks}
        self.create_calls = []
        self.create_mode = None
        self.next_file_id = 1
        self.drive_queries = []
        self.drive_failures = []
        self.open_failures = []
        self.http_client = FakeHttpClient(self._request)

    def _request(self, method, url, *, params):
        self.drive_queries.append((method, url, dict(params)))
        _raise_next(self.drive_failures)
        title = params["q"].split("'", 2)[1].replace("\\'", "'").replace("\\\\", "\\")
        files = [
            {"id": book.id, "name": book.title, "mimeType": "application/vnd.google-apps.spreadsheet"}
            for book in self.workbooks.values() if book.title == title
        ]
        return FakeResponse({"files": files, "incompleteSearch": False})

    def open_by_key(self, spreadsheet_id):
        _raise_next(self.open_failures)
        return self.workbooks[spreadsheet_id]

    def create(self, title):
        self.create_calls.append(title)
        if self.create_mode == "before":
            raise TimeoutError("synthetic create timeout")
        spreadsheet_id = f"created-{self.next_file_id}"
        self.next_file_id += 1
        workbook = FakeWorkbook(
            spreadsheet_id, title,
            [FakeWorksheet(0, "Sheet1")],
            [{"emailAddress": "writer@example.test", "role": "owner"}],
        )
        self.workbooks[spreadsheet_id] = workbook
        if self.create_mode == "after":
            raise TimeoutError("synthetic create response timeout")
        if self.create_mode == "duplicates":
            duplicate = FakeWorkbook(
                f"created-{self.next_file_id}", title,
                permissions=[{"emailAddress": "writer@example.test", "role": "owner"}],
            )
            self.next_file_id += 1
            self.workbooks[duplicate.id] = duplicate
            raise TimeoutError("synthetic duplicate create outcome")
        return workbook


class MemoryOperationStore:
    def __init__(self, conflicting_targets=()):
        self.operations = {}
        self.operation_errors = {}
        self.conflicting_targets = set(conflicting_targets)

    def assert_cluster_target(self, target_id):
        if target_id is None and self.conflicting_targets:
            raise ValueError("cluster already has Sheet publication history in another workbook")
        if any(existing != target_id for existing in self.conflicting_targets):
            raise ValueError("cluster already has Sheet publication history in another workbook")

    def assert_alive(self):
        return None

    def begin_target_operation(self, operation_id):
        self.operations[operation_id] = "IN_FLIGHT"

    def finish_target_operation(self, operation_id, unknown_error=None):
        self.operations[operation_id] = "UNKNOWN" if unknown_error else "IDLE"
        self.operation_errors[operation_id] = unknown_error


def _configuration(**overrides):
    environment = {**BASE_ENV, "CELL_FORMAT_SPREADSHEET_NAME": "Cell Reports"}
    environment.update(overrides)
    return settings.sheet_configuration(environment)


class CellSheetTargetTests(unittest.TestCase):
    def test_env_values_override_constants_without_creation_capabilities(self):
        with patch.object(settings, "CELL_FORMAT_SPREADSHEET_ID", "constant-id"), \
                patch.object(settings, "CELL_FORMAT_WRITER_EMAIL", "constant@example.test"):
            config = settings.sheet_configuration({
                **BASE_ENV,
                "CELL_FORMAT_SPREADSHEET_NAME": "Cell Reports",
                "CELL_FORMAT_SPREADSHEET_ID": "environment-id",
                "CELL_FORMAT_WRITER_EMAIL": "writer@example.test",
                "CELL_FORMAT_FINANCE_EMAILS": '["one@example.test", "two@example.test"]',
            })
            fallback = settings.sheet_configuration(BASE_ENV)
        self.assertEqual(config.spreadsheet_id, "environment-id")
        self.assertEqual(config.finance_emails, ("one@example.test", "two@example.test"))
        self.assertFalse(hasattr(config, "create_spreadsheet_if_missing"))
        self.assertFalse(hasattr(config, "create_worksheets_if_missing"))
        self.assertFalse(hasattr(config, "restore_missing_published_worksheets"))
        self.assertIsNone(config.worksheet_ids)
        self.assertEqual(fallback.spreadsheet_id, "constant-id")

    def legacy_test_published_worksheet_restore_requires_creation_to_be_enabled(self):
        config = _configuration(CELL_FORMAT_RESTORE_MISSING_PUBLISHED_WORKSHEETS="true")
        self.assertTrue(config.restore_missing_published_worksheets)
        with self.assertRaisesRegex(ValueError, "worksheet creation to be enabled"):
            _configuration(
                CELL_FORMAT_CREATE_SPREADSHEET_IF_MISSING="false",
                CELL_FORMAT_CREATE_WORKSHEETS_IF_MISSING="false",
                CELL_FORMAT_RESTORE_MISSING_PUBLISHED_WORKSHEETS="true",
            )

    def test_explicit_workbook_id_is_opened_by_key_and_title_must_match(self):
        workbook = FakeWorkbook("selected", "Renamed Workbook")
        client = FakeClient([workbook])
        config = _configuration(CELL_FORMAT_SPREADSHEET_ID="selected")
        with self.assertRaisesRegex(ValueError, "exact title"):
            pipeline.resolve_cell_workbook(client, config)
        self.assertEqual(client.drive_queries, [])
        self.assertEqual(client.create_calls, [])

    def test_deferred_workbook_verification_is_combined_with_role_metadata_read(self):
        config = _configuration(CELL_FORMAT_SPREADSHEET_ID="selected")
        worksheets = [
            FakeWorksheet(900 + index, cell_worksheet_title(
                ACCOUNT, role, settings.CELL_FORMAT_NAMING_SCHEME,
            ))
            for index, role in enumerate(ROLES)
        ]
        worksheets.append(_linkaja_source_sheet())
        workbook = FakeWorkbook("selected", config.spreadsheet_name, worksheets)
        client = FakeClient([workbook])

        resolved, spreadsheet_id, created = pipeline.resolve_cell_workbook(
            client, config, verify_metadata=False,
        )
        self.assertIs(resolved, workbook)
        self.assertEqual(spreadsheet_id, "selected")
        self.assertFalse(created)
        self.assertEqual(workbook.metadata_calls, 0)

        targets, metadata, created_roles = pipeline._ensure_cell_targets(
            workbook, CLUSTER, config, create_missing=False,
        )
        self.assertEqual(workbook.metadata_calls, 1)
        self.assertEqual(metadata["properties"]["title"], config.spreadsheet_name)
        self.assertEqual(created_roles, 0)
        self.assertEqual(set(targets), set(ROLES))

    def test_name_only_preflight_needs_no_worksheet_ids_or_google_client(self):
        clusters = selected_clusters("ALL")[:2]
        config = settings.validate_sheet_target_group(
            list(reversed(clusters)),
            environment={**BASE_ENV, "CELL_FORMAT_SPREADSHEET_NAME": "Cell Reports"},
        )
        self.assertIsNone(config.spreadsheet_id)
        self.assertIsNone(config.worksheet_ids)

    def test_daily_and_bulk_range_validation_accept_name_without_tab_ids(self):
        clusters = selected_clusters("ALL")[:2]
        environment = {**BASE_ENV, "CELL_FORMAT_SPREADSHEET_NAME": "Cell Reports"}
        with patch.dict("os.environ", environment, clear=True):
            daily = pipeline.validate_sheet_range(
                settings.REPORTING_START_DATE, settings.REPORTING_START_DATE,
                ", ".join(reversed(clusters)),
            )
            bulk = bulk_pipeline.validate_cell_bulk_sheet_range(
                settings.REPORTING_START_DATE, settings.REPORTING_START_DATE,
                ", ".join(reversed(clusters)),
            )
        self.assertEqual(daily["clusters"], list(clusters))
        self.assertEqual(bulk["clusters"], list(clusters))

    def test_target_configuration_does_not_require_legacy_workbook_id(self):
        configuration = settings.sheet_configuration({
            **BASE_ENV,
            "CELL_FORMAT_SPREADSHEET_ID": "cell-workbook",
        })
        self.assertEqual(configuration.spreadsheet_id, "cell-workbook")
        for value in ("", "not-an-email", "a@example.test,a@example.test"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                settings.sheet_configuration({
                    **BASE_ENV,
                    "CELL_FORMAT_SPREADSHEET_NAME": "Cell Reports",
                    "CELL_FORMAT_FINANCE_EMAILS": value,
                })
        legacy_flags = settings.sheet_configuration({
            **BASE_ENV,
            "CELL_FORMAT_SPREADSHEET_NAME": "Cell Reports",
            "CELL_FORMAT_CREATE_SPREADSHEET_IF_MISSING": "false",
            "CELL_FORMAT_CREATE_WORKSHEETS_IF_MISSING": "false",
        })
        self.assertEqual(legacy_flags.spreadsheet_name, "Cell Reports")

    def test_cluster_selector_trims_sorts_and_rejects_duplicates_or_unknowns(self):
        clusters = selected_clusters("ALL")
        first, second = clusters[:2]
        self.assertEqual(
            selected_clusters(f" {second}, {first} "), tuple(sorted((first, second), key=int)),
        )
        for value in (f"{first},{first}", f"{first},999999", f"{first},", ""):
            with self.subTest(value=value), self.assertRaises(ValueError):
                selected_clusters(value)
        with self.assertRaisesRegex(ValueError, "exactly one cluster"):
            settings.account_settings(f"{first},{second}")

    def test_exact_title_lookup_rejects_duplicates_and_does_not_create(self):
        first = FakeWorkbook("first", "Cell Reports")
        second = FakeWorkbook("second", "Cell Reports")
        client = FakeClient([first, second])
        with self.assertRaisesRegex(ValueError, "multiple Google spreadsheets"):
            pipeline.resolve_cell_workbook(client, _configuration())
        self.assertEqual(client.create_calls, [])
        self.assertTrue(client.drive_queries)
        self.assertIn("drive/v3/files", client.drive_queries[0][1])

    def legacy_test_named_workbook_creation_checks_cluster_history_before_create(self):
        client = FakeClient()
        store = MemoryOperationStore(conflicting_targets={"previous-workbook"})
        with self.assertRaisesRegex(ValueError, "another workbook"):
            pipeline.resolve_cell_workbook(
                client, _configuration(), store, cluster_id=CLUSTER,
            )
        self.assertEqual(client.create_calls, [])
        self.assertEqual(store.operations, {})

    def test_existing_named_workbook_is_reused_without_create_or_share(self):
        workbook = FakeWorkbook(
            "existing", "Cell Reports",
            permissions=[{"emailAddress": "writer@example.test", "role": "owner"}],
        )
        client = FakeClient([workbook])
        resolved, spreadsheet_id, created = pipeline.resolve_cell_workbook(
            client, _configuration(),
        )
        self.assertIs(resolved, workbook)
        self.assertEqual(spreadsheet_id, "existing")
        self.assertFalse(created)
        self.assertEqual(client.create_calls, [])
        self.assertEqual(workbook.shares, [])

    def test_pipeline_read_leaves_retry_individually(self):
        worksheets = [
            FakeWorksheet(
                900 + index,
                cell_worksheet_title(ACCOUNT, role, settings.CELL_FORMAT_NAMING_SCHEME),
            )
            for index, role in enumerate(ROLES)
        ]
        worksheets.append(_linkaja_source_sheet())
        permissions = [
            {"emailAddress": email, "role": "writer"}
            for email in ("writer@example.test", "finance-a@example.test", "finance-b@example.test")
        ]
        permissions.append({"emailAddress": "owner@example.test", "role": "owner"})
        workbook = FakeWorkbook("existing", "Cell Reports", worksheets, permissions)
        workbook.metadata_failures = [APIError(503)]
        workbook.permission_failures = [APIError(429)]
        workbook.worksheet_listing_failures = [APIError(503)]
        workbook.worksheet_lookup_failures = [APIError(500)]
        client = FakeClient([workbook])
        client.drive_failures = [APIError(503)]
        client.open_failures = [APIError(503)]

        with patch("finpay_pipeline.finpay_cluster_cell.cell_publication.time.sleep") as sleep:
            resolved, spreadsheet_id = pipeline._spreadsheet_by_name(client, "Cell Reports")
            pipeline._verify_workbook(resolved, spreadsheet_id, "Cell Reports")
            pipeline._verify_workbook_access(resolved, _configuration())
            targets, _, created_count = pipeline._ensure_cell_targets(
                resolved, CLUSTER, _configuration(CELL_FORMAT_SPREADSHEET_ID="existing"),
                create_missing=False,
            )

        self.assertIs(resolved, workbook)
        self.assertEqual(spreadsheet_id, "existing")
        self.assertEqual(set(targets), set(ROLES))
        self.assertEqual(sleep.call_args_list, [call(2)] * 5)
        self.assertEqual(len(workbook.worksheet_listing_failures), 1)

    def legacy_test_missing_named_workbook_is_created_and_shared_inside_journal(self):
        client, store = FakeClient(), MemoryOperationStore()
        workbook, spreadsheet_id, created = pipeline.resolve_cell_workbook(
            client, _configuration(), store,
        )
        self.assertTrue(created)
        self.assertEqual(spreadsheet_id, workbook.id)
        self.assertEqual(
            workbook.shares,
            [("finance-a@example.test", "user", "writer", False),
             ("finance-b@example.test", "user", "writer", False)],
        )
        self.assertEqual(list(store.operations.values()), ["IDLE"])

    def legacy_test_ambiguous_file_create_does_not_share_a_concurrent_exact_title_match(self):
        client, store = FakeClient(), MemoryOperationStore()
        client.create_mode = "after"
        with self.assertRaisesRegex(RuntimeError, "blocked for operator reconciliation"):
            pipeline.resolve_cell_workbook(client, _configuration(), store)
        self.assertEqual(client.create_calls, ["Cell Reports"])
        self.assertEqual(client.workbooks["created-1"].shares, [])
        self.assertEqual(list(store.operations.values()), ["UNKNOWN"])

    def legacy_test_unresolved_file_create_marks_unknown_and_fails_closed(self):
        client, store = FakeClient(), MemoryOperationStore()
        client.create_mode = "before"
        with self.assertRaisesRegex(RuntimeError, "blocked for operator reconciliation"):
            pipeline.resolve_cell_workbook(client, _configuration(), store)
        self.assertEqual(list(store.operations.values()), ["UNKNOWN"])

        duplicate_client, duplicate_store = FakeClient(), MemoryOperationStore()
        duplicate_client.create_mode = "duplicates"
        with self.assertRaisesRegex(RuntimeError, "blocked for operator reconciliation"):
            pipeline.resolve_cell_workbook(duplicate_client, _configuration(), duplicate_store)
        self.assertEqual(list(duplicate_store.operations.values()), ["UNKNOWN"])

    def legacy_test_disabled_file_creation_fails_without_journal_or_create(self):
        client, store = FakeClient(), MemoryOperationStore()
        config = _configuration(CELL_FORMAT_CREATE_SPREADSHEET_IF_MISSING="false")
        with self.assertRaisesRegex(FileNotFoundError, "creation is disabled"):
            pipeline.resolve_cell_workbook(client, config, store)
        self.assertEqual(client.create_calls, [])
        self.assertEqual(store.operations, {})

    def legacy_test_alias_tabs_are_created_once_then_reused_by_id(self):
        workbook = FakeWorkbook("existing", "Cell Reports", [FakeWorksheet(0, "Sheet1")])
        store = MemoryOperationStore()
        config = _configuration(CELL_FORMAT_SPREADSHEET_ID="existing")
        first_targets, _ = pipeline._resolve_cell_targets(store, workbook, CLUSTER, config, None)
        first_ids = {role: target.worksheet_id for role, target in first_targets.items()}
        self.assertEqual(len(workbook.add_requests), len(ROLES))
        self.assertEqual(len(store.operations), len(ROLES))
        second_targets, _ = pipeline._resolve_cell_targets(store, workbook, CLUSTER, config, None)
        self.assertEqual({role: target.worksheet_id for role, target in second_targets.items()}, first_ids)
        self.assertEqual(len(workbook.add_requests), len(ROLES))

    def legacy_test_populated_existing_alias_blocks_missing_tab_creation(self):
        title = cell_worksheet_title(ACCOUNT, ROLES[0], settings.CELL_FORMAT_NAMING_SCHEME)
        workbook = FakeWorkbook(
            "existing", "Cell Reports", [FakeWorksheet(900, title, [["unmanaged data"]])],
        )
        store = MemoryOperationStore()
        config = _configuration(CELL_FORMAT_SPREADSHEET_ID="existing")
        with self.assertRaisesRegex(ValueError, "unpublished v2 target is not empty"):
            pipeline._resolve_cell_targets(store, workbook, CLUSTER, config, None)
        self.assertEqual(workbook.add_requests, [])
        self.assertEqual(store.operations, {})

    def legacy_test_worksheet_creation_flag_is_independent_from_workbook_creation_flag(self):
        workbook = FakeWorkbook("existing", "Cell Reports")
        store = MemoryOperationStore()
        config = _configuration(
            CELL_FORMAT_SPREADSHEET_ID="existing",
            CELL_FORMAT_CREATE_SPREADSHEET_IF_MISSING="false",
            CELL_FORMAT_CREATE_WORKSHEETS_IF_MISSING="false",
        )
        with self.assertRaisesRegex(FileNotFoundError, "worksheet creation is disabled"):
            pipeline._resolve_cell_targets(store, workbook, CLUSTER, config, None)
        self.assertEqual(workbook.add_requests, [])
        self.assertEqual(store.operations, {})

    def legacy_test_cluster_cannot_fork_publication_history_to_another_workbook(self):
        workbook = FakeWorkbook("new-workbook", "Cell Reports")
        store = MemoryOperationStore(conflicting_targets={"old-workbook"})
        config = _configuration(CELL_FORMAT_SPREADSHEET_ID="new-workbook")
        with self.assertRaisesRegex(ValueError, "another workbook"):
            pipeline._resolve_cell_targets(store, workbook, CLUSTER, config, None)
        self.assertEqual(workbook.add_requests, [])
        self.assertEqual(store.operations, {})

    def legacy_test_configured_missing_alias_tabs_use_the_pinned_sheet_ids(self):
        configured = {ACCOUNT: {role: 701 + index for index, role in enumerate(ROLES)}}
        config = _configuration(
            CELL_FORMAT_SPREADSHEET_ID="existing",
            CELL_FORMAT_WORKSHEET_IDS=json.dumps(configured),
        )
        workbook = FakeWorkbook("existing", "Cell Reports")
        targets, _, created_count = pipeline._ensure_cell_targets(
            workbook, CLUSTER, config, create_missing=False,
        )
        self.assertEqual(
            {role: target.worksheet_id for role, target in targets.items()}, configured[ACCOUNT],
        )
        self.assertEqual([request["sheetId"] for request in workbook.add_requests], list(configured[ACCOUNT].values()))

    def legacy_test_acknowledged_add_retries_transient_readback_once_and_finishes_idle(self):
        workbook = FakeWorkbook("existing", "Cell Reports")
        workbook.worksheet_listing_failures = [APIError(503)]
        store = MemoryOperationStore()

        with patch("finpay_pipeline.finpay_cluster_cell.cell_publication.time.sleep") as sleep:
            worksheet = pipeline._journaled_add_worksheet(
                store, workbook, "MRW", worksheet_id=701,
            )

        self.assertEqual((worksheet.id, worksheet.title), (701, "MRW"))
        self.assertEqual(len(workbook.add_requests), 1)
        self.assertEqual(workbook.add_requests[0]["sheetId"], 701)
        self.assertEqual(list(store.operations.values()), ["IDLE"])
        self.assertEqual(sleep.call_args_list, [call(2)])

    def legacy_test_failed_readback_stays_unknown_and_keeps_class_only_journal_error(self):
        # A leaf read error is journaled directly; an addSheet error is rewrapped first.
        cases = (
            ("permanent", [APIError(403)]),
            ("exhausted", [APIError(503) for _ in range(6)]),
        )
        for label, failures in cases:
            with self.subTest(label=label):
                workbook = FakeWorkbook("existing", "Cell Reports")
                workbook.worksheet_listing_failures = list(failures)
                store = MemoryOperationStore()

                with patch("finpay_pipeline.finpay_cluster_cell.cell_publication.time.sleep"):
                    with self.assertRaises(RuntimeError) as raised:
                        pipeline._journaled_add_worksheet(
                            store, workbook, "MRW", worksheet_id=701,
                        )

                self.assertEqual(len(workbook.add_requests), 1)
                self.assertEqual(list(store.operations.values()), ["UNKNOWN"])
                self.assertEqual(list(store.operation_errors.values()), ["APIError"])
                self.assertEqual(raised.exception.safe_phase, "add_sheet_readback")
                self.assertEqual(
                    safe_cell_sheet_error(raised.exception)["error_types"],
                    ["RuntimeError", "APIError"],
                )

    def legacy_test_create_error_is_rewrapped_as_runtime_error_without_historical_status(self):
        workbook = FakeWorkbook("existing", "Cell Reports")
        workbook.fail_add = "before"
        store = MemoryOperationStore()

        with self.assertRaises(RuntimeError) as raised:
            pipeline._journaled_add_worksheet(store, workbook, "MRW", worksheet_id=701)

        self.assertEqual(len(workbook.add_requests), 1)
        self.assertEqual(list(store.operations.values()), ["UNKNOWN"])
        self.assertEqual(list(store.operation_errors.values()), ["RuntimeError"])
        summary = safe_cell_sheet_error(raised.exception)
        self.assertEqual(summary["error_types"], ["RuntimeError", "RuntimeError", "TimeoutError"])
        self.assertNotIn("http_status", summary)

    def legacy_test_add_sheet_never_adopts_wrong_response_id_or_duplicate_title(self):
        for mode in ("wrong-response-id", "duplicate-title"):
            with self.subTest(mode=mode):
                workbook = FakeWorkbook("existing", "Cell Reports")
                if mode == "wrong-response-id":
                    workbook.response_sheet_id = 702
                else:
                    workbook.duplicate_title_after_add = True
                store = MemoryOperationStore()

                with self.assertRaisesRegex(RuntimeError, "blocked for operator reconciliation"):
                    pipeline._journaled_add_worksheet(
                        store, workbook, "MRW", worksheet_id=701,
                    )

                self.assertEqual(len(workbook.add_requests), 1)
                self.assertEqual(list(store.operations.values()), ["UNKNOWN"])
                self.assertEqual(list(store.operation_errors.values()), ["RuntimeError"])

    def test_safe_sheet_error_summary_is_allowlisted_bounded_and_cycle_safe(self):
        secret = "token=https://private.example.test/path?key=value"
        api_error = APIError(
            503,
            errordict={
                "status": "UNAVAILABLE",
                "errors": [{"reason": "backendError", "message": secret}],
            },
            message=secret,
        )
        outer = RuntimeError(secret)
        outer.safe_phase = "add_sheet_readback"
        outer.__cause__ = api_error
        summary = safe_cell_sheet_error(outer)
        self.assertEqual(summary, {
            "error_types": ["RuntimeError", "APIError"],
            "http_status": 503,
            "api_status": "UNAVAILABLE",
            "api_reason": "backendError",
            "setup_phase": "add_sheet_readback",
        })
        self.assertNotIn(secret, json.dumps(summary))

        chain = [RuntimeError(secret) for _ in range(10)]
        for current, following in zip(chain, chain[1:]):
            current.__cause__ = following
        chain[-1].__cause__ = chain[0]
        bounded = safe_cell_sheet_error(chain[0])
        self.assertEqual(len(bounded["error_types"]), 8)
        self.assertNotIn(secret, json.dumps(bounded))

    def legacy_test_prior_publication_with_missing_tab_fails_before_creation(self):
        workbook = FakeWorkbook("existing", "Cell Reports")
        role_snapshot = {}
        for index, role in enumerate(ROLES):
            title = cell_worksheet_title(ACCOUNT, role, settings.CELL_FORMAT_NAMING_SCHEME)
            worksheet_id = 800 + index
            role_snapshot[role] = {"worksheet_id": worksheet_id, "title": title}
            if role != ROLES[1]:
                workbook._worksheets.append(FakeWorksheet(worksheet_id, title))
        publication = {
            "status": "COMPLETE",
            "snapshot": {
                "schema_version": 2, "spreadsheet_id": workbook.id,
                "worksheets": role_snapshot,
            },
        }
        config = _configuration(CELL_FORMAT_SPREADSHEET_ID="existing")
        store = MemoryOperationStore()
        with self.assertRaisesRegex(ValueError, "committed cell publication worksheet"):
            pipeline._resolve_cell_targets(store, workbook, CLUSTER, config, publication)
        self.assertEqual(workbook.add_requests, [])
        self.assertEqual(store.operations, {})

    def legacy_test_prior_publication_restores_missing_tabs_using_exact_saved_ids(self):
        workbook = FakeWorkbook("existing", "Cell Reports", [FakeWorksheet(0, "Sheet1")])
        role_snapshot = {}
        for index, role in enumerate(ROLES):
            role_snapshot[role] = {
                "worksheet_id": 800 + index,
                "title": cell_worksheet_title(ACCOUNT, role, settings.CELL_FORMAT_NAMING_SCHEME),
            }
        publication = {
            "status": "COMPLETE",
            "snapshot": {
                "schema_version": 2, "spreadsheet_id": workbook.id,
                "worksheets": role_snapshot,
            },
        }
        config = _configuration(
            CELL_FORMAT_SPREADSHEET_ID="existing",
            CELL_FORMAT_RESTORE_MISSING_PUBLISHED_WORKSHEETS="true",
        )
        workbook.worksheet_lookup_failures = [ValueError("stale worksheet lookup")]
        store = MemoryOperationStore()
        restored_roles = set()

        targets, _ = pipeline._resolve_cell_targets(
            store, workbook, CLUSTER, config, publication, restored_roles=restored_roles,
        )

        self.assertEqual(restored_roles, set(ROLES))
        self.assertEqual({role: target.worksheet_id for role, target in targets.items()},
                         {role: item["worksheet_id"] for role, item in role_snapshot.items()})
        self.assertEqual({request["sheetId"] for request in workbook.add_requests},
                         {item["worksheet_id"] for item in role_snapshot.values()})
        self.assertEqual(set(store.operations.values()), {"IDLE"})
        self.assertEqual(len(workbook.worksheet_lookup_failures), 1)

        retry_restored_roles = set()
        pipeline._resolve_cell_targets(
            store, workbook, CLUSTER, config, publication, restored_roles=retry_restored_roles,
        )
        self.assertEqual(retry_restored_roles, set(ROLES))
        self.assertEqual(len(workbook.add_requests), len(ROLES))

    def legacy_test_prior_publication_restore_never_adopts_same_title_with_new_id(self):
        first_title = cell_worksheet_title(ACCOUNT, ROLES[0], settings.CELL_FORMAT_NAMING_SCHEME)
        workbook = FakeWorkbook("existing", "Cell Reports", [FakeWorksheet(999, first_title)])
        role_snapshot = {
            role: {
                "worksheet_id": 800 + index,
                "title": cell_worksheet_title(ACCOUNT, role, settings.CELL_FORMAT_NAMING_SCHEME),
            }
            for index, role in enumerate(ROLES)
        }
        publication = {"status": "COMPLETE", "snapshot": {
            "schema_version": 2, "spreadsheet_id": workbook.id,
            "worksheets": role_snapshot,
        }}
        config = _configuration(
            CELL_FORMAT_SPREADSHEET_ID="existing",
            CELL_FORMAT_RESTORE_MISSING_PUBLISHED_WORKSHEETS="true",
        )
        with self.assertRaisesRegex(ValueError, "different worksheet ID"):
            pipeline._resolve_cell_targets(MemoryOperationStore(), workbook, CLUSTER, config, publication)
        self.assertEqual(workbook.add_requests, [])

    def test_cell_sheet_validation_error_logs_only_allowlisted_reason(self):
        private_detail = "private-workbook-id-123456789"
        error = cell_sheet_validation_error(
            f"committed worksheet {private_detail} is missing",
            "committed_worksheet_missing",
        )
        summary = safe_cell_sheet_error(error)
        self.assertEqual(summary["error_types"], ["ValueError"])
        self.assertEqual(summary["safe_reason"], "committed_worksheet_missing")
        self.assertNotIn(private_detail, json.dumps(summary))

    def test_publication_error_is_non_retryable_after_mutation_and_value_free(self):
        secret_detail = "formula values and private cell payload"
        error = cell_sheet_publication_error(
            secret_detail, "date_block_grid_readback", "date_block_readback_mismatch",
            role="invoice", report_date="2026-10-01", write_attempted=True,
        )

        summary = safe_cell_sheet_error(error, publication=True)

        self.assertEqual(summary["safe_reason"], "date_block_readback_mismatch")
        self.assertEqual(summary["setup_phase"], "date_block_grid_readback")
        self.assertEqual(summary["role"], "invoice")
        self.assertEqual(summary["report_date"], "2026-10-01")
        self.assertTrue(summary["write_attempted"])
        self.assertFalse(summary["retryable_prewrite"])
        self.assertNotIn(secret_detail, json.dumps(summary))

    def test_only_transient_prewrite_errors_are_retryable(self):
        summary = safe_cell_sheet_error(APIError(503), publication=True)
        self.assertFalse(summary["write_attempted"])
        self.assertTrue(summary["retryable_prewrite"])

        error = APIError(503)
        error.write_attempted = True
        summary = safe_cell_sheet_error(error, publication=True)
        self.assertFalse(summary["retryable_prewrite"])

    def legacy_test_ambiguous_add_sheet_reconciles_exact_readback_but_never_retries(self):
        workbook = FakeWorkbook("existing", "Cell Reports")
        workbook.fail_add = "after"
        store = MemoryOperationStore()
        config = _configuration(CELL_FORMAT_SPREADSHEET_ID="existing")
        targets, _ = pipeline._resolve_cell_targets(store, workbook, CLUSTER, config, None)
        self.assertEqual(len(targets), len(ROLES))
        self.assertEqual(len(workbook.add_requests), len(ROLES))
        self.assertEqual(set(store.operations.values()), {"IDLE"})

        failed = FakeWorkbook("failed", "Cell Reports")
        failed.fail_add = "before"
        failed_store = MemoryOperationStore()
        failed_config = _configuration(CELL_FORMAT_SPREADSHEET_ID="failed")
        with self.assertRaisesRegex(RuntimeError, "blocked for operator reconciliation"):
            pipeline._resolve_cell_targets(failed_store, failed, CLUSTER, failed_config, None)
        self.assertEqual(len(failed.add_requests), 1)
        self.assertEqual(list(failed_store.operations.values()), ["UNKNOWN"])

    def test_existing_alias_tabs_are_reused_and_not_shared(self):
        worksheets = [
            FakeWorksheet(
                index + 900,
                cell_worksheet_title(ACCOUNT, role, settings.CELL_FORMAT_NAMING_SCHEME),
            )
            for index, role in enumerate(ROLES)
        ]
        worksheets.append(_linkaja_source_sheet())
        workbook = FakeWorkbook(
            "existing", "Cell Reports", worksheets,
            [{"emailAddress": "writer@example.test", "role": "owner"}],
        )
        config = _configuration(CELL_FORMAT_SPREADSHEET_ID="existing")
        targets, _, created_count = pipeline._ensure_cell_targets(
            workbook, CLUSTER, config, create_missing=False,
        )
        self.assertEqual(
            [targets[role].worksheet_id for role in ROLES],
            [worksheet.id for worksheet in worksheets[:len(ROLES)]],
        )
        self.assertEqual(workbook.add_requests, [])
        self.assertEqual(workbook.shares, [])
        self.assertEqual(created_count, 0)

    def test_blank_linkaja_support_tab_gets_cell_headers_and_display_only_protection(self):
        worksheets = [
            FakeWorksheet(
                index + 900,
                cell_worksheet_title(ACCOUNT, role, settings.CELL_FORMAT_NAMING_SCHEME),
            )
            for index, role in enumerate(ROLES)
        ]
        worksheets.append(FakeWorksheet(950, LINKAJA_SHEET_NAME))
        permissions = [
            {"emailAddress": email, "role": "writer"}
            for email in ("writer@example.test", "finance-a@example.test", "finance-b@example.test")
        ]
        permissions.append({"emailAddress": "owner@example.test", "role": "owner"})
        workbook = FakeWorkbook("existing", "Cell Reports", worksheets, permissions)
        client = FakeClient([workbook])
        environment = {
            **BASE_ENV,
            "CELL_FORMAT_SPREADSHEET_ID": "existing",
            "CELL_FORMAT_SPREADSHEET_NAME": "Cell Reports",
        }

        with patch.dict("os.environ", environment, clear=True):
            result = pipeline.ensure_cell_sheet_targets(
                [CLUSTER], {"client_email": "writer@example.test"},
                sheet_client_factory=lambda credentials, **kwargs: client,
            )

        linkaja = next(item for item in workbook.worksheets() if item.title == LINKAJA_SHEET_NAME)
        self.assertEqual(linkaja.values, linkaja_cell_header_values())
        self.assertEqual(linkaja.column_count, len(linkaja_cell_header_values()[0]))
        self.assertEqual(linkaja.frozen_row_count, LINKAJA_CELL_HEADER_ROW_COUNT)
        self.assertEqual(len(linkaja.merged_ranges), len(linkaja_cell_header_merge_ranges()))
        self.assertEqual(linkaja.protected_ranges[0]["description"],
                         "FINPAY CELL LINKAJA WIDE SOURCE")
        self.assertEqual(result["created_worksheets"], 0)

    def test_existing_wide_linkaja_protection_is_preserved_without_rewriting_data(self):
        values = linkaja_cell_header_values() + [["existing LinkAja data"]]
        worksheet = FakeWorksheet(950, LINKAJA_SHEET_NAME, values)
        worksheet.protected_ranges = [{
            "protectedRangeId": 950,
            "description": "LinkAja protected cell-aware fee summary sheet",
            "range": {"sheetId": 950},
            "warningOnly": False,
            "editors": {"users": ["writer@example.test", "linkaja-writer@example.test"],
                        "domainUsersCanEdit": False},
            "unprotectedRanges": [],
        }]
        workbook = FakeWorkbook("existing", "Cell Reports", [worksheet])
        before = [row[:] for row in worksheet.values]

        metadata, created = pipeline._ensure_linkaja_source_sheet(
            workbook, workbook.fetch_sheet_metadata(), create_missing=False,
            writer_email="writer@example.test",
        )

        self.assertEqual(worksheet.values, before)
        self.assertEqual(created, 0)
        self.assertEqual(workbook.batch_requests, [])
        self.assertEqual(
            [item.get("description") for item in metadata["sheets"][0]["protectedRanges"]],
            ["LinkAja protected cell-aware fee summary sheet"],
        )
        self.assertEqual(workbook.shares, [])

    def test_existing_wide_linkaja_without_lock_fails_closed_without_mutation(self):
        values = linkaja_cell_header_values() + [["existing LinkAja data"]]
        worksheet = FakeWorksheet(950, LINKAJA_SHEET_NAME, values)
        workbook = FakeWorkbook("existing", "Cell Reports", [worksheet])
        before = [row[:] for row in worksheet.values]

        with self.assertRaisesRegex(ValueError, "must already be fully protected"):
            pipeline._ensure_linkaja_source_sheet(
                workbook, workbook.fetch_sheet_metadata(), create_missing=False,
                writer_email="writer@example.test",
            )

        self.assertEqual(worksheet.values, before)
        self.assertEqual(worksheet.protected_ranges, [])
        self.assertEqual(workbook.batch_requests, [])
        self.assertEqual(workbook.shares, [])

    def test_incompatible_linkaja_sheet_fails_closed_without_rewriting_data(self):
        old_values = [["REPORT DATE", "OLD CLUSTER BLOCK", "OLD FEE"]]
        worksheets = [FakeWorksheet(950, LINKAJA_SHEET_NAME, [row[:] for row in old_values])]
        permissions = [
            {"emailAddress": email, "role": "writer"}
            for email in ("writer@example.test", "finance-a@example.test", "finance-b@example.test")
        ]
        permissions.append({"emailAddress": "owner@example.test", "role": "owner"})
        workbook = FakeWorkbook("existing", "Cell Reports", worksheets, permissions)
        client = FakeClient([workbook])
        environment = {
            **BASE_ENV,
            "CELL_FORMAT_SPREADSHEET_ID": "existing",
            "CELL_FORMAT_SPREADSHEET_NAME": "Cell Reports",
        }

        with patch.dict("os.environ", environment, clear=True):
            with self.assertRaisesRegex(ValueError, "cell header"):
                pipeline.ensure_cell_sheet_targets(
                    [CLUSTER], {"client_email": "writer@example.test"},
                    sheet_client_factory=lambda credentials, **kwargs: client,
                )

        linkaja = next(item for item in workbook.worksheets() if item.title == LINKAJA_SHEET_NAME)
        self.assertEqual(linkaja.values, old_values)
        self.assertEqual(workbook.batch_requests, [])

    def test_name_only_target_preflight_creates_workbook_and_exact_role_tabs(self):
        client = FakeClient()
        environment = {
            **BASE_ENV,
            "CELL_FORMAT_SPREADSHEET_NAME": "Cell Reports",
        }
        with patch.dict("os.environ", environment, clear=True):
            result = pipeline.ensure_cell_sheet_targets(
                [CLUSTER], {"client_email": "writer@example.test"},
                sheet_client_factory=lambda credentials, **kwargs: client,
            )
        self.assertEqual(client.create_calls, ["Cell Reports"])
        workbook = client.workbooks[result["spreadsheet_id"]]
        self.assertTrue(result["created_workbook"])
        self.assertEqual(result["created_worksheets"], len(ROLES) + 1)
        self.assertEqual(
            {item.title for item in workbook.worksheets()},
            {cell_worksheet_title(ACCOUNT, role, settings.CELL_FORMAT_NAMING_SCHEME)
             for role in ROLES} | {LINKAJA_SHEET_NAME},
        )
        linkaja_sheet = next(item for item in workbook.worksheets()
                             if item.title == LINKAJA_SHEET_NAME)
        self.assertEqual(linkaja_sheet.values, linkaja_cell_header_values())
        self.assertEqual(linkaja_sheet.column_count, len(linkaja_cell_header_values()[0]))
        self.assertEqual(linkaja_sheet.frozen_row_count, LINKAJA_CELL_HEADER_ROW_COUNT)
        self.assertEqual(linkaja_sheet.protected_ranges[0]["editors"]["users"],
                         ["writer@example.test"])
        self.assertEqual(workbook.shares, [
            ("finance-a@example.test", "user", "writer", False),
            ("finance-b@example.test", "user", "writer", False),
        ])

    def test_create_response_timeout_reconciles_one_exact_name(self):
        client = FakeClient()
        client.create_mode = "after"
        environment = {**BASE_ENV, "CELL_FORMAT_SPREADSHEET_NAME": "Cell Reports"}
        with patch.dict("os.environ", environment, clear=True):
            result = pipeline.ensure_cell_sheet_targets(
                [CLUSTER], {"client_email": "writer@example.test"},
                sheet_client_factory=lambda credentials, **kwargs: client,
            )
        workbook = client.workbooks[result["spreadsheet_id"]]
        self.assertTrue(result["created_workbook"])
        self.assertEqual(client.create_calls, ["Cell Reports"])
        self.assertEqual(len(workbook.shares), 2)
        self.assertEqual(result["validated_roles"], len(ROLES))
        self.assertEqual(result["created_worksheets"], len(ROLES) + 1)

    def test_ambiguous_duplicate_file_creation_fails_before_tab_provisioning(self):
        client = FakeClient()
        client.create_mode = "duplicates"
        environment = {**BASE_ENV, "CELL_FORMAT_SPREADSHEET_NAME": "Cell Reports"}
        with patch.dict("os.environ", environment, clear=True):
            with self.assertRaisesRegex(RuntimeError, "spreadsheet creation outcome is ambiguous"):
                pipeline.ensure_cell_sheet_targets(
                    [CLUSTER], {"client_email": "writer@example.test"},
                    sheet_client_factory=lambda credentials, **kwargs: client,
                )
        self.assertEqual(client.create_calls, ["Cell Reports"])
        self.assertTrue(all(not workbook.shares for workbook in client.workbooks.values()))
        self.assertTrue(all(not workbook.add_requests for workbook in client.workbooks.values()))

    def test_new_workbook_honors_configured_role_ids_and_removes_default_tab(self):
        client = FakeClient()
        environment = {
            **BASE_ENV,
            "CELL_FORMAT_SPREADSHEET_NAME": "Cell Reports",
            "CELL_FORMAT_WORKSHEET_IDS": json.dumps({
                ACCOUNT: {role: 900 + index for index, role in enumerate(ROLES)},
            }),
        }
        with patch.dict("os.environ", environment, clear=True):
            result = pipeline.ensure_cell_sheet_targets(
                [CLUSTER], {"client_email": "writer@example.test"},
                sheet_client_factory=lambda credentials, **kwargs: client,
            )
        workbook = client.workbooks[result["spreadsheet_id"]]
        self.assertEqual(
            {sheet.title: sheet.id for sheet in workbook.worksheets()},
            {cell_worksheet_title(ACCOUNT, role, settings.CELL_FORMAT_NAMING_SCHEME): 900 + index
             for index, role in enumerate(ROLES)} | {LINKAJA_SHEET_NAME: 1000},
        )
        self.assertNotIn("Sheet1", {sheet.title for sheet in workbook.worksheets()})

    def test_existing_target_preflight_adds_only_missing_role_tabs_without_sharing(self):
        worksheets = [
            FakeWorksheet(
                index + 900,
                cell_worksheet_title(ACCOUNT, role, settings.CELL_FORMAT_NAMING_SCHEME),
            )
            for index, role in enumerate(ROLES[:-1])
        ]
        worksheets.append(_linkaja_source_sheet())
        permissions = [
            {"emailAddress": email, "role": "writer"}
            for email in ("writer@example.test", "finance-a@example.test", "finance-b@example.test")
        ]
        workbook = FakeWorkbook("existing", "Cell Reports", worksheets, permissions)
        client = FakeClient([workbook])
        environment = {
            **BASE_ENV,
            "CELL_FORMAT_SPREADSHEET_ID": "existing",
            "CELL_FORMAT_SPREADSHEET_NAME": "Cell Reports",
            "CELL_FORMAT_WORKSHEET_IDS": json.dumps({
                ACCOUNT: {role: 900 + index for index, role in enumerate(ROLES)},
            }),
        }
        with patch.dict("os.environ", environment, clear=True):
            result = pipeline.ensure_cell_sheet_targets(
                [CLUSTER], {"client_email": "writer@example.test"},
                sheet_client_factory=lambda credentials, **kwargs: client,
            )
        self.assertEqual(result["validated_roles"], len(ROLES))
        self.assertEqual(client.create_calls, [])
        self.assertEqual(len(workbook.add_requests), 1)
        self.assertFalse(result["created_workbook"])
        self.assertEqual(result["created_worksheets"], 1)
        self.assertEqual(workbook.shares, [])

    def test_missing_pinned_workbook_fails_closed_without_name_fallback_or_create(self):
        client = FakeClient()
        environment = {
            **BASE_ENV,
            "CELL_FORMAT_SPREADSHEET_ID": "pinned-workbook",
            "CELL_FORMAT_SPREADSHEET_NAME": "Cell Reports",
        }
        with patch.dict("os.environ", environment, clear=True):
            with self.assertRaises(KeyError):
                pipeline.ensure_cell_sheet_targets(
                    [CLUSTER], {"client_email": "writer@example.test"},
                    sheet_client_factory=lambda credentials, **kwargs: client,
                )
        self.assertEqual(client.create_calls, [])
        self.assertEqual(client.drive_queries, [])

    def test_invalid_multi_account_worksheet_map_fails_before_workbook_creation(self):
        client_factory = Mock()
        pky_ids = {role: 900 + index for index, role in enumerate(ROLES)}
        mrw_account, _ = account_settings("422010")
        base_environment = {
            **BASE_ENV,
            "CELL_FORMAT_SPREADSHEET_NAME": "Cell Reports",
        }
        with self.subTest(case="missing account"):
            with patch.dict("os.environ", {
                **base_environment,
                "CELL_FORMAT_WORKSHEET_IDS": json.dumps({ACCOUNT: pky_ids}),
            }, clear=True):
                with self.assertRaisesRegex(ValueError, "missing a selected account"):
                    pipeline.ensure_cell_sheet_targets(
                        [CLUSTER, "422010"], {"client_email": "writer@example.test"},
                        sheet_client_factory=client_factory,
                    )
        with self.subTest(case="duplicate IDs across accounts"):
            with patch.dict("os.environ", {
                **base_environment,
                "CELL_FORMAT_WORKSHEET_IDS": json.dumps({
                    ACCOUNT: pky_ids,
                    mrw_account: dict(pky_ids),
                }),
            }, clear=True):
                with self.assertRaisesRegex(ValueError, "unique across clusters"):
                    pipeline.ensure_cell_sheet_targets(
                        [CLUSTER, "422010"], {"client_email": "writer@example.test"},
                        sheet_client_factory=client_factory,
                    )
        client_factory.assert_not_called()

    def test_existing_workbook_access_requires_writer_and_all_finance_editors(self):
        workbook = FakeWorkbook(
            "existing", "Cell Reports",
            permissions=[{"emailAddress": "writer@example.test", "role": "owner"}],
        )
        with self.assertRaisesRegex(PermissionError, "sharing was not changed"):
            pipeline._verify_workbook_access(workbook, _configuration())
        self.assertEqual(workbook.shares, [])

    def test_client_adds_drive_file_scope_only_for_destination_provisioning(self):
        with patch("google.oauth2.service_account.Credentials.from_service_account_info") as credentials, \
                patch("google.auth.transport.requests.AuthorizedSession"), \
                patch("requests.adapters.HTTPAdapter"), patch("gspread.Client"):
            make_cell_sheet_client({"client_email": "writer@example.test"})
            read_scopes = credentials.call_args.kwargs["scopes"]
            make_cell_sheet_client({"client_email": "writer@example.test"}, include_drive_file=True)
            create_scopes = credentials.call_args.kwargs["scopes"]
        self.assertIn("https://www.googleapis.com/auth/spreadsheets", read_scopes)
        self.assertIn("https://www.googleapis.com/auth/drive.metadata.readonly", read_scopes)
        self.assertNotIn("https://www.googleapis.com/auth/drive.file", read_scopes)
        self.assertIn("https://www.googleapis.com/auth/drive.file", create_scopes)


if __name__ == "__main__":
    unittest.main()
