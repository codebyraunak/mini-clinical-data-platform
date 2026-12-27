# Mini Clinical Data Platform

Clinical ETL pipeline, de-identification layer, privacy-preserving aggregate query engine, and 5-view local Clinical Research Console built for **Dumroo Hackathon 2026 (Problem 3: Healthcare)**.

Point the CLI at any folder containing `patients.csv`, `conditions.csv`, `medications.csv`, and `observations.csv`. It validates, cleans, normalizes, de-identifies, and loads the dataset into a zone-map-sorted DuckDB store exposed strictly through an aggregate-only FastAPI backend (`127.0.0.1` only) — with zero hardcoded patient IDs, keys, paths, or dashboard numbers.

> Raw CSV files, generated `.duckdb` databases, and sidecar query history/audit files are excluded from git. Download the MITRE Coherent CSV dataset separately and pass its folder path to `--data-dir`.

## Problem Statement & Solution

Real EHR exports arrive with malformed rows, exact duplicates, mixed timestamp formats, non-standard drug strings, conflicting lab units, and direct patient identifiers (`SSN`, names, addresses, coordinates). Sharing them for clinical research requires fixing data quality without silent data loss while preventing both direct re-identification and indirect multi-query disclosure.

This platform solves both halves end-to-end:
1. **Audited clinical ETL:** Streams raw CSVs (`utf-8-sig` BOM handling, duplicate-header rejection, exact column-count checks, 128-bit exact deduplication), normalizes dates/generics/UCUM units, repairs inverted `STOP < START` medication rows non-destructively (`stop_date = NULL`, logged as `FLAGGED_KEPT`), and computes a transparent **Data Quality Score (`0–100`)**.
2. **Verified de-identification:** Strips 19 direct and quasi-identifying columns, replaces linkage IDs (`Id`/`PATIENT`, `ENCOUNTER`, `PAYER`) with 96-bit HMAC-SHA256 pseudonyms (ephemeral or validated env salt, never saved to DuckDB), shifts dates consistently per patient within `±180` days while preserving exact pre-shift ages, and runs real post-load PII scans (schema check + raw identifier probes + DuckDB SSN/UUID regex scans across all 7 tables) plus exact DuckDB SQL verification of birth-date shifts, cross-table intervals, and ages.
3. **Persisted global privacy firewall:** Enforces clinical-only query schemas (`extra="forbid"` rejects demographic/PII fields with HTTP `422`), `k >= 10` small-cell suppression (including `0`), complement-to-universe blocking, and pairwise + 3-query triangulation differencing detection stored in a cross-platform file-locked (`fcntl` / `msvcrt`), fail-closed global history beside DuckDB.
4. **5-View Clinical Research Console:** A lightweight, zero-framework HTML/CSS/JS research interface (`Overview`, `Clinical Research`, `Privacy Center`, `Data Quality Center`, `Research Insights`) with inline SVG charts, Cohort A vs. B comparison, live non-PII blocked-query audit history, and safe JSON/CSV aggregate exports.

## Technology Stack

- **Backend & ETL:** Python 3.12, DuckDB, FastAPI, Pydantic v2, Uvicorn
- **Frontend:** Semantic HTML5, modern CSS (`light-dark()`, container queries, accessible tabs), vanilla ES modules, inline SVG charts (zero external JS/chart libraries)
- **Testing:** Pytest, FastAPI `TestClient`, multi-thread & multi-process concurrency harness

## Quick Start

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

Run the full pipeline, primary research question, and all 7 isolated synthetic bad-input/privacy tests in one command:

```bash
python -m clinical_platform run \
  --data-dir /path/to/coherent-clinical-data-csv \
  --out-db clinical.duckdb \
  --with-break-tests
```

On the MITRE Coherent dataset (`1,891,032` rows across 4 CSVs), this produces:
- **Admitted:** `1,889,783` clean rows (`3,539` patients, `35,874` conditions, `371,210` medications, `1,479,160` observations)
- **Quarantined / Flagged:** `1,249` `EXACT_DUPLICATE` observations quarantined (`REJECTED`); `70` `STOP_BEFORE_START` medications repaired with `stop_date = NULL` (`FLAGGED_KEPT`)
- **Data Quality Score:** `99.22 / 100` (`Grade A`)
- **Verified PII Audit:** `PASSED` (`0` leaks across `1,783` probes, schema check, and SSN/UUID regex scan over all 7 tables)
- **Verified Date-Shift Proof:** `3,539 / 3,539` patients shifted (`±180` days), `intervals=OK`, `ages=OK`, headline answer **`66 == 66`** (also independently verified via raw pandas cross-check `check.py` returning `66`)

Start the local Clinical Research Console and API (bound strictly to `127.0.0.1`):

```bash
python -m clinical_platform serve --db clinical.duckdb --host 127.0.0.1 --port 8000
# Research Console: http://127.0.0.1:8000
# OpenAPI / Swagger: http://127.0.0.1:8000/docs
```

## 5-View Clinical Research Console

1. **Overview:** Patients/conditions/medications/observations KPIs, accepted vs. quarantined/flagged totals, headline research question (`66`) with 5-stage attrition funnel, SVG Data Quality Score ring gauge with documented formula, and clickable example research questions.
2. **Clinical Research:** Structured cohort builder (diagnosis, generic medication, canonical lab, timing relative to first start), `k >= 10` catalog shortcuts, Cohort A vs. B privacy-guarded comparison, and explainable query summaries.
3. **Privacy Center:** Verified PII audit breakdown (probes, schema check, regex scan, stripped columns), SQL-verified date-shift proof, fail-closed firewall guardrails & honest limits, live persisted Query Audit Trail (`allowed` and `blocked` attempts), and interactive runner for all 7 synthetic adversarial tests.
4. **Data Quality Center:** Per-table ingestion & quarantine/flag metrics, non-PII missing-value breakdown, canonical lab unit table, normalization rule counts, and statistical warnings (including bimodal Synthea Globulin `10834-0`).
5. **Research Insights:** Inline SVG condition and medication distributions (`k >= 10`), selectable lab value histogram with complementary bin suppression and `P10–P90` quantiles (never raw single-patient `MIN`/`MAX`), yearly de-identified activity trends (`±180`-day disclaimer), plus safe JSON/CSV aggregate report downloads.

## 7-Step Hackathon Demonstration Flow

Use this 5-minute walkthrough to demonstrate the platform end-to-end to judges:

1. **Frame the healthcare data problem:** Explain that raw EHR CSVs mix messy dates, conflicting lab units, duplicate rows, and 19 direct/quasi-identifying fields—so naive ingestion either corrupts clinical counts or leaks patient identities.
2. **Ingest raw data in one command:** Run `python -m clinical_platform run --data-dir <csv-folder> --out-db clinical.duckdb --with-break-tests` to show streaming validation, `1,249` quarantined duplicates, `70` non-destructively repaired `STOP < START` rows, and `7/7` synthetic break tests passing.
3. **Inspect data quality & normalization:** Open **Data Quality Center** in the web console to show the `99.22 / 100 (Grade A)` formula, missing-value breakdown, canonical UCUM lab units, and the honest bimodal Globulin (`10834-0`) warning.
4. **Prove patient identity protection:** Switch to **Privacy Center** to show the 19 stripped columns, ephemeral 96-bit HMAC pseudonyms, `0` leaks across `1,783` probes + schema + regex scans, and SQL-verified date-shift invariance (`66 == 66`, `intervals=OK`, `ages=OK`).
5. **Build clinical cohorts interactively:** Open **Clinical Research**, click **Headline question** to confirm **`66`** adult Type 2 diabetes patients on metformin with post-start HbA1c `> 5.7%`, and run **Cohort Comparison** to compare two cohorts side-by-side through the same firewall.
6. **Trigger the privacy firewall live:** Click **Unmatched code (<10)** to trigger an HTTP `403 SUPPRESSED_SMALL_CELL` refusal, send a disallowed `{"race": "white"}` payload via `curl` to trigger HTTP `422`, and refresh **Privacy Center** to show the blocked attempt recorded in the persisted non-PII Query Audit Trail.
7. **Explore safe research insights & export:** Open **Research Insights** to inspect condition/medication prevalence charts, the complementary-suppressed HbA1c histogram (`P10–P90` quantiles, zero raw `MIN`/`MAX`), yearly de-identified trends, and download a safe aggregate JSON or CSV report.

## CLI Commands

| Command | Purpose |
|---|---|
| `python -m clinical_platform run --data-dir <dir>` | Run full ETL, de-identification, SQL date-shift verification, and headline query (`--no-date-shift`, `--with-break-tests`, `--serve`, `--json`) |
| `python -m clinical_platform query --db clinical.duckdb --research-question` | Print headline research cohort answer and funnel as JSON |
| `python -m clinical_platform query --db clinical.duckdb --snomed 44054006 --drug metformin --min-age 18 --loinc 4548-4 --lab-op ">" --lab-value 5.7 --lab-timing after` | Run a parameterized aggregate cohort query from CLI (shares the same persisted global firewall as the API) |
| `python -m clinical_platform bonuses --db clinical.duckdb` | Print verified date-shift proof and global firewall status |
| `python -m clinical_platform break-tests` | Run all 7 isolated synthetic bad-input and privacy attack tests |
| `python -m clinical_platform serve --db clinical.duckdb --host 127.0.0.1 --port 8000` | Launch the local FastAPI server and 5-view Research Console on `127.0.0.1` |

## Testing Methodology

```bash
pytest -v
```

The automated test suite executes **50 tests** covering:
- **Normalizers & validation:** Calendar/leap-year dates, UTC timezone offset bounds, generic drug parsing, UCUM/IFCC unit conversion, sanitized quarantine reasons, extra-column/short CSV row rejection, UTF-8 BOM, and duplicate headers.
- **Privacy & verification:** Weak-salt rejection, 96-bit HMAC determinism, active negative PII leak detection (catching injected PII columns, raw SSNs, raw UUIDs, and leaked probes), and non-hardcoded date-shift SQL tamper detection.
- **Firewall & concurrency:** `extra="forbid"` schema rejection (`422`), SQL `LIKE` wildcard escaping, `k >= 10` suppression, complement & differencing blocks, fail-closed history capacity & corruption handling, persistence across restarts and separate CLI processes, plus 12-thread and 4-process race-condition tests.
- **Analytics, exports & real dataset:** Overview, Privacy Center, Data Quality Center, Research Insights (`P10–P90` + complementary bin suppression), Cohort Comparison, JSON/CSV exports, 7 synthetic break tests, and full integration verification against the real MITRE Coherent CSV dataset (skips cleanly if dataset is not present locally).

## Documentation & Repo Layout

- **[System Architecture](docs/ARCHITECTURE.md)** — Module breakdown, DuckDB schema & zone-map sorting, Data Quality Score formula, 3-layer privacy model, and limitations
- **[API Reference](docs/API.md)** — Complete endpoint catalog, Pydantic schemas, decision codes, and `curl` examples
- **[Design Notes & AI Log](DESIGN_AND_AI_LOG.md)** — One-page architectural rationale, multi-query defense analysis, limits, and AI development log
- **[Presentation Deck](docs/Mini_Clinical_Data_Platform.pptx)** — 9-slide hackathon presentation deck

```text
clinical_platform/
├── config.py              # Required headers, 19 stripped PII cols, k=10 floor, reference codes
├── ingest.py              # BOM/header/exact-row-length CSV validation, 128-bit dedupe, quarantine
├── normalize.py           # Clinical validation, STOP<START repair, missing-value & raw trackers
├── privacy.py             # Validated 96-bit HMAC pseudonyms, ±180d shift, 3-layer PII scanner
├── report.py              # Sorted DuckDB bulk load, Data Quality Score, SQL shift proof
├── pipeline.py            # Orchestrates ingest -> normalize -> privacy -> report
├── normalizers/           # dates.py, drugs.py, units.py
├── query_engine.py        # Parameterized SQL, extra=forbid, cross-platform fail-closed firewall & audit log
├── analytics.py           # Privacy-safe Overview, Privacy/Quality Centers, Insights, Compare, Exports
├── break_tests.py         # 7 isolated synthetic bad-input and privacy attack tests
├── api.py                 # FastAPI endpoints, static console, sanitized 500 handler
├── cli.py                 # CLI entrypoints (`run`, `query`, `bonuses`, `break-tests`, `serve`)
└── static/                # 5-view Research Console (index.html, styles.css, app.js)
docs/
├── ARCHITECTURE.md        # System architecture, schema, quality formula, threat model
├── API.md                 # Full REST API documentation
└── Mini_Clinical_Data_Platform.pptx
tests/                     # 50 unit, security, concurrency, analytics, API & real-dataset tests
DESIGN_AND_AI_LOG.md       # One-page design notes and AI log
```

## Known Limitations & Future Scope

- **No differential privacy noise:** Deliberately omitted so local benchmark results stay exact (`66`) and easy to audit; production multi-user deployments should layer calibrated `(epsilon, delta)` noise with durable user/org budgets and query-seeded determinism.
- **Local single-host scope:** Binds strictly to `127.0.0.1` without user authentication. Multi-user deployment requires SSO/RBAC over TLS, centralized state locking (PostgreSQL/Redis), and rate limits.
- **Differencing bounds:** Pairwise and 3-query bitmask checks prevent simple differencing and triangulation but cannot defeat arbitrary k-way linear reconstruction or cross-host collusion.
- **Offline mappings & exact deduplication:** Drug and UCUM rules run offline without external APIs (unseen brand-only strings fall back to lowercase), only exact duplicates are dropped, and HIPAA Safe Harbor age `> 89` top-coding is left for production export tiers.
