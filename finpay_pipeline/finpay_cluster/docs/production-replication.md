# FinPay Legacy V5 Release Notes

These notes group legacy-specific release details. The package build context and
general image-promotion safeguards are in the [cell-format production guide](../../finpay_cluster_cell/docs/production-replication.md).
This page does not authorize production deployment, live writes, database changes,
credential rotation, or destructive actions. Apply the repository's current
[security rules](../../../docs/security.md) and obtain current authorization for
each live operation.

## Build And Validate

The package build context includes legacy source and migrations. Within the
package-wide build setup described in the cell-format guide, build the legacy
scraper image with:

```bash
LEGACY_SCRAPER_IMAGE="$REGISTRY/finpay-digipos-scraper:$RELEASE_ID"
finpay_context | docker build -f finpay_pipeline/Dockerfile.digipos-scraper \
  -t "$LEGACY_SCRAPER_IMAGE" -
```

The packaged import smoke is:

```bash
docker run --rm --pull never --network none "$LEGACY_SCRAPER_IMAGE" python -c \
  "from finpay_pipeline.finpay_cluster.acquisition import acquire_legacy_day"
```

Validate legacy workflows with the pinned native validator, not YAML alone:

```bash
docker run --rm --pull never --network none \
  -v "$PWD/finpay_pipeline/finpay_cluster/workflows:/flows:ro" \
  -v "$PWD/config/kestra-validation.yml:/validation.yml:ro" \
  kestra/kestra:v1.3.26 flow validate /flows --local --config /validation.yml
```

For release rendering, use `--pipeline legacy` with `--base-image` and
`--legacy-scraper-image`. The source image `finpay-digipos-scraper:1.0` maps to
the legacy scraper image. Only the three primary legacy flows are rendered;
compatibility and monthly-flow deployment requires its own explicitly reviewed
release artifact. The renderer writes a new artifact directory and checksum
manifest rather than overwriting source or an existing artifact.

## Database And Credentials

For a fresh `finpay_txn` target, verify the database and role before applying
schema. Daily processing uses
[`001_finpay_daily_source_evidence.sql`](../migrations/001_finpay_daily_source_evidence.sql);
monthly processing additionally uses
[`002_finpay_monthly_model.sql`](../migrations/002_finpay_monthly_model.sql).
Retain
[`001_finpay_transaction_model_legacy_compat.sql`](../migrations/001_finpay_transaction_model_legacy_compat.sql)
for compatibility/rollback. Connect as `finpay_txn` when applying schemas for
enabled workflows. Keep the shared `finpay` database and its Top-Up/Telegram data
untouched; do not turn bootstrap credentials into task credentials.

Legacy Sheet publication additionally uses the Kestra secrets
`FINPAY_SPREADSHEET_WRITER_EMAILS`, `FINPAY_SPREADSHEET_LOCALE`,
`FINPAY_SPREADSHEET_TIMEZONE`, `FINPAY_PROTECTION_EDITOR_EMAILS`, and
`FINPAY_MANDIRI_EDITOR_EMAILS`. Enabled legacy alerts also need
`TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`. Never put passwords, tokens,
service-account keys, or source rows in inputs, logs, code, or Git. Rotate the
historically exposed standalone scraper credential before enabling production
acquisition.

## Legacy Sheet Protection

On previous-format cluster Detail sheets, `FINPAY_MANDIRI_EDITOR_EMAILS`
controls the per-date MANDIRI input cells, while
`FINPAY_PROTECTION_EDITOR_EMAILS` controls other protected cells. Keep the full
Invoice sheet protected and do not put MANDIRI-only editors in the general
protection-editor list. Previous-format Summary/MANDIRI protection behavior
remains separate from cell-format protection.

For Finance decisions, monthly settlement gates, and the historical delivery
record, see the [reversal/monthly implementation plan](reversal-monthly-implementation-plan.md).
