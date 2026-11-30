"""Publish the existing cell-format matrices to company-scoped Grist documents."""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

from psycopg import sql

from finpay_pipeline.cell_calculation import build_cluster_report
from finpay_pipeline.cell_contracts import business_date, fingerprint
from finpay_pipeline.cell_database import cell_publication_session
from finpay_pipeline.cell_format.pipeline import (
    HANDOFF_SCHEMA_VERSION,
    MAX_HANDOFF_BYTES,
    _validate_handoff,
    _verify_handoff_history,
    _facts,
)
from finpay_pipeline.cell_format.settings import database_target, expand_cell_range
from finpay_pipeline.cell_publication_v2 import (
    ROLES,
    _require_unchanged_source_prefix,
    _source_calculation_history,
    build_cell_cluster_matrices_v2,
    mark_cell_date_saldo_unverified,
    merge_cell_date_matrix,
    merge_cell_suffix,
    preserve_cell_date_saldo_chain,
)
from finpay_pipeline.cell_sheets import mandiri_reset_dates

from .grist_api import GristAPIError, GristClient
from .matrix_codec import (
    encode_matrix,
    manual_values_from_tables,
    restore_matrix,
)
from .summary_recalc import recalculate_summary_preview
from .tables import (
    ALIAS_BY_CLUSTER,
    company_for_cluster,
    document_for_cluster,
    validate_company_documents,
    validate_document_schema,
)


TABLE_BATCHES = "FinPayCellBatches"
TABLE_MATRICES = "FinPayCellMatrices"
TABLE_ROWS = "FinPayCellRows"
TABLE_INPUTS = "FinPayCellInputs"
TABLE_RESETS = "FinPayCellResets"
LOG = logging.getLogger("finpay_pipeline_grist")


class GristActiveSnapshotError(RuntimeError):
    """Active Grist rows are inconsistent; do not unlock edits or publish over them."""


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _fields(record: dict) -> dict:
    value = record.get("fields")
    if not isinstance(value, dict):
        raise ValueError("Grist returned a malformed record")
    return value


def _flatten_manual_values(nested: dict[str, dict[str, int]]) -> dict[tuple[str, str], int]:
    return {
        (report_date, cell_code): value
        for report_date, cells in nested.items()
        for cell_code, value in cells.items()
    }


def _read_handoff(path: str, expected_sha256: str) -> dict:
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256 or ""):
        raise ValueError("cell handoff checksum is invalid")
    source = Path(path)
    if not source.is_file() or source.stat().st_size > MAX_HANDOFF_BYTES:
        raise ValueError("cell handoff is missing or exceeds the bounded size")
    raw = source.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("cell handoff checksum mismatch")

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("cell handoff contains a duplicate JSON key")
            result[key] = value
        return result

    handoff = json.loads(raw, object_pairs_hook=unique_object)
    if not isinstance(handoff, dict) or handoff.get("schema_version") != HANDOFF_SCHEMA_VERSION:
        raise ValueError("unsupported cell handoff schema")
    return handoff


def _client(base_url: str, api_key: str) -> GristClient:
    return GristClient(base_url, api_key, timeout=300)


def validate_grist_targets(start_date: str, end_date: str, cluster_id: str, *,
                           base_url: str, api_key: str, mmpp_document_id: str,
                           gmm_document_id: str) -> dict:
    validate_company_documents(mmpp_document_id, gmm_document_id)
    runs = expand_cell_range(start_date, end_date, cluster_id)
    docs = {}
    for run in runs:
        company, document_id = document_for_cluster(
            run["cluster_id"], mmpp_document_id, gmm_document_id,
        )
        docs.setdefault((company, document_id), set()).add(run["cluster_id"])
    client = _client(base_url, api_key)
    checked = []
    for (company, document_id), clusters in sorted(docs.items()):
        client_tables = validate_document_schema(client, document_id)
        checked.append({"company": company, "clusters": len(clusters), **client_tables})
    return {"status": "READY", "runs": len(runs), "documents_checked": len(checked), "targets": checked}


def _batch_record(client: GristClient, document_id: str, cluster_id: str):
    records = client.list_records(document_id, TABLE_BATCHES, {"RecordKey": [cluster_id]})
    if len(records) > 1:
        raise ValueError("Grist publication state has duplicate cluster records")
    return records[0] if records else None


def _write_one(client: GristClient, document_id: str, table_id: str,
               record_key: str, fields: dict) -> dict:
    matches = client.list_records(document_id, table_id, {"RecordKey": [record_key]})
    if len(matches) > 1:
        raise ValueError(f"Grist table {table_id} has a duplicate managed key")
    if matches:
        record_id = matches[0].get("id")
        if type(record_id) is not int:
            raise ValueError("Grist returned an invalid record ID")
        client.update_records(document_id, table_id, [{"id": record_id, "fields": fields}])
    else:
        client.create_records(document_id, table_id, [{"fields": fields}])
    saved = client.list_records(document_id, table_id, {"RecordKey": [record_key]})
    if len(saved) != 1 or any(_fields(saved[0]).get(key) != value for key, value in fields.items()):
        raise ValueError(f"Grist readback mismatch for {table_id}")
    return saved[0]


def _epoch_rows(client: GristClient, document_id: str, table_id: str, cluster_id: str, epoch: int):
    return client.list_records(document_id, table_id, {"ClusterId": [cluster_id], "Epoch": [epoch]})


def _delete_epoch(client: GristClient, document_id: str, cluster_id: str, epoch: int) -> None:
    if epoch <= 0:
        return
    for table_id in (TABLE_ROWS, TABLE_MATRICES, TABLE_RESETS):
        records = _epoch_rows(client, document_id, table_id, cluster_id, epoch)
        ids = [item.get("id") for item in records]
        if any(type(item) is not int or item <= 0 for item in ids):
            raise ValueError("Grist returned an invalid staged record ID")
        client.delete_records(document_id, table_id, ids)


def _clean_inactive_epochs(client: GristClient, document_id: str, cluster_id: str, active_epoch: int) -> None:
    for table_id in (TABLE_ROWS, TABLE_MATRICES):
        records = client.list_records(document_id, table_id, {"ClusterId": [cluster_id]})
        stale = [item for item in records if _fields(item).get("Epoch") != active_epoch]
        if stale:
            ids = [item.get("id") for item in stale]
            if any(type(item) is not int or item <= 0 for item in ids):
                raise ValueError("Grist returned an invalid stale record ID")
            client.delete_records(document_id, table_id, ids)


def _recover_batch(client: GristClient, document_id: str, cluster_id: str, record: dict | None):
    if record is None:
        for table_id in (TABLE_ROWS, TABLE_MATRICES, TABLE_RESETS):
            if client.list_records(document_id, table_id, {"ClusterId": [cluster_id]}):
                raise RuntimeError("Grist report rows exist without a publication marker; manual reconciliation required")
        return None, 0
    fields = _fields(record)
    if (fields.get("RecordKey") != cluster_id or fields.get("ClusterId") != cluster_id
            or fields.get("ClusterAlias") != ALIAS_BY_CLUSTER[cluster_id]):
        raise ValueError("Grist batch marker identity differs from the selected cluster")
    active = fields.get("ActiveEpoch")
    pending = fields.get("PendingEpoch")
    active = 0 if active is None else active
    pending = 0 if pending is None else pending
    if type(active) is not int or active < 0 or type(pending) is not int or pending < 0:
        raise ValueError("Grist publication epoch is invalid")
    if pending and pending != active:
        _delete_epoch(client, document_id, cluster_id, pending)
        status = "COMPLETE" if active else "EMPTY"
        cleaned = {key: value for key, value in fields.items() if key != "InputRevision"}
        cleaned = {
            **cleaned, "ActiveEpoch": active, "PendingEpoch": 0, "PendingFingerprint": "",
            "PendingStartDate": "", "PendingEndDate": "",
            "PendingSourceSelectionJson": "", "PendingManualResetAuditJson": "[]",
            "Status": status, "UpdatedAt": _now(),
        }
        record = _write_one(client, document_id, TABLE_BATCHES, cluster_id, cleaned)
        fields = _fields(record)
    elif pending and pending == active:
        if fields.get("Status") != "COMPLETE" or fields.get("Fingerprint") != fields.get("PendingFingerprint"):
            raise RuntimeError("Grist active epoch has unresolved publication state")
    elif fields.get("Status") == "PREPARING":
        updates = {key: value for key, value in fields.items() if key != "InputRevision"}
        fields = _fields(_write_one(client, document_id, TABLE_BATCHES, cluster_id, {
            **updates, "Status": "COMPLETE" if active else "EMPTY", "PendingEpoch": 0,
            "PendingFingerprint": "", "UpdatedAt": _now(),
        }))
    elif fields.get("Status") not in ("EMPTY", "COMPLETE"):
        raise RuntimeError("Grist document has unresolved publication state")
    if active == 0 and fields.get("Status") == "EMPTY":
        for table_id in (TABLE_ROWS, TABLE_MATRICES, TABLE_RESETS):
            if client.list_records(document_id, table_id, {"ClusterId": [cluster_id]}):
                raise RuntimeError("Grist report rows exist without an active epoch; manual reconciliation required")
    _clean_inactive_epochs(client, document_id, cluster_id, active)
    return fields, active


def _begin_preparing(client: GristClient, document_id: str, cluster_id: str, company: str,
                     batch_fields: dict | None, active_epoch: int) -> dict:
    fields = dict(batch_fields or {})
    has_input_revision = "InputRevision" in fields
    fields.pop("InputRevision", None)
    fields.update({
        "RecordKey": cluster_id,
        "ClusterId": cluster_id,
        "ClusterAlias": ALIAS_BY_CLUSTER[cluster_id],
        "Company": company,
        "ActiveEpoch": active_epoch,
        "PendingEpoch": 0,
        "Status": "PREPARING",
        "Fingerprint": fields.get("Fingerprint", ""),
        "PendingFingerprint": "",
        "StartDate": fields.get("StartDate", ""),
        "EndDate": fields.get("EndDate", ""),
        "SourceSelectionJson": fields.get("SourceSelectionJson", "{}"),
        "ManualResetAuditJson": fields.get("ManualResetAuditJson", "[]"),
        "PendingStartDate": "",
        "PendingEndDate": "",
        "PendingSourceSelectionJson": "",
        "PendingManualResetAuditJson": "[]",
        "UpdatedAt": _now(),
    })
    if not has_input_revision:
        fields["InputRevision"] = "0"
    return _fields(_write_one(client, document_id, TABLE_BATCHES, cluster_id, fields))


def _finish_preparing(client: GristClient, document_id: str, cluster_id: str,
                      preparing_fields: dict, active_epoch: int) -> None:
    fields = {key: value for key, value in preparing_fields.items() if key != "InputRevision"}
    fields = {
        **fields,
        "ActiveEpoch": active_epoch,
        "PendingEpoch": 0,
        "Status": "COMPLETE" if active_epoch else "EMPTY",
        "PendingFingerprint": "",
        "PendingStartDate": "",
        "PendingEndDate": "",
        "PendingSourceSelectionJson": "",
        "PendingManualResetAuditJson": "[]",
        "UpdatedAt": _now(),
    }
    _write_one(client, document_id, TABLE_BATCHES, cluster_id, fields)


def _load_active(client: GristClient, document_id: str, cluster_id: str,
                 company: str, epoch: int, batch_fields: dict):
    if epoch == 0:
        input_records = client.list_records(document_id, TABLE_INPUTS, {"ClusterId": [cluster_id]})
        reset_records = client.list_records(document_id, TABLE_RESETS, {"ClusterId": [cluster_id]})
        manual_state = manual_values_from_tables(
            {"editable_inputs": [], "blocks": []}, input_records, reset_records,
            cluster_id=cluster_id, cluster_alias=ALIAS_BY_CLUSTER[cluster_id],
            company=company, active_epoch=0,
        )
        if manual_state["inputs"] or manual_state["resets"]:
            raise ValueError("Grist manual inputs exist without an active report matrix")
        return None, manual_state
    metadata_records = _epoch_rows(client, document_id, TABLE_MATRICES, cluster_id, epoch)
    row_records = _epoch_rows(client, document_id, TABLE_ROWS, cluster_id, epoch)
    meta_by_role = {}
    for record in metadata_records:
        fields = _fields(record)
        role = fields.get("Role")
        expected_key = f"{cluster_id}:{role}:{epoch}"
        if (fields.get("Company") != company or fields.get("ClusterAlias") != ALIAS_BY_CLUSTER[cluster_id]
                or fields.get("ClusterId") != cluster_id or fields.get("Epoch") != epoch
                or fields.get("MatrixKey") != f"{cluster_id}:{role}"
                or fields.get("RecordKey") != expected_key or role in meta_by_role):
            raise ValueError("Grist matrix metadata has an invalid company or duplicate role")
        meta_by_role[fields["Role"]] = fields
    if set(meta_by_role) != set(ROLES):
        raise ValueError("Grist active epoch does not contain all four report matrices")
    rows_by_role = {role: [] for role in ROLES}
    seen_keys = set()
    for record in row_records:
        fields = _fields(record)
        role = fields.get("Role")
        key = fields.get("RecordKey")
        row_index = fields.get("RowIndex")
        if (role not in rows_by_role or fields.get("Company") != company
                or fields.get("ClusterId") != cluster_id
                or fields.get("ClusterAlias") != ALIAS_BY_CLUSTER[cluster_id]
                or fields.get("Epoch") != epoch
                or fields.get("MatrixKey") != f"{cluster_id}:{role}"
                or type(row_index) is not int
                or key != f"{cluster_id}:{role}:{epoch}:{row_index}"
                or key in seen_keys):
            raise ValueError("Grist report rows contain an invalid identity or duplicate key")
        seen_keys.add(key)
        rows_by_role[role].append(fields)
    worksheets = {}
    for role in ROLES:
        matrix = restore_matrix(meta_by_role[role], rows_by_role[role])
        worksheets[role] = {"values": matrix["values"], "matrix": matrix}
    try:
        source_state = json.loads(batch_fields.get("SourceSelectionJson") or "{}")
        manual_reset_audit = json.loads(batch_fields.get("ManualResetAuditJson") or "[]")
    except (TypeError, json.JSONDecodeError):
        raise ValueError("Grist publication snapshot metadata is malformed") from None
    if (not isinstance(source_state, dict) or not isinstance(source_state.get("raw"), dict)
            or not isinstance(source_state.get("calculations"), dict) or not isinstance(manual_reset_audit, list)):
        raise ValueError("Grist publication snapshot metadata is malformed")
    snapshot = {
        "schema_version": 1,
        "company": company,
        "cluster_id": cluster_id,
        "start_date": batch_fields.get("StartDate"),
        "end_date": batch_fields.get("EndDate"),
        "source_calculations": source_state["calculations"],
        "source_selection": source_state["raw"],
        "manual_reset_audit": manual_reset_audit,
        "worksheets": worksheets,
    }
    if fingerprint(snapshot) != batch_fields.get("Fingerprint"):
        raise ValueError("Grist active publication fingerprint does not match its matrix rows")
    input_records = client.list_records(document_id, TABLE_INPUTS, {"ClusterId": [cluster_id]})
    reset_records = client.list_records(document_id, TABLE_RESETS, {"ClusterId": [cluster_id]})
    manual_state = manual_values_from_tables(
        worksheets["summary"]["matrix"], input_records, reset_records,
        cluster_id=cluster_id, cluster_alias=ALIAS_BY_CLUSTER[cluster_id],
        company=company, active_epoch=epoch,
    )
    manual = _flatten_manual_values(manual_state["effective"])
    summary = worksheets["summary"]["matrix"]
    summary["numeric_preview"] = recalculate_summary_preview(summary, manual)
    for entry in summary.get("editable_inputs", []):
        key = (entry["report_date"], entry["cell_code"])
        if key in manual:
            row, column = entry["row"] - 1, entry["column"] - 1
            summary["values"][row][column] = manual[key]
            summary["numeric_preview"][row][column] = manual[key]
    return snapshot, manual_state


def _current_source_selection(store, cluster_id: str, start: str, end: str) -> dict:
    current = sql.Identifier(store.target.schema, "finpay_cell_current_v1")
    sources = sql.Identifier(store.target.schema, "finpay_cell_sources_v1")
    statement = sql.SQL(
        "SELECT selected.report_date,selected.cell_code,selected.generation_id,selected.calculation_id,"
        "source.raw_fingerprint,source.row_count FROM {} AS selected JOIN {} AS source "
        "ON source.generation_id=selected.generation_id WHERE selected.cluster_id=%s "
        "AND selected.report_date BETWEEN %s AND %s ORDER BY selected.report_date,selected.cell_code"
    ).format(current, sources)
    rows = store.connection.execute(statement, (cluster_id, business_date(start), business_date(end))).fetchall()
    if not rows:
        raise ValueError("no persisted source selection exists for Grist publication")
    result = {}
    for report_date, cell_code, generation_id, calculation_id, raw_fingerprint, row_count in rows:
        day = report_date.isoformat() if hasattr(report_date, "isoformat") else str(report_date)
        key = f"{day}|{cell_code}"
        result[key] = {
            "report_date": day, "cell_code": cell_code, "generation_id": generation_id,
            "calculation_id": calculation_id, "raw_fingerprint": raw_fingerprint,
            "row_count": row_count,
        }
    return result


def _changed_source_dates(previous_selection: dict, current_selection: dict) -> list[str]:
    changed = set()
    for key, current in current_selection.items():
        previous = previous_selection.get(key)
        if previous and (previous.get("raw_fingerprint"), previous.get("row_count")) != (
                current["raw_fingerprint"], current["row_count"]):
            changed.add(current["report_date"])
    return sorted(changed)


def _as_days(config, rows: list[dict]) -> list[dict]:
    return _facts(config, rows)


def _apply_manual(matrix: dict, manual: dict) -> dict:
    result = copy.deepcopy(matrix)
    for entry in result.get("editable_inputs", []):
        key = (entry["report_date"], entry["cell_code"])
        if key in manual:
            row, column = entry["row"] - 1, entry["column"] - 1
            result["values"][row][column] = manual[key]
    result["numeric_preview"] = recalculate_summary_preview(result, manual)
    for entry in result.get("editable_inputs", []):
        key = (entry["report_date"], entry["cell_code"])
        if key in manual:
            result["numeric_preview"][entry["row"] - 1][entry["column"] - 1] = manual[key]
    return result


def _snapshot(company: str, cluster_id: str, matrices: dict, days: list[dict], source_selection: dict,
              start_date: str, end_date: str, reset_audit: list[dict],
              source_calculation_days: list[dict] | None = None) -> dict:
    return {
        "schema_version": 1,
        "company": company,
        "cluster_id": cluster_id,
        "start_date": start_date,
        "end_date": end_date,
        "source_calculations": _source_calculation_history(source_calculation_days or days),
        "source_selection": source_selection,
        "manual_reset_audit": reset_audit,
        "worksheets": {
            role: {"values": matrices[role]["values"], "matrix": matrices[role]}
            for role in ROLES
        },
    }


def _render_committed(store, handoff, config, company, cluster_id, previous_snapshot,
                      manual_values, source_selection, publication_start_date=None):
    submitted = handoff["submitted_report_date"]
    date_scoped = handoff.get("scope", "history") == "report_date"
    previous = previous_snapshot["worksheets"] if previous_snapshot else None
    if date_scoped:
        rows = store.current_results(submitted, submitted)
        days = _as_days(config, rows)
        if len(days) != len(config.cells):
            raise ValueError("date-scoped Grist publication requires one current result per cell")
        manual_day = {key: value for key, value in manual_values.items() if key[0] == submitted}
        replacements = build_cell_cluster_matrices_v2(
            config, days, submitted, summary_manual_values=manual_day,
            first_report_date=submitted, calculate_saldo=False,
        )
        merged = {}
        for role in ROLES:
            prior_matrix = previous[role]["matrix"] if previous else None
            preserve_saldo = False
            if role == "summary":
                if prior_matrix is not None:
                    prior_matrix = _apply_manual(prior_matrix, manual_values)
                    preserve_saldo = preserve_cell_date_saldo_chain(prior_matrix, replacements[role], submitted)
                if not preserve_saldo:
                    replacements[role] = mark_cell_date_saldo_unverified(replacements[role], submitted)
            merged[role], _ = merge_cell_date_matrix(
                role, prior_matrix, replacements[role], submitted,
                preserve_saldo_chain=preserve_saldo,
            )
        latest = store.latest_report_date() or submitted
        full_selection = _current_source_selection(store, cluster_id, config.first_report_date, latest)
        full_days = _as_days(config, store.current_results(config.first_report_date, latest))
        snapshot = _snapshot(
            company, cluster_id, merged, days, full_selection,
            config.first_report_date, latest, [], source_calculation_days=full_days,
        )
        return snapshot, manual_values

    through = max(submitted, store.latest_report_date() or submitted)
    days = _as_days(config, store.current_results(config.first_report_date, through))
    if (publication_start_date is not None and previous is None
            and publication_start_date > config.first_report_date):
        raise ValueError("Grist publication range cannot start after the reporting boundary without a prior document")
    changed = _changed_source_dates(
        previous_snapshot.get("source_selection", {}) if previous_snapshot else {}, source_selection,
    )
    if publication_start_date is not None:
        if any(day < publication_start_date for day in changed):
            raise ValueError("source corrections precede the requested Grist publication range")
        changed = [day for day in changed if day >= publication_start_date]
    report = build_cluster_report(config, days, through)
    reset_dates = mandiri_reset_dates(report, changed) if changed and previous else set()
    effective_manual = {
        key: value for key, value in manual_values.items() if key[0] not in reset_dates
    }
    matrices = build_cell_cluster_matrices_v2(
        config, days, through, summary_manual_values=effective_manual,
        summary_reset_dates=reset_dates,
    )
    audits = matrices["summary"].pop("manual_reset_audit", [])
    snapshot = _snapshot(
        company, cluster_id, matrices, days, source_selection,
        publication_start_date or config.first_report_date, through, audits,
    )
    if publication_start_date is not None and previous is not None:
        _require_unchanged_source_prefix(previous_snapshot, snapshot, publication_start_date)
        for role in ROLES:
            matrix, _ = merge_cell_suffix(
                role, previous[role]["matrix"], matrices[role], publication_start_date, effective_manual,
            )
            snapshot["worksheets"][role]["values"] = matrix["values"]
            snapshot["worksheets"][role]["matrix"] = matrix
        snapshot["write_from_date"] = publication_start_date
    return snapshot, effective_manual


def _epoch_records(snapshot: dict, company: str, cluster_id: str,
                   epoch: int) -> tuple[list[dict], list[dict], list[dict]]:
    metas, rows = [], []
    for role in ROLES:
        matrix = snapshot["worksheets"][role]["matrix"]
        meta, role_rows = encode_matrix(
            matrix, company=company, cluster_id=cluster_id,
            cluster_alias=ALIAS_BY_CLUSTER[cluster_id], epoch=epoch,
        )
        metas.append(meta)
        rows.extend(role_rows)
    resets = [{
        "RecordKey": f"{cluster_id}:{epoch}:{item['report_date']}:{item['cell_code']}",
        "ClusterId": cluster_id,
        "ClusterAlias": ALIAS_BY_CLUSTER[cluster_id],
        "Company": company,
        "Epoch": epoch,
        "CellCode": item["cell_code"],
        "ReportDate": item["report_date"],
        "PreviousValueJson": json.dumps(item.get("previous_value"), ensure_ascii=False, separators=(",", ":")),
        "ReplacementValueJson": json.dumps(item.get("replacement_value"), ensure_ascii=False, separators=(",", ":")),
    } for item in snapshot.get("manual_reset_audit", [])]
    return metas, rows, resets


def _sync_epoch_table(client: GristClient, document_id: str, table_id: str,
                      cluster_id: str, epoch: int, desired: list[dict]) -> None:
    existing = client.list_records(document_id, table_id, {"ClusterId": [cluster_id], "Epoch": [epoch]})
    old_by_key = {}
    for record in existing:
        fields = _fields(record)
        key = fields.get("RecordKey")
        if not isinstance(key, str) or key in old_by_key:
            raise ValueError(f"Grist table {table_id} contains duplicate or invalid managed keys")
        old_by_key[key] = record
    wanted = {}
    creates, updates = [], []
    for fields in desired:
        key = fields["RecordKey"]
        if key in wanted:
            raise ValueError(f"Grist publication contains a duplicate {table_id} key")
        wanted[key] = fields
        existing_record = old_by_key.get(key)
        if existing_record is None:
            creates.append({"fields": fields})
        else:
            updates.append({"id": existing_record["id"], "fields": fields})
    if creates:
        client.create_records(document_id, table_id, creates)
    if updates:
        client.update_records(document_id, table_id, updates)
    stale = [record["id"] for key, record in old_by_key.items() if key not in wanted]
    if stale:
        client.delete_records(document_id, table_id, stale)
    readback = client.list_records(document_id, table_id, {"ClusterId": [cluster_id], "Epoch": [epoch]})
    actual_by_key = {_fields(record).get("RecordKey"): _fields(record) for record in readback}
    if len(actual_by_key) != len(readback) or set(actual_by_key) != set(wanted):
        raise ValueError(f"Grist {table_id} readback keys do not match the staged report")
    for key, expected in wanted.items():
        actual = actual_by_key[key]
        if any(actual.get(column) != value for column, value in expected.items()):
            raise ValueError(f"Grist {table_id} readback values do not match the staged report")


def _publish_snapshot(client: GristClient, document_id: str, cluster_id: str, company: str,
                      batch_fields: dict | None, active_epoch: int,
                      preparing_fields: dict, snapshot: dict, active_manual_state: dict,
                      publication_manual_values: dict) -> dict:
    snapshot_fingerprint = fingerprint(snapshot)
    if batch_fields and active_epoch and batch_fields.get("Fingerprint") == snapshot_fingerprint:
        _, latest_manual_state = _load_active(
            client, document_id, cluster_id, company, active_epoch, preparing_fields,
        )
        if latest_manual_state != active_manual_state:
            _finish_preparing(client, document_id, cluster_id, preparing_fields, active_epoch)
            raise RuntimeError("MANDIRI inputs changed during preparation; rerun publication")
        if batch_fields.get("Status") == "PREPARING":
            complete_fields = {key: value for key, value in batch_fields.items() if key != "InputRevision"}
            _write_one(client, document_id, TABLE_BATCHES, cluster_id, {
                **complete_fields, "ActiveEpoch": active_epoch, "PendingEpoch": 0,
                "Status": "COMPLETE", "PendingFingerprint": "", "PendingStartDate": "",
                "PendingEndDate": "", "PendingSourceSelectionJson": "",
                "PendingManualResetAuditJson": "[]", "UpdatedAt": _now(),
            })
        return {"status": "COMPLETE", "epoch": active_epoch, "fingerprint": snapshot_fingerprint,
                "roles": list(ROLES), "rows_written": 0, "unchanged": True}

    existing_epochs = [active_epoch]
    for table_id in (TABLE_ROWS, TABLE_MATRICES):
        records = client.list_records(document_id, table_id, {"ClusterId": [cluster_id]})
        existing_epochs.extend(_fields(record).get("Epoch", 0) for record in records)
    if any(type(epoch) is not int or epoch < 0 for epoch in existing_epochs):
        raise ValueError("Grist report epoch data is invalid")
    epoch = max(existing_epochs, default=0) + 1
    metadata, rows, resets = _epoch_records(snapshot, company, cluster_id, epoch)
    source_selection = snapshot.get("source_selection", {})
    pending = {
        "RecordKey": cluster_id,
        "ClusterId": cluster_id,
        "ClusterAlias": ALIAS_BY_CLUSTER[cluster_id],
        "Company": company,
        "ActiveEpoch": active_epoch,
        "PendingEpoch": epoch,
        "Status": "IN_FLIGHT",
        "Fingerprint": batch_fields.get("Fingerprint", "") if batch_fields else "",
        "PendingFingerprint": snapshot_fingerprint,
        "PendingStartDate": snapshot["start_date"],
        "PendingEndDate": snapshot["end_date"],
        "PendingSourceSelectionJson": json.dumps({
            "raw": source_selection,
            "calculations": snapshot.get("source_calculations", {}),
        }, sort_keys=True, separators=(",", ":")),
        "PendingManualResetAuditJson": json.dumps(snapshot.get("manual_reset_audit", []), ensure_ascii=False,
                                                   sort_keys=True, separators=(",", ":")),
        "UpdatedAt": _now(),
    }
    _write_one(client, document_id, TABLE_BATCHES, cluster_id, pending)
    _sync_epoch_table(client, document_id, TABLE_MATRICES, cluster_id, epoch, metadata)
    _sync_epoch_table(client, document_id, TABLE_ROWS, cluster_id, epoch, rows)
    _sync_epoch_table(client, document_id, TABLE_RESETS, cluster_id, epoch, resets)

    if active_epoch:
        _, latest_manual_state = _load_active(
            client, document_id, cluster_id, company, active_epoch, preparing_fields,
        )
    else:
        _, latest_manual_state = _load_active(
            client, document_id, cluster_id, company, active_epoch, preparing_fields,
        )
    if latest_manual_state != active_manual_state:
        _delete_epoch(client, document_id, cluster_id, epoch)
        _finish_preparing(client, document_id, cluster_id, preparing_fields, active_epoch)
        raise RuntimeError("MANDIRI inputs changed during publication; rerun publication")

    active = {
        **pending,
        "ActiveEpoch": epoch,
        "PendingEpoch": 0,
        "Status": "COMPLETE",
        "Fingerprint": snapshot_fingerprint,
        "PendingFingerprint": "",
        "StartDate": pending["PendingStartDate"],
        "EndDate": pending["PendingEndDate"],
        "SourceSelectionJson": pending["PendingSourceSelectionJson"],
        "ManualResetAuditJson": pending["PendingManualResetAuditJson"],
        "PendingStartDate": "",
        "PendingEndDate": "",
        "PendingSourceSelectionJson": "",
        "PendingManualResetAuditJson": "[]",
        "UpdatedAt": _now(),
    }
    _write_one(client, document_id, TABLE_BATCHES, cluster_id, active)
    cleanup_pending = False
    try:
        _clean_inactive_epochs(client, document_id, cluster_id, epoch)
    except GristAPIError:
        # The active marker is already verified. Orphaned inactive epochs are not visible.
        cleanup_pending = True
    return {"status": "COMPLETE", "epoch": epoch, "fingerprint": snapshot_fingerprint,
            "roles": list(ROLES), "rows_written": len(rows), "cleanup_pending": cleanup_pending}


def publish_cell_grist(handoff_path: str, handoff_sha256: str, *, database_password: str,
                       base_url: str, api_key: str, mmpp_document_id: str, gmm_document_id: str,
                       dry_run: bool = False, target=None, refresh_request_id: str | None = None,
                       publication_start_date: str | None = None) -> dict:
    if type(dry_run) is not bool:
        raise ValueError("dry_run must be an explicit boolean")
    handoff = _read_handoff(handoff_path, handoff_sha256)
    cluster_id, config = _validate_handoff(handoff)
    validate_company_documents(mmpp_document_id, gmm_document_id)
    company, document_id = document_for_cluster(cluster_id, mmpp_document_id, gmm_document_id)
    if publication_start_date is not None:
        publication_start_date = business_date(publication_start_date).isoformat()
        if publication_start_date < config.first_report_date:
            raise ValueError("Grist publication start precedes the reporting boundary")
    if dry_run:
        return {"status": "DRY_RUN", "cluster_id": cluster_id, "company": company,
                "report_date": handoff["submitted_report_date"], "roles": list(ROLES)}
    if not database_password:
        raise ValueError("FINPAY_DB_PASSWORD is required for Grist publication")
    client = _client(base_url, api_key)
    validate_document_schema(client, document_id)
    target = database_target() if target is None else target
    target_id = "grist:" + document_id

    # Use CellStore's target/cluster advisory locks. Grist state remains in its
    # own document tables, so Google publication routing/history stays untouched.
    with cell_publication_session(
        target, {target}, cluster_id, target_id, password=database_password,
        approved_sheet_ids={target_id}, write_gsheet=True,
    ) as store:
        store.assert_alive()
        _verify_handoff_history(store, handoff, config)
        batch_record = _batch_record(client, document_id, cluster_id)
        batch_fields, active_epoch = _recover_batch(client, document_id, cluster_id, batch_record)
        if batch_fields and batch_fields.get("Company") != company:
            raise ValueError("Grist publication state company differs from cluster routing")
        preparing_fields = _begin_preparing(
            client, document_id, cluster_id, company, batch_fields, active_epoch,
        )
        try:
            source_end = store.latest_report_date() or handoff["submitted_report_date"]
            source_selection = _current_source_selection(
                store, cluster_id, config.first_report_date, source_end,
            )
            try:
                previous_snapshot, active_manual_state = _load_active(
                    client, document_id, cluster_id, company, active_epoch, preparing_fields,
                )
            except ValueError as exc:
                raise GristActiveSnapshotError(type(exc).__name__) from None
            snapshot, publication_manual_values = _render_committed(
                store, handoff, config, company, cluster_id, previous_snapshot,
                _flatten_manual_values(active_manual_state["effective"]),
                source_selection, publication_start_date,
            )
            store.assert_alive()
        except GristActiveSnapshotError:
            raise
        except Exception:
            try:
                store.assert_alive()
                _finish_preparing(client, document_id, cluster_id, preparing_fields, active_epoch)
            except Exception:
                pass
            raise

        # An input may already have been in flight when the widget received PREPARING.
        try:
            _, latest_manual_state = _load_active(
                client, document_id, cluster_id, company, active_epoch, preparing_fields,
            )
        except ValueError as exc:
            raise GristActiveSnapshotError(type(exc).__name__) from None
        if latest_manual_state != active_manual_state:
            _finish_preparing(client, document_id, cluster_id, preparing_fields, active_epoch)
            raise RuntimeError("MANDIRI inputs changed during preparation; rerun publication")
        store.assert_alive()
        result = _publish_snapshot(
            client, document_id, cluster_id, company, preparing_fields,
            active_epoch, preparing_fields, snapshot, active_manual_state, publication_manual_values,
        )
        store.assert_alive()
        result.update({"cluster_id": cluster_id, "company": company, "document_id": document_id})
        if refresh_request_id is not None:
            result["refresh_request_id"] = refresh_request_id
        LOG.info("Grist publication verified: cluster=%s company=%s epoch=%s rows=%s",
                 cluster_id, company, result["epoch"], result["rows_written"])
        return result


def publish_cell_grist_range(handoff_path: str, handoff_sha256: str, *, database_password: str,
                             base_url: str, api_key: str, mmpp_document_id: str,
                             gmm_document_id: str, dry_run: bool = False, target=None,
                             refresh_request_id: str | None = None) -> dict:
    from finpay_pipeline.cell_format import bulk_pipeline

    results = []
    with bulk_pipeline._open_bulk_zip(handoff_path, handoff_sha256, "handoff") as (
        archive, index, start, end, clusters, entries,
    ):
        if dry_run:
            return {"status": "DRY_RUN", "start_date": start, "end_date": end,
                    "clusters": clusters, "publications": len(clusters)}
        validate_grist_targets(
            start, end, index["cluster_id"], base_url=base_url, api_key=api_key,
            mmpp_document_id=mmpp_document_id, gmm_document_id=gmm_document_id,
        )
        from tempfile import TemporaryDirectory

        with TemporaryDirectory(prefix="finpay-cell-grist-bulk-") as scratch:
            for cluster in clusters:
                entry = entries[cluster]
                path = bulk_pipeline._stage_member(
                    archive, entry, Path(scratch), bulk_pipeline.daily.MAX_HANDOFF_BYTES,
                )
                bulk_pipeline._validate_complete_handoff(
                    json.loads(path.read_text(encoding="utf-8")), cluster, end,
                )
                result = publish_cell_grist(
                    str(path), entry["sha256"], database_password=database_password,
                    base_url=base_url, api_key=api_key, mmpp_document_id=mmpp_document_id,
                    gmm_document_id=gmm_document_id, target=target,
                    refresh_request_id=refresh_request_id, publication_start_date=start,
                )
                results.append(result)
    result = {"status": "COMPLETE", "start_date": start, "end_date": end,
              "clusters": clusters, "publications": results}
    if refresh_request_id is not None:
        result["refresh_request_id"] = refresh_request_id
    return result
