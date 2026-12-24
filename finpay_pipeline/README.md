# FinPay Pipelines

`finpay_cluster_cell/` is the active FinPay reporting project. `finpay_cluster/`
retains the previous-format v5 implementation as a separate legacy project;
legacy workflow completeness is not a release gate for cell reporting. This
index documents their boundaries without providing a shared runtime entry point.

Each project owns its Python implementation, workflows, migrations, and guides:

- `finpay_cluster_cell/`: cell acquisition, calculation, database persistence, and Sheet publication.
- `finpay_cluster/`: previous-format acquisition, v5 reporting, and related monthly processing.

Financial helpers and Sheet writers used by both paths are separate copies, not a
shared project. Keep workflow IDs, artifacts, formulas, and SQL migration contents
unchanged when reorganizing paths.

Cell code imports modules from `finpay_pipeline.finpay_cluster_cell`; legacy v5
code imports modules from `finpay_pipeline.finpay_cluster`. All per-module aliases
at the `finpay_pipeline/` package root are retired, including the former
`cell_*`, `digipos_cells`, and legacy module paths (`classification`, `database`,
`dedup`, `detail_exports`, `digipos_scraper`, `integrity`, `loading`, `monthly`,
`sheets_common`, `summary`, `summary_sheets`, and `unusual_sheets`). Migrate
consumers to the owning project's subpackage before using this layout.

The `finpay_pipeline/` root is a namespace for the two project subpackages; it
has no `__init__.py` or shared function API. Import functions from
`finpay_pipeline.finpay_cluster.*` or `finpay_pipeline.finpay_cluster_cell.*`.
Root module aliases and the former `pipeline.py`/`pipeline_refactored.py`
wrappers are retired; external consumers must use the owning project's modules.

The cell-reporting Dockerfile removes these retired code paths inherited from
an older base image before copying the current packages. Building or publishing
an image is a separate operation and does not follow from editing this repository.
All FinPay image builds share this package's `requirements.txt`; Playwright-based
scraper images provide Chromium through their browser base image. See the
[monorepo dependency matrix](../docs/dependencies.md).

- [Cell-format guide](finpay_cluster_cell/docs/operating-guide.md) and
  [cell-format production replication](finpay_cluster_cell/docs/production-replication.md).
- The independent monthly fee summary is `finpay_cluster_cell/workflows/finpay_cell_monthly_fee_summary_v1.yml`; it reads one selected month from `finpay_txn`, rewrites only that month's block in the existing Sheet13 tab, and does not require an image build.
- [Legacy v5 guide](finpay_cluster/docs/operating-guide.md),
  [reversal/monthly implementation plan](finpay_cluster/docs/reversal-monthly-implementation-plan.md),
  and [legacy release notes](finpay_cluster/docs/production-replication.md).
- Shared infrastructure is documented in the [repository README](../README.md).

For current workflows, data contracts, and pending work, follow the owning
project guide and plan linked above.

The Compose flow-deploy job reads both project `workflows/` directories. Cell
and legacy migrations are explicitly selected from their respective `migrations/`
directories; relocating a file does not run it or authorize a database change.
The separate `finpay_pipeline_grist/` package remains outside this migration: its
Dockerfile and cell imports still reference pre-split paths. Its synthetic scraper
fixtures now import the canonical `finpay_pipeline.finpay_cluster.digipos_scraper`
module; the remaining Grist compatibility work is separate.

The active validation gate is `finpay_cluster_cell`:

```bash
docker run --rm --pull never --network none \
  -e PYTHONDONTWRITEBYTECODE=1 -v "$PWD:/app:ro" -w /app \
  finpay-pipeline:3.11 python -m unittest discover \
  -s finpay_pipeline/tests -p 'test_cell*.py'
```

Validate changed cell flows with pinned Kestra. Run legacy v5 workflow tests
when changing `finpay_cluster`; legacy workflow completeness is not required for
cell-only changes. Persistence tests use synthetic data and disposable databases.
Real Sheet canaries require separate approval for the exact workbook, tabs, date,
and operations.

The former package-level document paths remain as compatibility indexes:
[production replication](PRODUCTION_REPLICATION.md) and
[monthly implementation plan](FINPAY_REVERSAL_MONTHLY_IMPLEMENTATION_PLAN.md).
