# Dependency And Image Matrix

Each domain owns its package-local manifest; its images may share that manifest
when they share a runtime contract. Do not move domain dependencies into a
monorepo-wide manifest. Builder stages copy only the runtime virtual environment
into the final image where that build pattern is used.

| Runtime | Manifest | Dockerfile/image |
|---|---|---|
| FinPay reporting and DigiPOS scraping | `finpay_pipeline/requirements.txt` | `Dockerfile` / `finpay-pipeline:3.11`, `Dockerfile.cell-scraper`, `Dockerfile.digipos-scraper`; cell-reporting extends the base image |
| FinPay Top-Up | `finpay_topup_pipeline/requirements-finpay-topup.txt` | `finpay_topup_pipeline/Dockerfile` / `finpay-topup-pipeline:3.11` |
| Telegram | `services/telegram_bot/requirements.txt` | `services/telegram_bot/Dockerfile` / `mmpp-telegram-bot:local` |
| LinkAja | `linkaja_fee_pipeline/requirements.txt` | `linkaja_fee_pipeline/Dockerfile` / `linkaja-fee-pipeline:3.11` |
| Superset/MCP | image-managed, optional profile | `services/superset/Dockerfile` / `mmpp-superset:6.1.0-postgres-mcp` |
| ngrok | vendor image | `ngrok/ngrok:3.39.8-debian` |

`finpay_pipeline/requirements.txt` is the sole FinPay manifest used by its base,
cell-scraper, and DigiPOS scraper images; cell-reporting inherits from the base.
It combines reporting and scraper Python dependencies, preserving the scraper
pins `kestra==2.0.0` and `openpyxl==3.1.5` and adding the matching
`playwright==1.58.0` client. Chromium remains supplied by the pinned Playwright
browser images.
`finpay_topup_pipeline/requirements-finpay-topup.txt` owns Kestra, PostgreSQL, requests,
OpenPyXL, and YAML parsing. Each runtime installs its package-local manifest.
The Telegram manifest owns FastAPI/Uvicorn, python-telegram-bot, PostgreSQL, and
Excel export. LinkAja remains independent from FinPay and Telegram.

When a manifest changes, rebuild every consuming image and run behavior tests
inside each affected image. Avoid dependency upgrades in the same change as a workflow/schema
migration unless the upgrade is required and separately documented.

The FinPay base, Top-Up, Telegram, LinkAja, and Superset Dockerfiles use a
`builder` stage plus a minimal `runtime` stage. FinPay scraper images extend the
matching Playwright browser base directly. Optional Superset is built only when
the `optional-dashboard` Compose profile is enabled.
