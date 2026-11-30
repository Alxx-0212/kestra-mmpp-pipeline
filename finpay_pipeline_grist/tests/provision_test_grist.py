"""Create two disposable local Grist documents for the synthetic workflow smoke."""
from __future__ import annotations

import os
import base64
import urllib.parse
from pathlib import Path

from finpay_pipeline_grist.grist_api import GristClient
from finpay_pipeline_grist.tables import TABLES, validate_document_schema


BASE_URL = "http://127.0.0.1:18485/o/finpay-grist-test"


def _list_workspaces(client: GristClient) -> list[dict]:
    result = client.request("GET", "/api/orgs/current/workspaces")
    workspaces = result.get("workspaces") if isinstance(result, dict) else result
    if not isinstance(workspaces, list) or not workspaces:
        raise RuntimeError("Local Grist has no writable test workspace")
    return workspaces


def _document_id(result) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        value = result.get("docId") or result.get("id")
        if isinstance(value, str) and value:
            return value
    raise RuntimeError("Grist did not return a document ID")


def _ensure_document(client: GristClient, workspace_id, name: str) -> str:
    for workspace in _list_workspaces(client):
        for document in workspace.get("docs", []):
            if document.get("name") == name:
                return _document_id(document)
    path = f"/api/workspaces/{urllib.parse.quote(str(workspace_id), safe='')}/docs"
    return _document_id(client.request("POST", path, {"name": name, "isPinned": False}))


def _ensure_tables(client: GristClient, document_id: str) -> None:
    existing = {item.get("id") for item in client.tables(document_id)}
    tables = []
    for table_id, columns in TABLES.items():
        if table_id in existing:
            continue
        tables.append({
            "id": table_id,
            "columns": [
                {"id": column_id, "fields": {"label": column_id, "type": column_type}}
                for column_id, column_type in columns.items()
            ],
        })
    if tables:
        client.request("POST", client._path(document_id, "tables"), {"tables": tables})
    validate_document_schema(client, document_id)


def _test_api_key() -> str:
    raw = os.environ.get("FINPAY_GRIST_TEST_API_KEY", "").strip()
    if raw:
        return raw
    secret_file = Path(__file__).with_name("kestra-test.env")
    if not secret_file.is_file():
        raise RuntimeError("Create tests/kestra-test.env with the local test API-key secret before provisioning")
    for line in secret_file.read_text(encoding="utf-8").splitlines():
        if line.startswith("SECRET_FINPAY_GRIST_TEST_API_KEY="):
            encoded = line.partition("=")[2].strip()
            try:
                return base64.b64decode(encoded, validate=True).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                raise RuntimeError("Local test API-key secret is not valid base64") from None
    raise RuntimeError("Local test API-key secret is missing from tests/kestra-test.env")


def main() -> None:
    api_key = _test_api_key()
    if not api_key:
        raise RuntimeError("A local Grist API key is required for document provisioning")
    client = GristClient(BASE_URL, api_key, timeout=60)
    workspaces = _list_workspaces(client)
    workspace_id = workspaces[0].get("id")
    if workspace_id is None:
        raise RuntimeError("Local Grist workspace ID is unavailable")
    documents = {}
    for company in ("MMPP", "GMM"):
        name = f"FinPay {company} Synthetic Test"
        document_id = _ensure_document(client, workspace_id, name)
        _ensure_tables(client, document_id)
        documents[company] = document_id
    print("MMPP_DOC_ID=" + documents["MMPP"])
    print("GMM_DOC_ID=" + documents["GMM"])


if __name__ == "__main__":
    main()
