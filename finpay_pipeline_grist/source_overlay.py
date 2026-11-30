"""Apply the active cell-runtime DISBURSEMENT rule to a lagging main source copy."""
from __future__ import annotations

import argparse
from pathlib import Path


REPLACEMENTS = {
    "classification.py": [
        (
            "def _collect_unknown_transaction_or_remark_unusual_transactions(\n"
            "    df: pd.DataFrame,\n"
            ") -> tuple[pd.DataFrame, set[int]]:",
            "def _collect_unknown_transaction_or_remark_unusual_transactions(\n"
            "    df: pd.DataFrame,\n"
            "    *,\n"
            "    allow_unknown_disbursement_remarks: bool = False,\n"
            ") -> tuple[pd.DataFrame, set[int]]:",
        ),
        (
            "    The summary sheet writes a fixed set of transaction labels. Unknown labels\n"
            "    and known labels with unrecognized remark structures are therefore flagged\n"
            "    and excluded instead of silently disappearing from the user-facing report.",
            "    The summary sheet writes a fixed set of labels. Unknown labels and\n"
            "    non-authoritative labels with unrecognized remark structures are excluded.\n"
            "    Daily v5 and cell callers may treat DISBURSEMENT as label-authoritative.",
        ),
        (
            "    for transaction, known_patterns in KNOWN_TRANSACTION_REMARK_PATTERNS.items():\n"
            "        transaction_mask = transactions.eq(transaction)",
            "    for transaction, known_patterns in KNOWN_TRANSACTION_REMARK_PATTERNS.items():\n"
            "        if allow_unknown_disbursement_remarks and transaction == 'DISBURSEMENT':\n"
            "            continue\n"
            "        transaction_mask = transactions.eq(transaction)",
        ),
        (
            "def _collect_validation_unusual_transactions(\n"
            "    df: pd.DataFrame,\n"
            "    *,\n"
            "    cell_policy: bool = False,\n"
            ") -> tuple[pd.DataFrame, set[int], dict[str, int]]:",
            "def _collect_validation_unusual_transactions(\n"
            "    df: pd.DataFrame,\n"
            "    *,\n"
            "    cell_policy: bool = False,\n"
            "    allow_unknown_disbursement_remarks: bool = False,\n"
            ") -> tuple[pd.DataFrame, set[int], dict[str, int]]:",
        ),
        (
            "    unknown_unusual_df, unknown_excluded_indices = (\n"
            "        _collect_unknown_transaction_or_remark_unusual_transactions(df)\n"
            "    )",
            "    unknown_unusual_df, unknown_excluded_indices = (\n"
            "        _collect_unknown_transaction_or_remark_unusual_transactions(\n"
            "            df,\n"
            "            allow_unknown_disbursement_remarks=allow_unknown_disbursement_remarks,\n"
            "        )\n"
            "    )",
        ),
        (
            "def prepare_reversal_summary_transactions(\n"
            "    df: pd.DataFrame,\n"
            ") -> tuple[pd.DataFrame, pd.DataFrame]:",
            "def prepare_reversal_summary_transactions(\n"
            "    df: pd.DataFrame,\n"
            "    *,\n"
            "    allow_unknown_disbursement_remarks: bool = False,\n"
            ") -> tuple[pd.DataFrame, pd.DataFrame]:",
        ),
        (
            "    unusual_df, all_excluded_indices, categorized_counts = (\n"
            "        _collect_validation_unusual_transactions(result)\n"
            "    )",
            "    unusual_df, all_excluded_indices, categorized_counts = (\n"
            "        _collect_validation_unusual_transactions(\n"
            "            result,\n"
            "            allow_unknown_disbursement_remarks=allow_unknown_disbursement_remarks,\n"
            "        )\n"
            "    )",
        ),
        (
            "def flag_unusual_transactions(df: pd.DataFrame) -> pd.DataFrame:",
            "def flag_unusual_transactions(\n"
            "    df: pd.DataFrame,\n"
            "    *,\n"
            "    allow_unknown_disbursement_remarks: bool = False,\n"
            ") -> pd.DataFrame:",
        ),
        (
            "    validation_unusual_df, _, _ = _collect_validation_unusual_transactions(\n"
            "        deduplicated_df\n"
            "    )",
            "    validation_unusual_df, _, _ = _collect_validation_unusual_transactions(\n"
            "        deduplicated_df,\n"
            "        allow_unknown_disbursement_remarks=allow_unknown_disbursement_remarks,\n"
            "    )",
        ),
    ],
    "cell_calculation.py": [
        (
            "        validation_unusual, excluded, _ = _collect_validation_unusual_transactions(\n"
            "            deduplicated, cell_policy=True,\n"
            "        )",
            "        validation_unusual, excluded, _ = _collect_validation_unusual_transactions(\n"
            "            deduplicated,\n"
            "            cell_policy=True,\n"
            "            allow_unknown_disbursement_remarks=True,\n"
            "        )",
        ),
    ],
}


def _replace_once(source: str, old: str, new: str, label: str) -> tuple[str, bool]:
    if new in source:
        if old in source.replace(new, "", 1):
            raise RuntimeError(f"Grist runtime overlay found mixed source versions in {label}")
        return source, False
    if source.count(old) != 1:
        raise RuntimeError(f"Grist runtime overlay source mismatch in {label}")
    return source.replace(old, new, 1), True


def apply_source_overlay(source_root: str | Path) -> bool:
    root = Path(source_root)
    changed = False
    for filename, replacements in REPLACEMENTS.items():
        path = root / filename
        if not path.is_file():
            raise RuntimeError(f"Grist runtime source file is missing: {filename}")
        source = path.read_text(encoding="utf-8")
        original = source
        for old, new in replacements:
            source, replaced = _replace_once(source, old, new, filename)
            changed = changed or replaced
        if source != original:
            path.write_text(source, encoding="utf-8")
    return changed


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("source_root", nargs="?", default="/app/finpay_pipeline")
    args = parser.parse_args()
    changed = apply_source_overlay(args.source_root)
    print("Applied active cell source overlay" if changed else "Active cell source overlay already present")


if __name__ == "__main__":
    main()
