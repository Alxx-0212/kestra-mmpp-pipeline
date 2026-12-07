# LinkAja Agent Guide

Read [`README.md`](README.md) before changing LinkAja behavior. It is the
canonical workflow, schema, calculation, and operating contract.

## Scope

- Package: `linkaja_fee_pipeline/**`
- Daily workflow: `workflows/linkaja_fee_pipeline.yml`
- Monthly workflow: `workflows/linkaja_monthly_materialization.yml`
- Compatibility entry point: `linkaja_pipeline.py`
- Migrations: `migrations/`
- Operational queries: `queries/`
- Learning-only dbt: `dbt/`

The dbt project is not called by Kestra. PostgreSQL migrations, Python
persistence, and the published monthly snapshot remain the production path.

## Invariants

- Aggregate by `cluster_id + transaction_id`; never sum `Balance` or both sides of an internal transfer.
- Resolve reversals only through exact `Original Transaction ID` in the same cluster and retain finalized reversal timestamps. Daily fees are gross and do not deduct originals; monthly settlement retains its own cutoff rules.
- Daily loads replace affected transaction IDs; monthly publication replaces one `cluster_id + report_month` snapshot.
- Daily load-generation currentness is scoped to exact logical source identity
  (`cluster_id + source_file + source date range`), never merely overlapping
  observed date envelopes. `linkaja_raw_transactions` is the current fact state;
  `linkaja_ledger_versions` is append-only evidence and is not rewritten to
  simulate a current-version flag. Historical versions remain retained for
  audit/backfill analysis.
- Daily expected recharge counts completed original `Digipos B2B Transfer`
  transaction facts whose aggregated company Purchase Account credit is
  positive, at Rp200 each. Daily
  in-cluster fees sum recorded `Fee` values on completed original
  `Digipos B2B Transfer In Cluster` ledger rows; never substitute a fixed Rp20
  for a transaction count. Blank source fees contribute no amount and the
  count of originals with no recorded fee is exposed in the execution result.
  Keep monthly settlement rules separate.
- A cell-versus-cluster fee-total mismatch is non-blocking: persist its totals,
  difference, and `UNRECONCILED` status in `linkaja_daily_fee_reconciliations`.
  Keep the existing Google Sheet layout; values must follow the gross daily
  calculation. Structural transaction and cell-mapping failures remain
  blocking.
- Keep unresolved reversals as unusual data; never infer them from amount/date/outlet.
- Never edit an applied migration. Add the next migration and document rollback.
- Before a historical backfill, preserve all source loads and process source
  generations chronologically. A replacement file may update current facts for
  transaction IDs it contains; absent rows are not inferred deleted without an
  explicit complete-period replacement contract.

Use [shared validation](../docs/validation.md), [security](../docs/security.md), and [lane rules](../docs/agent-lanes.md) for repository-wide procedures.

## Monthly fee contract

- Digipos eligibility requires scenario `Digipos B2B Transfer Fee` and
  transaction-grain `source_fee = 200`.
- Digipos payable is Rp200 per eligible active original transaction.
- A completed linked reversal before the cutoff makes its original inactive.
- `company_credit` is reconciliation evidence only; it does not determine the
  Digipos payable amount.
- PPOB payable is the active `source_fee` for
  `General to Purchase B2B Transfer Agent Telco`.
- Missing active PPOB fees must produce null net/payable values,
  `INCOMPLETE_MISSING_FEE`, and data-quality counts, not zero.
- Unresolved reversals remain a separate unusual report and are not assigned to
  Digipos or PPOB from their amount.
- `linkaja_monthly_fee_summary_v` is the canonical published summary surface.
- Late raw data updates the live views, not the frozen monthly snapshot. Use the
  refresh-candidate query, then explicitly preview and republish the affected
  cluster-month.

## Validation

```bash
python3.11 -m compileall -q linkaja_fee_pipeline tests
python3.11 -m unittest discover -s linkaja_fee_pipeline/tests
git diff --check
docker build -f linkaja_fee_pipeline/Dockerfile -t linkaja-fee-pipeline:3.11 .
```

The PostgreSQL integration tests require a dedicated disposable
`LINKAJA_TEST_DSN`; they truncate LinkAja-owned test tables.

## Production Database Configuration

The target architecture is one shared PostgreSQL instance with a separate
`linkaja` database. On 2026-12-01, the production workflow source read from the
host referenced `LINKAJA_DB_*`; a sanitized environment check found the required
secret names and a database-name value matching `linkaja`. Secret values, the
registered Kestra revision, live catalog/schema version, and pipeline-role
privileges were not inspected. The 2026-12-01 run reached the cell-fee
reconciliation calculation, but that does not establish that the new
reconciliation migration is deployed.

### Database Provisioning

The shared Compose provisioner (`docker/provision/01-provision-databases.sh`)
creates missing databases/roles but also reapplies passwords and ownership for
FinPay and every other configured database. FinPay is already provisioned in
production; do not run the shared provisioner just to add LinkAja. If `linkaja`
and its role exist, only the LinkAja schema migrations are needed. If they do
not exist, use a separately reviewed LinkAja-only DBA/provisioning action.

### Kestra Secrets

Production LinkAja workflows require these Kestra secrets (namespace `finance.linkaja`):

- `LINKAJA_DB_HOST`
- `LINKAJA_DB_PORT`
- `LINKAJA_DB_NAME` (default: `linkaja`)
- `LINKAJA_DB_USER` (default: `linkaja`)
- `LINKAJA_DB_PASSWORD`

The Compose environment secret provider resolves these from base64
`SECRET_LINKAJA_DB_*` entries in protected `.env_encoded`. A sanitized
production check on 2026-12-01 found all required secret names and a database
name matching `linkaja`; secret values were not printed. This does not verify
database connectivity, role privileges, the registered Kestra revision, or the
live schema version. Never commit `.env_encoded` or real secret values.

The DSN helper defaults to the `LINKAJA_DB_` prefix:
```python
from linkaja_fee_pipeline import linkaja_postgres_dsn_from_env
dsn = linkaja_postgres_dsn_from_env()  # uses LINKAJA_DB_*
```

### Cutover from FinPay Database

The latest production workflow source read on 2026-12-01 references
`LINKAJA_DB_*`, but the registered Kestra revision and live database catalog
were not queried. A production daily execution reached the cell-fee
reconciliation guard and failed before its persistence transaction committed.
The new migration and non-blocking reconciliation behavior in this worktree
have not been deployed. If LinkAja history may still reside in `finpay`, keep
that history boundary explicit; any continuity transfer requires a separately
reviewed backup and replay plan. The former wildcard `pg_dump | psql` example
was removed because it was not validated against production dependencies/ownership.

After a reviewed transfer (or an explicit fresh-start decision), provision and
verify the `linkaja` target, configure `LINKAJA_DB_*` Kestra secrets, deploy
only the LinkAja flows, and run dry-run plus a full canary before switching the
active writer.

## Kestra API Trigger Guide

LinkAja flows are manual. They have no schedule trigger and are executed through
the Kestra API.

Set credentials in the calling shell without printing them:

```bash
export KESTRA_URL="http://localhost:8081"
export KESTRA_TENANT="main"
export KESTRA_USER="..."
export KESTRA_PASSWORD="..."
```

Execution endpoint:

```text
POST /api/v1/{tenant}/executions/{namespace}/{flow_id}
```

Poll execution state with:

```text
GET /api/v1/{tenant}/executions/{execution_id}
```

Only `SUCCESS` is successful. Inspect task states and logs for other terminal
states.

### Daily flow

Flow:

```text
finance.linkaja.linkaja_fee_pipeline_v1
```

Inputs:

| Input | Type | Required | Default | Meaning |
|---|---|---:|---|---|
| `source_file` | FILE | yes | - | One LinkAja CSV export for one cluster. |
| `source_filename` | STRING | no | empty | Original basename when Kestra stores the upload as a temporary `.upl` path. |
| `dry_run` | BOOL | no | `false` | Validate and normalize without PostgreSQL persistence. |
| `write_gsheet` | BOOL | no | `true` | After PostgreSQL succeeds, update the shared `LinkAja` fee summary only. |

Filename contract:

```text
laporan-<cluster_id>-....csv
```

Trigger one CSV:

```bash
curl --fail-with-body --silent --show-error \
  --user "$KESTRA_USER:$KESTRA_PASSWORD" \
  -X POST \
  -F "files=@/absolute/path/laporan-411311-july.csv;filename=source_file" \
  -F "source_filename=laporan-411311-july.csv" \
  -F "dry_run=false" \
  -F "write_gsheet=true" \
  "$KESTRA_URL/api/v1/$KESTRA_TENANT/executions/finance.linkaja/linkaja_fee_pipeline_v1"
```

### Production daily backfill gate

Before a LinkAja backfill, verify a database backup and current source-load/raw
counts. Run a dry-run canary, then one database+Sheet canary. Process CSVs in
ascending source/report date, one Kestra execution at a time; stop on any state
other than `SUCCESS`. After backfill, reconcile each cluster's file/row/date
coverage against the input inventory and verify append-only ledger versions.

Create and verify a backup before production migration/backfill (use approved
secret handling, not inline credentials):

```bash
pg_dump --format=custom --file="$BACKUP_FILE" "$PROD_DATABASE_URL"
pg_restore --list "$BACKUP_FILE" >/dev/null
```

Check `USAGE`/`CREATE` on the target schema and required DML privileges for
`linkaja_raw_transactions`, `linkaja_source_loads`, and
`linkaja_ledger_versions` using the production pipeline role. Do not substitute
a DBA account for this check.

Use the target pipeline role for a read-only privilege preflight before
production:

```sql
SELECT current_user,
       has_schema_privilege(current_user, 'public', 'USAGE') AS public_usage,
       has_schema_privilege(current_user, 'public', 'CREATE') AS public_create;

SELECT has_table_privilege(current_user, 'linkaja_raw_transactions', 'SELECT,INSERT,UPDATE,DELETE'),
       has_table_privilege(current_user, 'linkaja_source_loads', 'SELECT,INSERT,UPDATE,DELETE'),
       has_table_privilege(current_user, 'linkaja_ledger_versions', 'SELECT,INSERT,UPDATE,DELETE');
```

Source-load supersession is scoped to exact logical file identity
(`cluster_id`, basename, and source date range). A merely overlapping date range
must not make the rest of a prior file disappear from current evidence.
Ledger-version currentness is independently scoped to staged transaction IDs;
prior versions remain available for audit.

The daily backfill does not finalize monthly fees or waive unresolved reversals.
Keep monthly `publish=false` until source coverage, close cutoffs, and Finance
waiver approval have been reviewed.

The daily fee flow validates the CSV, writes normalized artifacts, applies
pending schema migrations, replaces affected current transaction IDs, refreshes
daily fee facts, and records append-only source evidence after the versioned
source migration is deployed. It does not calculate or publish the cluster
detail worksheet; that belongs to a separate detail workflow. Submit
chronological source generations one at a time when replacement order matters.

### Monthly flow

Flow:

```text
finance.linkaja.linkaja_monthly_materialization_v1
```

Current inputs:

| Input | Type | Required | Default | Meaning |
|---|---|---:|---|---|
| `cluster_id` | STRING | yes | - | LinkAja cluster. |
| `report_month` | STRING | yes | - | `YYYY-MM` or `YYYY-MM-01`. |
| `calculation_cutoff` | STRING | yes | - | Exclusive local Asia/Makassar cutoff, on or after the next month. |
| `publish` | BOOL | no | `false` | Preview when false; replace one cluster-month snapshot when true. |
| `write_gsheet` | BOOL | no | `true` | Write/update the month-and-cluster worksheet after calculation. |

Preview a month:

```bash
curl --fail-with-body --silent --show-error \
  --user "$KESTRA_USER:$KESTRA_PASSWORD" \
  -X POST \
  -F "cluster_id=411311" \
  -F "report_month=2026-07" \
  -F "calculation_cutoff=2026-08-10T00:00:00" \
  -F "publish=false" \
  -F "write_gsheet=true" \
  "$KESTRA_URL/api/v1/$KESTRA_TENANT/executions/finance.linkaja/linkaja_monthly_materialization_v1"
```

Review these artifacts before publication:

```text
linkaja_monthly_result.json
linkaja_daily_raw_calculation.csv
linkaja_unresolved_reversals.csv
```

Publish only after source coverage, unresolved reversals, fee completeness, and
Finance approval have been reviewed:

```bash
curl --fail-with-body --silent --show-error \
  --user "$KESTRA_USER:$KESTRA_PASSWORD" \
  -X POST \
  -F "cluster_id=411311" \
  -F "report_month=2026-07" \
  -F "calculation_cutoff=2026-08-10T00:00:00" \
  -F "publish=true" \
  "$KESTRA_URL/api/v1/$KESTRA_TENANT/executions/finance.linkaja/linkaja_monthly_materialization_v1"
```

The current monthly flow publishes database analysis artifacts only. The
hardened plan adds explicit evidence cutoffs, source expectations, unresolved
waivers, frozen reversal edges, and a `FINAL_WITH_WAIVERS` state before this
flow is treated as an authoritative Odoo settlement. Monthly Google sheets are
explicitly marked `PREVIEW - NOT FINAL` when `publish=false`; unresolved rows and
fee completeness counts remain visible in the worksheet.
