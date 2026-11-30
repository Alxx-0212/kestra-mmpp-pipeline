"""Small, bounded Grist REST client. No credentials or response bodies are logged."""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request


MAX_REQUEST_BYTES = 1_000_000
WRITE_BATCH_BYTES = 700_000
# ponytail: keep reads simple and bounded; add date-window pagination if this cap is reached.
MAX_READ_RECORDS = 250_000


class GristAPIError(RuntimeError):
    def __init__(self, method: str, path: str, status: int | None = None):
        self.method = method
        self.path = path
        self.status = status
        suffix = f" HTTP {status}" if status is not None else ""
        super().__init__(f"Grist {method} failed for {path}{suffix}")


class GristMutationUncertain(GristAPIError):
    """The request may have reached Grist, so callers must reconcile before retrying."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


class GristClient:
    def __init__(self, base_url: str, api_key: str, *, timeout: int = 300, opener=None):
        parsed = urllib.parse.urlsplit(base_url.strip())
        if (parsed.scheme not in ("https", "http") or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ValueError("FINPAY_GRIST_BASE_URL must be an HTTPS origin or trusted local URL")
        local_url = parsed.hostname in ("localhost", "127.0.0.1", "::1")
        if parsed.scheme != "https" and not local_url:
            raise ValueError("non-local Grist URLs must use HTTPS")
        if not isinstance(api_key, str) or (not api_key.strip() and not local_url):
            raise ValueError("FINPAY_GRIST_API_KEY is required")
        if type(timeout) is not int or not 1 <= timeout <= 300:
            raise ValueError("Grist request timeout must be between 1 and 300 seconds")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key.strip()
        self.timeout = timeout
        self.opener = opener or urllib.request.build_opener(_NoRedirect())

    @staticmethod
    def _part(value: str) -> str:
        if not isinstance(value, str) or not value or "/" in value or "\\" in value:
            raise ValueError("invalid Grist document or table identifier")
        return urllib.parse.quote(value, safe="")

    def _path(self, document_id: str, suffix: str) -> str:
        return f"/api/docs/{self._part(document_id)}/{suffix.lstrip('/')}"

    def request(self, method: str, path: str, payload=None):
        method = method.upper()
        body = None
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
            if len(body) > MAX_REQUEST_BYTES:
                raise ValueError("Grist API request exceeds this package's 1 MB safety ceiling")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base_url + path, data=body, headers=headers, method=method)
        mutating = method in {"POST", "PUT", "PATCH", "DELETE"}
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            # An HTTP response makes the result known; never expose the body or token.
            raise GristAPIError(method, path, exc.code) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            error = GristMutationUncertain if mutating else GristAPIError
            raise error(method, path) from None
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise GristAPIError(method, path) from None

    def tables(self, document_id: str) -> list[dict]:
        result = self.request("GET", self._path(document_id, "tables"))
        tables = result.get("tables") if isinstance(result, dict) else None
        if not isinstance(tables, list):
            raise GristAPIError("GET", self._path(document_id, "tables"))
        return tables

    def columns(self, document_id: str, table_id: str) -> list[dict]:
        suffix = f"tables/{self._part(table_id)}/columns"
        result = self.request("GET", self._path(document_id, suffix))
        columns = result.get("columns") if isinstance(result, dict) else None
        if not isinstance(columns, list):
            raise GristAPIError("GET", self._path(document_id, suffix))
        return columns

    def list_records(self, document_id: str, table_id: str, filters: dict[str, list] | None = None) -> list[dict]:
        suffix = f"tables/{self._part(table_id)}/records"
        query = {"limit": MAX_READ_RECORDS + 1}
        if filters:
            query["filter"] = json.dumps(filters, ensure_ascii=False, separators=(",", ":"))
        path = self._path(document_id, suffix) + "?" + urllib.parse.urlencode(query)
        result = self.request("GET", path)
        records = result.get("records") if isinstance(result, dict) else None
        if not isinstance(records, list):
            raise GristAPIError("GET", path)
        if len(records) > MAX_READ_RECORDS:
            raise ValueError("Grist read exceeded the bounded record limit")
        return records

    def create_records(self, document_id: str, table_id: str, records: list[dict]) -> int:
        return self._write_chunks(document_id, table_id, "POST", records)

    def update_records(self, document_id: str, table_id: str, records: list[dict]) -> int:
        return self._write_chunks(document_id, table_id, "PATCH", records)

    def delete_records(self, document_id: str, table_id: str, row_ids: list[int]) -> int:
        count = 0
        path = self._path(document_id, f"tables/{self._part(table_id)}/records/delete")
        chunk = []
        for row_id in row_ids:
            if type(row_id) is not int or row_id <= 0:
                raise ValueError("Grist record IDs must be positive integers")
            candidate = chunk + [row_id]
            if len(json.dumps(candidate).encode("utf-8")) > WRITE_BATCH_BYTES and chunk:
                self.request("POST", path, chunk)
                count += len(chunk)
                chunk = [row_id]
            else:
                chunk = candidate
        if chunk:
            self.request("POST", path, chunk)
            count += len(chunk)
        return count

    def _write_chunks(self, document_id: str, table_id: str, method: str, records: list[dict]) -> int:
        path = self._path(document_id, f"tables/{self._part(table_id)}/records")
        chunk, count = [], 0
        for record in records:
            candidate = chunk + [record]
            body = {"records": candidate}
            size = len(json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"))
            if size > WRITE_BATCH_BYTES and chunk:
                self.request(method, path, {"records": chunk})
                count += len(chunk)
                chunk = [record]
                size = len(json.dumps({"records": chunk}, ensure_ascii=False,
                                      separators=(",", ":"), allow_nan=False).encode("utf-8"))
            else:
                chunk = candidate
            if size > WRITE_BATCH_BYTES:
                raise ValueError("one Grist row exceeds the bounded write size")
        if chunk:
            self.request(method, path, {"records": chunk})
            count += len(chunk)
        return count
