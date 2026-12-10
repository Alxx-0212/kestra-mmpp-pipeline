# FinPay Pipelines

FinPay reporting retains two independent paths: previous-format FinPay v5 and
cell-format reporting. This index preserves the package entry point; it does not
change workflow behavior.

Each project owns its Python implementation, workflows, migrations, and guides:

- `cell_format/`: cell acquisition, calculation, database persistence, and Sheet publication.
- `legacy/`: previous-format acquisition, v5 reporting, and related monthly processing.

Financial helpers and Sheet writers used by both paths are separate copies, not a
shared project. Root Python modules and package exports are compatibility facades
for existing imports. Keep workflow IDs, artifacts, formulas, and SQL migration
contents unchanged when reorganizing paths.

- [Cell-format guide](cell_format/docs/operating-guide.md) and
  [cell-format production replication](cell_format/docs/production-replication.md).
- [Legacy v5 guide](legacy/docs/operating-guide.md),
  [reversal/monthly implementation plan](legacy/docs/reversal-monthly-implementation-plan.md),
  and [legacy release notes](legacy/docs/production-replication.md).
- Shared infrastructure is documented in the [repository README](../README.md).

For current workflows, data contracts, and pending work, follow the owning
project guide and plan linked above.

The Compose flow-deploy job reads both project `workflows/` directories. Cell
and legacy migrations are explicitly selected from their respective `migrations/`
directories; relocating a file does not run it or authorize a database change.
Validate changed flows with pinned Kestra and use a disposable database plus
synthetic data for persistence tests. Real Sheet canaries require separate
approval for the exact workbook, tabs, date, and operations.

The former package-level document paths remain as compatibility indexes:
[production replication](PRODUCTION_REPLICATION.md) and
[monthly implementation plan](FINPAY_REVERSAL_MONTHLY_IMPLEMENTATION_PLAN.md).
