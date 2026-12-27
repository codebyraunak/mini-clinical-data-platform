# Mini Clinical Data Platform

Clinical ETL pipeline, de-identification layer, and aggregate-only query API built for Dumroo Hackathon 2026 (Problem 3: Healthcare).

Point it at any folder containing `patients.csv`, `conditions.csv`, `medications.csv`, and `observations.csv`. It builds a cleaned, de-identified DuckDB database that can only be queried in aggregate by diagnosis, medication, or lab value, with no hardcoded patient IDs, answers, or keys.

Raw CSV files and generated `.duckdb` files are ignored by git. Download the MITRE Coherent CSV dataset separately and pass its folder path to `--data-dir`.

## Quick start

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

Run the pipeline, headline research question, and synthetic bad-input tests in one command:

```bash
python -m clinical_platform run \
  --data-dir /path/to/coherent-clinical-data-csv \
  --out-db clinical.duckdb \
  --with-break-tests
```

What this command does:
1. Validates the four CSVs and loads them into `clinical.duckdb`. Rejected rows and exact duplicates go into `quarantine_log` (`REJECTED`) with a hashed non-PII fingerprint and rule code. Rows where `STOP < START` but `START` is valid are kept with `stop_date = NULL` and logged as `FLAGGED_KEPT`.
2. Normalizes dates to `YYYY-MM-DD`, prescriptions to lowercase generic active ingredients, and labs to one unit per LOINC code, writing per-rule counts to `normalization_audit`.
3. Drops 19 direct and quasi-identifying columns (names, addresses, SSN/Drivers/Passport, race, ethnicity, state, marital status, coordinates), replaces linkage IDs (`Id`/`PATIENT`, `ENCOUNTER`, `PAYER`) with salted HMAC-SHA256 pseudonyms (salt is never saved to disk), shifts dates consistently per patient within ±180 days, and scans every table for leaked PII.
4. Answers the primary research question (**66 patients** on the MITRE Coherent dataset, unchanged with or without date shifting). Query history is persisted beside DuckDB across restarts and CLI runs, with the headline cohort pre-registered so earlier queries cannot block it.
5. Runs 7 bad-input and privacy tests against isolated synthetic fixtures.

To start the local query API and web UI on `127.0.0.1:8000`:

```bash
python -m clinical_platform serve --db clinical.duckdb --host 127.0.0.1 --port 8000
# UI: http://127.0.0.1:8000   OpenAPI docs: http://127.0.0.1:8000/docs
```

## CLI commands

| Command | What it does |
|---|---|
| `python -m clinical_platform run --data-dir <dir>` | Run ETL, de-identification, date-shift check, and headline query (`--no-date-shift`, `--with-break-tests`, `--serve`, `--json`) |
| `python -m clinical_platform query --db clinical.duckdb --research-question` | Print the headline cohort answer and funnel as JSON |
| `python -m clinical_platform query --db clinical.duckdb --snomed 44054006 --drug metformin --min-age 18 --loinc 4548-4 --lab-op ">" --lab-value 5.7 --lab-timing after` | Run an aggregate count with diagnosis, drug, or lab filters |
| `python -m clinical_platform bonuses --db clinical.duckdb` | Show date-shift invariance proof and privacy guard status |
| `python -m clinical_platform break-tests` | Run all 7 synthetic bad-input and privacy tests |
| `python -m clinical_platform serve --db clinical.duckdb --host 127.0.0.1 --port 8000` | Start the local FastAPI server on `127.0.0.1` |

## API examples

```bash
# Primary research question + funnel
curl -s http://127.0.0.1:8000/api/v1/research-question | jq

# Aggregate cohort query (HTTP 200 when k >= 10)
curl -s -X POST http://127.0.0.1:8000/api/v1/query/cohort \
  -H "Content-Type: application/json" \
  -d '{
    "diagnosis": {"snomed_code": "44054006"},
    "medication": {"generic_name": "metformin", "min_age_at_first_start": 18},
    "lab": {"loinc_code": "4548-4", "operator": ">", "value": 5.7, "relative_to_first_medication": "after"}
  }' | jq

# Unmatched code (< 10) returns HTTP 403 SUPPRESSED_SMALL_CELL
curl -i -X POST http://127.0.0.1:8000/api/v1/query/cohort \
  -H "Content-Type: application/json" \
  -d '{"diagnosis": {"snomed_code": "000000000"}}'

# Ingestion, normalization, quarantine, and PII audit summary
curl -s http://127.0.0.1:8000/api/v1/audit/summary | jq

# Synthetic bad-input and privacy test suite
curl -s -X POST http://127.0.0.1:8000/api/v1/break-tests/run | jq
```

## Tests

```bash
pytest -v
```

The test suite covers calendar date and leap-year age edge cases, generic drug parsing, lab unit conversion, HMAC pseudonymization, date-shift invariance, `STOP_BEFORE_START` repair, small-cell/complement/differencing blocks on synthetic fixtures, persistence across restarts and separate CLI processes, and integration checks against the real dataset when present locally.

## Repo layout

```text
clinical_platform/
├── config.py              # Schemas, stripped PII columns, k=10 threshold, reference codes
├── ingest.py              # CSV validation, deduplicated reader, non-PII quarantine/flag log
├── normalize.py           # Table validation, date/drug/unit normalization, CSV staging
├── privacy.py             # HMAC-SHA256 pseudonymizer, per-patient date shift, PII scan
├── report.py              # DuckDB loader, quality checks, date-shift proof, report dataclass
├── pipeline.py            # Runs ingest -> normalize -> privacy -> report
├── normalizers/
│   ├── dates.py           # Calendar date parser and exact age calculation
│   ├── drugs.py           # RxNorm and brand-pack to generic drug name mapping
│   └── units.py           # LOINC canonical units, UCUM aliases, and unit conversions
├── query_engine.py        # Parameterized aggregate SQL + persisted global privacy guard
├── break_tests.py         # 7 synthetic bad-input and privacy attack tests
├── api.py                 # FastAPI endpoints and static UI
├── cli.py                 # CLI entrypoints (`run`, `query`, `bonuses`, `break-tests`, `serve`)
└── static/                # Local web console (index.html, styles.css, app.js)
tests/                     # Unit, API, privacy, persistence, and real-dataset tests
docs/Mini_Clinical_Data_Platform.pptx  # 8-slide project presentation deck
DESIGN_AND_AI_LOG.md       # One-page design notes, multi-query defense, limits, and AI log
```
