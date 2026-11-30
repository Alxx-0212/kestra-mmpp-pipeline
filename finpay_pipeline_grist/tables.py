"""Document table contracts and cluster-to-company routing."""

COMPANY_BY_CLUSTER = {
    "412110": "MMPP",
    "422090": "MMPP",
    "422010": "MMPP",
    "422220": "MMPP",
    "422100": "MMPP",
    "422180": "MMPP",
    "422140": "GMM",
    "422040": "GMM",
}

ALIAS_BY_CLUSTER = {
    "412110": "PKY",
    "422090": "MRT",
    "422010": "BGI",
    "422220": "TNT",
    "422100": "TDR",
    "422180": "MRW",
    "422140": "KOTAMOB",
    "422040": "BOLMONG",
}

TEXT = "Text"
INT = "Int"

TABLES = {
    "FinPayCellBatches": {
        **dict.fromkeys(("RecordKey", "ClusterId", "ClusterAlias", "Company", "Status", "Fingerprint",
                        "PendingFingerprint", "StartDate", "EndDate", "SourceSelectionJson",
                        "ManualResetAuditJson", "PendingStartDate", "PendingEndDate",
                        "PendingSourceSelectionJson", "PendingManualResetAuditJson",
                        "UpdatedAt", "InputRevision"), TEXT),
        "ActiveEpoch": INT,
        "PendingEpoch": INT,
    },
    "FinPayCellMatrices": {
        **dict.fromkeys(("RecordKey", "MatrixKey", "ClusterId", "ClusterAlias", "Company", "Role",
                         "Fingerprint", "LayoutJson"), TEXT),
        "Epoch": INT,
        "Height": INT,
        "Width": INT,
    },
    "FinPayCellRows": {
        **dict.fromkeys(("RecordKey", "MatrixKey", "ClusterId", "ClusterAlias", "Company", "Role",
                         "ReportDate", "RowKey", "RowSection", "RowStripe", "ValuesJson", "PreviewJson",
                         "StyleCodesJson"), TEXT),
        "Epoch": INT,
        "RowIndex": INT,
    },
    "FinPayCellInputs": {
        **dict.fromkeys(("RecordKey", "ClusterId", "ClusterAlias", "Company", "ReportDate",
                         "CellCode", "UpdatedAt"), TEXT),
        "Value": INT,
        "UpdatedEpoch": INT,
    },
    "FinPayCellResets": {
        **dict.fromkeys(("RecordKey", "ClusterId", "ClusterAlias", "Company", "CellCode", "ReportDate",
                         "PreviousValueJson", "ReplacementValueJson"), TEXT),
        "Epoch": INT,
    },
}


def company_for_cluster(cluster_id: str) -> str:
    try:
        return COMPANY_BY_CLUSTER[cluster_id]
    except KeyError:
        raise ValueError("cluster is not in the approved MMPP/GMM Grist roster") from None


def validate_company_documents(mmpp_document_id: str, gmm_document_id: str) -> None:
    ids = (mmpp_document_id.strip() if isinstance(mmpp_document_id, str) else "",
           gmm_document_id.strip() if isinstance(gmm_document_id, str) else "")
    if not all(ids) or ids[0] == ids[1]:
        raise ValueError("distinct MMPP and GMM Grist document IDs are required")


def document_for_cluster(cluster_id: str, mmpp_document_id: str, gmm_document_id: str) -> tuple[str, str]:
    validate_company_documents(mmpp_document_id, gmm_document_id)
    company = company_for_cluster(cluster_id)
    document_id = mmpp_document_id if company == "MMPP" else gmm_document_id
    if not isinstance(document_id, str) or not document_id.strip():
        raise ValueError(f"FINPAY_GRIST_{company}_DOC_ID is required")
    return company, document_id.strip()


def validate_document_schema(client, document_id: str) -> dict:
    tables = {item.get("id") for item in client.tables(document_id)}
    result = {}
    for table_id, required in TABLES.items():
        if table_id not in tables:
            raise ValueError(f"Grist document is missing required table {table_id}")
        columns = {item.get("id"): item.get("fields", {}).get("type") for item in client.columns(document_id, table_id)}
        missing = set(required) - set(columns)
        if missing:
            raise ValueError(f"Grist table {table_id} is missing required columns")
        wrong_types = {column for column, expected in required.items() if columns.get(column) != expected}
        if wrong_types:
            raise ValueError(f"Grist table {table_id} has an incompatible column type")
        result[table_id] = len(required)
    return {"status": "READY", "document_id": document_id, "tables_checked": len(result)}
