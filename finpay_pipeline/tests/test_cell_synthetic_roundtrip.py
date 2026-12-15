"""Synthetic cell persist-then-publish verification with disposable PostgreSQL."""
from __future__ import annotations

import ipaddress
import os
import re
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from finpay_pipeline.finpay_cluster_cell import persist_cell_day, preprocess_cell_day, publish_cell_sheets
from finpay_pipeline.finpay_cluster_cell.cell_database import CELL_MIGRATION, CellDatabaseTarget
from finpay_pipeline.finpay_cluster_cell.cell_invoice_sheets import (
    LINKAJA_SHEET_NAME, linkaja_cell_header_values,
)
from finpay_pipeline.finpay_cluster_cell.cell_publication import CellWorksheetTarget
from finpay_pipeline.finpay_cluster_cell.cell_publication_v2 import ROLES, cell_worksheet_title
from finpay_pipeline.finpay_cluster_cell.settings import (
    CELL_FORMAT_NAMING_SCHEME, account_settings,
)
from finpay_pipeline.tests.test_cell_date_writer import FakeSpreadsheet
from finpay_pipeline.tests.test_cell_format_pipeline import source_bundle


DSN_ENV = "FINPAY_CELL_SYNTHETIC_DSN"
DB_ENV = "FINPAY_CELL_SYNTHETIC_DATABASE"
USER_ENV = "FINPAY_CELL_SYNTHETIC_USER"
CLUSTER = "412110"
REPORT_DATE = "2026-10-01"
SPREADSHEET_ID = "synthetic-cell-roundtrip-workbook"
SPREADSHEET_NAME = "Synthetic Cell Roundtrip"
WRITER_EMAIL = "writer@example.test"
FINANCE_EMAIL = "finance@example.test"


def _connection_identity(dsn: str, database: str, user: str) -> None:
    settings = conninfo_to_dict(dsn)
    if (settings.get("dbname") != database or settings.get("user") != user
            or settings.get("host") not in ("127.0.0.1", "localhost")
            or settings.get("port") != "5432"):
        raise RuntimeError("synthetic roundtrip refused an unapproved database identity")
    hostaddr = settings.get("hostaddr")
    if hostaddr:
        try:
            addresses = [ipaddress.ip_address(item.strip()) for item in hostaddr.split(",")]
        except ValueError as exc:
            raise RuntimeError("synthetic roundtrip refused a non-loopback database target") from exc
        if not addresses or any(not address.is_loopback for address in addresses):
            raise RuntimeError("synthetic roundtrip refused a non-loopback database target")


class _LinkAjaWorksheet:
    def __init__(self):
        self.values = linkaja_cell_header_values()

    def get(self, a1_range):
        if a1_range != "A1:ZZ3":
            raise AssertionError(f"unexpected synthetic LinkAja read: {a1_range}")
        return [row[:] for row in self.values]


class _CellWorkbook(FakeSpreadsheet):
    def __init__(self):
        account, _ = account_settings(CLUSTER)
        targets = {
            role: CellWorksheetTarget(
                role, SPREADSHEET_ID, 1100 + index,
                cell_worksheet_title(account, role, CELL_FORMAT_NAMING_SCHEME),
                WRITER_EMAIL, (FINANCE_EMAIL,), CELL_FORMAT_NAMING_SCHEME,
            )
            for index, role in enumerate(ROLES)
        }
        super().__init__(targets, {role: [] for role in ROLES})
        self.id = SPREADSHEET_ID
        self.title = SPREADSHEET_NAME
        self.linkaja_sheet_id = 1199
        self.linkaja_worksheet = _LinkAjaWorksheet()
        self.linkaja_protection = {
            "protectedRangeId": self.linkaja_sheet_id,
            "description": "FINPAY CELL LINKAJA WIDE SOURCE",
            "range": {"sheetId": self.linkaja_sheet_id},
            "warningOnly": False,
            "editors": {"users": [WRITER_EMAIL], "domainUsersCanEdit": False},
            "unprotectedRanges": [],
        }

    def fetch_sheet_metadata(self, params=None):
        metadata = super().fetch_sheet_metadata(params)
        metadata["properties"] = {"title": self.title}
        metadata["sheets"].append({
            "properties": {
                "sheetId": self.linkaja_sheet_id,
                "title": LINKAJA_SHEET_NAME,
                "gridProperties": {
                    "rowCount": 1000,
                    "columnCount": max(map(len, self.linkaja_worksheet.values)),
                },
            },
            "protectedRanges": [self.linkaja_protection],
            "merges": [],
        })
        return metadata

    def get_worksheet_by_id(self, worksheet_id):
        return self.linkaja_worksheet if worksheet_id == self.linkaja_sheet_id else None


class _FakeGoogleClient:
    def __init__(self, workbook):
        self.workbook = workbook

    def open_by_key(self, spreadsheet_id):
        if spreadsheet_id != self.workbook.id:
            raise AssertionError("synthetic publisher attempted to open an unexpected workbook")
        return self.workbook


@unittest.skipUnless(os.environ.get(DSN_ENV), f"requires an isolated disposable DB in {DSN_ENV}")
class CellSyntheticRoundtripTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = os.environ[DSN_ENV]
        cls.database = os.environ.get(DB_ENV, "")
        cls.user = os.environ.get(USER_ENV, "")
        if (not re.fullmatch(r"finpay_synthetic_[0-9a-f]{12}", cls.database)
                or not re.fullmatch(r"finpay_synthetic_user_[0-9a-f]{12}", cls.user)
                or cls.user.removeprefix("finpay_synthetic_user_")
                != cls.database.removeprefix("finpay_synthetic_")):
            raise RuntimeError("synthetic roundtrip requires a unique generated database and role")
        _connection_identity(cls.dsn, cls.database, cls.user)

        with psycopg.connect(cls.dsn, hostaddr="127.0.0.1") as connection:
            identity = connection.execute(
                "SELECT current_database(), current_user, current_setting('server_version_num')::int",
            ).fetchone()
        if identity != (cls.database, cls.user, 180004):
            raise RuntimeError("synthetic roundtrip requires its guarded PostgreSQL 18.4 target")

        cls.schema = "synthetic_roundtrip_" + uuid.uuid4().hex[:16]
        cls.addClassCleanup(cls._drop_schema)
        with psycopg.connect(cls.dsn, hostaddr="127.0.0.1", autocommit=True) as connection:
            connection.execute(
                sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(cls.schema)),
            )
            connection.execute(
                sql.SQL("SET search_path TO {}").format(sql.Identifier(cls.schema)),
            )
            connection.execute(CELL_MIGRATION.read_text(encoding="utf-8"), prepare=False)
        cls.target = CellDatabaseTarget(
            "127.0.0.1", 5432, cls.database, cls.schema, cls.user,
        )

    @classmethod
    def _drop_schema(cls):
        if not getattr(cls, "schema", None):
            return
        _connection_identity(cls.dsn, cls.database, cls.user)
        with psycopg.connect(cls.dsn, hostaddr="127.0.0.1", autocommit=True) as connection:
            identity = connection.execute(
                "SELECT current_database(), current_user, current_setting('server_version_num')::int",
            ).fetchone()
            if identity != (cls.database, cls.user, 180004):
                raise RuntimeError("synthetic roundtrip cleanup refused a changed database target")
            connection.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(cls.schema)),
            )

    def test_preprocess_persist_to_postgres_then_publish_to_fake_sheets(self):
        workbook = _CellWorkbook()
        client = _FakeGoogleClient(workbook)
        expected_cells = len(account_settings(CLUSTER)[1])
        sheet_environment = {
            "CELL_FORMAT_SPREADSHEET_ID": SPREADSHEET_ID,
            "CELL_FORMAT_SPREADSHEET_NAME": SPREADSHEET_NAME,
            "CELL_FORMAT_WRITER_EMAIL": WRITER_EMAIL,
            "CELL_FORMAT_FINANCE_EMAILS": FINANCE_EMAIL,
        }

        with tempfile.TemporaryDirectory(prefix="finpay-cell-roundtrip-") as temporary:
            root = Path(temporary)
            source, source_sha256 = source_bundle(root, REPORT_DATE)
            prepared = root / "cell_prepared.json"
            prep_result = preprocess_cell_day(
                str(source), source_sha256, REPORT_DATE, CLUSTER, str(prepared),
            )

            with patch.dict(os.environ, sheet_environment, clear=False):
                persisted = persist_cell_day(
                    str(prepared), prep_result["prepared_sha256"],
                    database_password="synthetic-only", target=self.target,
                )
                self.assertEqual(persisted["status"], "PERSISTED")
                self.assertEqual(persisted["selected_cells"], expected_cells)

                with psycopg.connect(self.dsn, hostaddr="127.0.0.1") as connection:
                    connection.execute(
                        sql.SQL("SET search_path TO {}").format(sql.Identifier(self.schema)),
                    )
                    current, sources, ledger, calculations = connection.execute("""
                        SELECT
                            (SELECT count(*) FROM finpay_cell_current_v1),
                            (SELECT count(*) FROM finpay_cell_sources_v1),
                            (SELECT count(*) FROM finpay_cell_ledger_v1),
                            (SELECT count(*) FROM finpay_cell_calculations_v1)
                    """).fetchone()
                self.assertEqual((current, sources, ledger, calculations),
                                 (expected_cells, expected_cells, expected_cells, expected_cells))

                published = publish_cell_sheets(
                    REPORT_DATE, CLUSTER, database_password="synthetic-only",
                    credentials_info={"client_email": WRITER_EMAIL}, target=self.target,
                    sheet_client_factory=lambda credentials: client,
                )

        self.assertEqual(published["report_date"], REPORT_DATE)
        self.assertEqual(published["roles"], list(ROLES))
        self.assertGreater(published["http_write_batches"], 0)
        summary_rows = [
            row for row in workbook.rows["summary"]
            if row and row[0] == REPORT_DATE
        ]
        self.assertTrue(summary_rows)
        self.assertTrue(any(100 in row for row in summary_rows))
        self.assertTrue(any(
            "updateCells" in request
            for batch in workbook.batches for request in batch
        ))


if __name__ == "__main__":
    unittest.main()
