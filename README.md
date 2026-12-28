# Mini Clinical Data Platform

Clinical ETL pipeline, verified de-identification layer, unified privacy-preserving aggregate query engine, and 5-view local Clinical Research Console built for **Dumroo Hackathon 2026 (Problem 3: Healthcare)**.

Point the CLI at any folder containing `patients.csv`, `conditions.csv`, `medications.csv`, and `observations.csv`. It validates, cleans, normalizes, de-identifies, and loads the dataset into a zone-map-sorted DuckDB store exposed strictly through an aggregate-only FastAPI backend (loopback-only `127.0.0.1` by default) — with zero hardcoded patient IDs, keys, paths, or dashboard numbers.

> Raw CSV files, generated `.duckdb` databases, and sidecar query history/audit files are excluded from git. Download the MITRE Coherent CSV dataset separately and pass its folder path to `--data-dir`.

## Problem Statement & Solution

Real EHR exports arrive with malformed rows, exact duplicates, mixed timestamp formats, non-standard drug strings, conflicting lab units, and direct patient identifiers (`SSN`, names, addresses, coordinates). Sharing them for clinical research requires fixing data quality without silent data loss while preventing both direct re-identification and indirect multi-query disclosure.

This platform solves both halves end-to-end:
1. **Audited clinical ETL:** Streams raw CSVs (`utf-8-sig` BOM handling, blank/duplicate-header rejection, exact column-count checks, whitespace-normalized 128-bit exact deduplication, finite-number guards), normalizes dates/generics/UCUM units, repairs invalid medication/condition stop dates (`STOP < START` and `STOP > DEATHDATE + 1 day`) non-destructively (`stop_date = NULL`, logged as `FLAGGED_KEPT`), and computes a transparent **Data Quality Score (`0–100`)**.
2. **Verified de-identification:** Strips 19 direct and quasi-identifying columns, replaces linkage IDs (`Id`/`PATIENT`, `ENCOUNTER`, `PAYER`) with 96-bit HMAC-SHA256 pseudonyms (ephemeral 256-bit or validated `>= 16`-byte env salt, never saved to DuckDB), shifts dates consistently per patient within `±180` days while preserving exact pre-shift ages, and runs real post-load PII scans across all 7 tables plus `pipeline_metadata` (schema check + case-insensitive probes across 100% of raw patient IDs and a 250-patient uniform reservoir sample + DuckDB SSN/UUID/email regex scans) alongside order-independent multiset MD5 SQL verification of birth dates, death dates, stop dates, cross-table intervals, and pre-shift ages.
3. **Unified persisted global privacy firewall:** Enforces clinical-only query schemas (`extra="forbid"` rejects demographic/PII fields and non-finite numbers with HTTP `422`), `k >= 10` small-cell suppression (including `0`), complement-to-universe blocking, and full-history pairwise + 3-query triangulation differencing detection across **all** disclosing endpoints (Cohort Query, Compare, Catalog, Research Insights, and Data Quality Center). State persists in a cross-platform file-locked (`fcntl` / `msvcrt`), oracle-free fail-closed sidecar beside DuckDB, backed by a bounded non-PII `QueryAuditLog` (rolling 500 entries) and primary + complementary `< k` suppression on researcher-facing ETL audit rule counts.
4. **5-View Clinical Research Console:** A lightweight, zero-framework, mobile-responsive HTML/CSS/JS research interface (`Overview`, `Clinical Research`, `Privacy Center`, `Data Quality Center`, `Research Insights`) with inline SVG charts, Cohort A vs. B comparison, live non-PII blocked-query audit history, HTTP security headers, and safe JSON/CSV aggregate exports.

## Technology Stack

- **Backend & ETL:** Python 3.12, DuckDB, FastAPI, Pydantic v2, Uvicorn
- **Frontend:** Semantic HTML5, modern CSS (`light-dark()`, container queries, accessible ARIA tabs), vanilla JS, inline SVG charts (zero external JS/chart libraries)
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
- **Quarantined / Flagged:** `1,249` `EXACT_DUPLICATE` observations quarantined (`REJECTED`); `73` medication stop-date anomalies (`STOP < START` and `STOP > DEATHDATE + 1 day`) repaired non-destructively with `stop_date = NULL` (`FLAGGED_KEPT`), with `< 10` rule breakdowns suppressed complementarily in researcher-facing outputs
- **Data Quality Score:** `99.22 / 100` (`Grade A`)
- **Verified PII Audit:** `PASSED` (`0` leaks across `5,073` probes covering 100% of raw patient IDs + 250-patient reservoir sample, schema check, and SSN/UUID/email regex scan over all 7 tables + `pipeline_metadata`)
- **Verified Date-Shift Proof:** `3,539 / 3,539` patients shifted (`±180` days), order-independent MD5 row digests verified across birth dates, death dates, stop dates, cross-table intervals, and pre-shift ages; headline answer **`66 == 66`** (independently verified via raw pandas cross-check `check.py` returning `66`)

Start the local Clinical Research Console and API (enforces loopback `127.0.0.1` bind by default; non-loopback hosts require `--allow-non-local`):

```bash
python -m clinical_platform serve --db clinical.duckdb --host 127.0.0.1 --port 8000
# Research Console: http://127.0.0.1:8000
# OpenAPI / Swagger: http://127.0.0.1:8000/docs
```

## 5-View Clinical Research Console

1. **Overview:** Patients/conditions/medications/observations KPIs, accepted vs. quarantined/flagged totals, headline research question (`66`) with 5-stage attrition funnel, SVG Data Quality Score ring gauge with documented formula, and clickable example research questions.
2. **Clinical Research:** Structured cohort builder (diagnosis, generic medication with automatic ingredient normalization, canonical lab, timing relative to first start), `k >= 10` catalog shortcuts, Cohort A vs. B privacy-guarded comparison, and explainable query summaries.
3. **Privacy Center:** Verified PII audit breakdown (`5,073` probes, schema check, SSN/UUID/email regex scan, stripped columns), MD5-verified date-shift proof, fail-closed unified firewall guardrails & honest limits, live persisted Query Audit Trail (`allowed` and `blocked` attempts), and interactive runner for all 7 synthetic adversarial tests.
4. **Data Quality Center:** Per-table ingestion & quarantine/flag metrics (with primary + complementary `< 10` rule-count suppression), non-PII missing-value breakdown, firewall-guarded canonical lab unit table, normalization rule counts, and statistical warnings (including bimodal Synthea Globulin `10834-0`).
5. **Research Insights:** Firewall-guarded inline SVG condition and medication distributions (`k >= 10`), selectable DuckDB-binned lab value histogram with complementary bin suppression and `P10–P90` quantiles (never raw single-patient `MIN`/`MAX`), yearly de-identified activity trends (`±180`-day disclaimer), plus safe JSON/CSV aggregate report downloads.

## 7-Step Hackathon Demonstration Flow

Use this walkthrough to demonstrate the platform end-to-end to judges:

1. **Frame the healthcare data problem:** Explain that raw EHR CSVs mix duplicates, unit conflicts, inverted/post-death dates, and 19 direct/quasi-identifying fields—so naive ingestion either corrupts clinical counts or leaks patient identities.
2. **Ingest raw data in one command:** Run `python -m clinical_platform run --data-dir <csv-folder> --out-db clinical.duckdb --with-break-tests` to show streaming validation, `1,249` quarantined duplicates, `73` non-destructively repaired medication stop-date flags, `5,073` PII probes (`0` leaks), MD5 shift proof (`66 == 66`), and `7/7` synthetic break tests passing.
3. **Inspect data quality & normalization:** Open **Data Quality Center** in the web console to show the `99.22 / 100 (Grade A)` formula, missing-value breakdown, `< 10` rule-count suppression, canonical UCUM lab units, and the honest bimodal Globulin (`10834-0`) warning.
4. **Prove patient identity protection:** Switch to **Privacy Center** to show the 19 stripped columns, ephemeral 96-bit HMAC pseudonyms, `0` leaks across `5,073` probes + schema + regex scans, MD5-verified date-shift invariance, and the 7 ready synthetic adversarial checks.
5. **Build clinical cohorts interactively:** Open **Clinical Research**, click **Headline question** to confirm **`66`** adult Type 2 diabetes patients on metformin with post-start HbA1c `> 5.7%`, and run **Cohort Comparison** side-by-side through the same global firewall.
6. **Trigger the privacy firewall live:** Click **Unmatched code (<10)** for an HTTP `403 SUPPRESSED_SMALL_CELL` refusal, send `{"race": "white"}` or `{"lab": {"loinc_code": "4548-4", "operator": ">", "value": "NaN"}}` via `curl` for HTTP `422`, and refresh **Privacy Center** to show blocked attempts persisted in the bounded non-PII Query Audit Trail.
7. **Explore safe research insights & export:** Open **Research Insights** to inspect firewall-guarded condition/medication charts, the complementary-suppressed HbA1c histogram (`P10–P90` quantiles, zero raw `MIN`/`MAX`), yearly de-identified trends, and download a safe aggregate JSON or CSV report.

## CLI Commands

| Command | Purpose |
|---|---|
| `python -m clinical_platform run --data-dir <dir>` | Run full ETL, de-identification, MD5 SQL date-shift verification, and headline query (`--no-date-shift`, `--with-break-tests`, `--serve`, `--json`) |
| `python -m clinical_platform query --db clinical.duckdb --research-question` | Print headline research cohort answer and funnel as JSON |
| `python -m clinical_platform query --db clinical.duckdb --snomed 44054006 --drug metformin --min-age 18 --loinc 4548-4 --lab-op ">" --lab-value 5.7 --lab-timing after` | Run a parameterized aggregate cohort query from CLI (shares the same persisted global firewall as the API) |
| `python -m clinical_platform bonuses --db clinical.duckdb` | Print verified date-shift proof and global firewall status |
| `python -m clinical_platform break-tests` | Run all 7 isolated synthetic bad-input and privacy attack tests |
| `python -m clinical_platform serve --db clinical.duckdb --host 127.0.0.1 --port 8000` | Launch the local FastAPI server and 5-view Research Console (refuses non-loopback hosts unless `--allow-non-local` is passed) |

## Testing Methodology

```bash
pytest -v
```

The automated test suite executes **54 tests** covering:
- **Normalizers & validation:** Calendar/leap-year dates, UTC timezone offset bounds, generic drug parsing, UCUM/IFCC unit conversion, strict UCUM unit sanitization (redacting free-text/names), non-finite `NaN`/`Infinity` CSV & query rejection, `STOP < START` and `STOP > DEATHDATE + 1 day` non-destructive repair, extra-column/short CSV row rejection, UTF-8 BOM, and blank/duplicate headers.
- **Privacy & verification:** Weak-salt rejection, 96-bit HMAC determinism, active negative PII leak detection (prohibited columns, SSNs, UUIDs, emails, case-insensitive probes, word-boundary name checks), and real-tracker MD5 date-shift tamper detection (catching opposite-sign `+5d/-5d` shifts and `stop_date` tampering).
- **Unified firewall & concurrency:** `extra="forbid"` schema rejection (`422`), SQL `LIKE` wildcard escaping, `k >= 10` suppression, complement blocking, cross-endpoint differencing (`Insights -> Cohort`), full-history 3-query triangulation past 25 spacer queries, oracle-free fail-closed capacity/corrupted-state/`build_id` checks, bounded audit log retention, HTTP security headers, CLI loopback bind enforcement, persistence across restarts/CLI calls, plus 12-thread and 4-process race-condition tests.
- **Analytics, exports & real dataset:** Overview, Privacy Center, Data Quality Center (including `< 10` audit rule suppression), Research Insights (`P10–P90` + complementary bin suppression), Cohort Comparison, JSON/CSV exports, 7 synthetic break tests, and full integration verification against the real MITRE Coherent CSV dataset (skips cleanly if dataset is not present locally).

## Documentation & Repo Layout

- **[System Architecture](docs/ARCHITECTURE.md)** — Module breakdown, DuckDB schema & zone-map sorting, Data Quality Score formula, 3-layer privacy model, and limitations
- **[API Reference](docs/API.md)** — Complete endpoint catalog, security headers, Pydantic schemas, decision codes, and `curl` examples
- **[Design Notes & AI Log](DESIGN_AND_AI_LOG.md)** — One-page architectural rationale, multi-query defense analysis, limits, and AI development log
- **[Presentation Deck](docs/Mini_Clinical_Data_Platform.pptx)** — 9-slide hackathon presentation deck

```text
clinical_platform/
├── config.py              # Required headers, 19 stripped PII cols, k=10 floor, dynamic date bounds
├── ingest.py              # BOM/blank/duplicate header checks, exact row-length validation, 128-bit dedupe
├── normalize.py           # Clinical validation, STOP<START & STOP>DEATH repair, MD5 shift trackers
├── privacy.py             # Validated 96-bit HMAC pseudonyms, ±180d shift, case-insensitive/regex PII scanner
├── report.py              # Collision-free atomic DuckDB load, Data Quality Score, MD5 SQL shift proof
├── pipeline.py            # Orchestrates ingest -> normalize -> privacy -> report + post-persist metadata scan
├── normalizers/           # dates.py, drugs.py, units.py
├── query_engine.py        # Parameterized SQL, extra=forbid, oracle-free full-history firewall & bounded audit log
├── analytics.py           # Firewall-guarded Overview, Privacy/Quality Centers, Insights, Compare, Exports
├── break_tests.py         # 7 isolated synthetic bad-input and privacy attack tests
├── api.py                 # FastAPI endpoints, HTTP security headers, serialized break tests, sanitized 500s
├── cli.py                 # CLI entrypoints (`run`, `query`, `bonuses`, `break-tests`, `serve` + loopback guard)
└── static/                # 5-view responsive Research Console (index.html, styles.css, app.js)
docs/
├── ARCHITECTURE.md        # System architecture, schema, quality formula, threat model
├── API.md                 # Full REST API documentation
└── Mini_Clinical_Data_Platform.pptx
tests/                     # 54 unit, security, concurrency, analytics, API & real-dataset tests
DESIGN_AND_AI_LOG.md       # One-page design notes and AI log
```

## Known Limitations & Future Scope

- **No differential privacy noise:** Deliberately omitted so local benchmark results stay exact (`66`) and auditable; production multi-user deployments should layer calibrated `(epsilon, delta)` discrete Laplace/Gaussian noise with durable per-user/org budgets and query-seeded determinism.
- **Local single-host scope:** Enforces loopback `127.0.0.1` binding by default without user authentication. Multi-user deployment requires SSO/RBAC over TLS, centralized state locking (PostgreSQL/Redis), and rate limits.
- **Differencing bounds:** Exact pairwise and 3-query full-history bitmask checks prevent direct differencing, cross-endpoint subtraction, and 3-query triangulation, but cannot defeat arbitrary k-way linear reconstruction or cross-host collusion without DP noise.
- **Offline mappings & HIPAA scope:** Drug and UCUM rules run offline without external APIs (unseen brand-only strings fall back to lowercase), only exact duplicates are dropped, and this local prototype is not a certified HIPAA compliance assessment (production exports require legal review and age `> 89` top-coding).
