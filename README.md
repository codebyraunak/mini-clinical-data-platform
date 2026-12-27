# Mini Clinical Data Platform

A quarantine-first clinical ETL pipeline, de-identification engine, and aggregate-only Query API built for **Dumroo Hackathon 2026 — Problem 3 (Healthcare)**.

Processes any folder matching the four-CSV layout (`patients.csv`, `conditions.csv`, `medications.csv`, `observations.csv`) into a clean, de-identified DuckDB store that researchers can query only in aggregate by **diagnosis, medication, or lab value**—with zero hardcoded patient IDs, answers, or secrets.

> **Note:** Raw clinical CSV data and generated `.duckdb` files are excluded from this repository via `.gitignore`. Download the MITRE Coherent CSV dataset separately and pass its folder path to `--data-dir`.

---

## Quick Start (One Command)

### 1. Setup

```bash
python3 -m venv .venv
source .venv/bin/activate        # On Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

### 2. Run Pipeline, Research Question & Synthetic Break-Tests

```bash
python -m clinical_platform run \
  --data-dir /path/to/coherent-clinical-data-csv \
  --out-db clinical.duckdb \
  --with-break-tests
```

This single command:
1. Validates all four CSVs and ingests every row into DuckDB (`clinical.duckdb`), logging every rejected/duplicate row (`REJECTED`) and every repaired `STOP < START` row (`FLAGGED_KEPT`, preserving valid `START` with nulled `STOP`) into `quarantine_log` with a non-PII HMAC fingerprint and rule code (zero silent drops).
2. Normalizes all dates to `YYYY-MM-DD`, prescriptions to generic active ingredients, and lab tests to one canonical unit per LOINC code, recording per-rule row counts in `normalization_audit`.
3. Strips 19 direct/quasi-identifying columns (names, addresses, SSN/Drivers/Passport, race, ethnicity, state, marital status, geo coordinates), replaces linkage IDs (`Id`/`PATIENT`, `ENCOUNTER`, `PAYER`) with salted HMAC-SHA256 pseudonyms (salt never persisted on disk), applies consistent per-patient ±180-day date shifting with an invariance proof, and runs an automated PII leak scan across all tables.
4. Answers the primary clinical research question (**66 patients** on the MITRE Coherent dataset, independently verified and invariant with or without date shifting), while persisting global query history beside DuckDB across server restarts and CLI calls (with the headline cohort pre-registered so earlier queries cannot block it).
5. Runs all **7 adversarial bad-input & privacy self-tests** on isolated synthetic fixtures.

Start the local Query API & lightweight Console on `127.0.0.1:8000`:

```bash
python -m clinical_platform serve --db clinical.duckdb --host 127.0.0.1 --port 8000
# Open http://127.0.0.1:8000  (OpenAPI docs at http://127.0.0.1:8000/docs)
```

---

## CLI Commands

| Command | Purpose |
|---|---|
| `python -m clinical_platform run --data-dir <dir>` | Run full ETL, de-identification, date-shift invariance proof, and headline query (`--no-date-shift`, `--with-break-tests`, `--serve`, `--json`) |
| `python -m clinical_platform query --db clinical.duckdb --research-question` | Run the headline cohort question + funnel as JSON |
| `python -m clinical_platform query --db clinical.duckdb --snomed 44054006 --drug metformin --min-age 18 --loinc 4548-4 --lab-op ">" --lab-value 5.7 --lab-timing after` | Run a custom aggregate count (diagnosis, drug, or lab filters only) |
| `python -m clinical_platform bonuses --db clinical.duckdb` | Inspect Date-Shift Invariance Proof and Global Privacy Firewall summary |
| `python -m clinical_platform break-tests` | Run all 7 synthetic adversarial / bad-input scenarios |
| `python -m clinical_platform serve --db clinical.duckdb --host 127.0.0.1 --port 8000` | Start the local FastAPI Query API & Console on `127.0.0.1` |

---

## Query API Examples

```bash
# Headline research question + cohort funnel
curl -s http://127.0.0.1:8000/api/v1/research-question | jq

# Clinical cohort query (diagnosis, medication, and lab filters only; HTTP 200 if k >= 10)
curl -s -X POST http://127.0.0.1:8000/api/v1/query/cohort \
  -H "Content-Type: application/json" \
  -d '{
    "diagnosis": {"snomed_code": "44054006"},
    "medication": {"generic_name": "metformin", "min_age_at_first_start": 18},
    "lab": {"loinc_code": "4548-4", "operator": ">", "value": 5.7, "relative_to_first_medication": "after"}
  }' | jq

# Small-cell refusal example using an unmatched synthetic code (HTTP 403 SUPPRESSED_SMALL_CELL)
curl -i -X POST http://127.0.0.1:8000/api/v1/query/cohort \
  -H "Content-Type: application/json" \
  -d '{"diagnosis": {"snomed_code": "000000000"}}'

# ETL normalization, quarantine, and PII-audit report
curl -s http://127.0.0.1:8000/api/v1/audit/summary | jq

# Run all 7 synthetic bad-input & privacy firewall tests
curl -s -X POST http://127.0.0.1:8000/api/v1/break-tests/run | jq
```

---

## Running Automated Tests

```bash
pytest -v
```

Tests cover date/age edge cases (including leap-year birthdays), RxNorm/brand generic drug normalization, LOINC unit conversion & validation, salted HMAC pseudonymization, per-patient date-shift invariance, small-cell suppression (`k < 10`), global differencing & complement blocking on synthetic fixtures (immune to spoofed headers), and real-dataset integration verification.

---

## Project Layout

```text
clinical_platform/
├── config.py              # Schemas, PII column policy, privacy threshold (k=10), reference codes
├── ingest.py              # CSV validation, deduplicated streaming, zero-PII QuarantineSink
├── normalize.py           # Per-table clinical validation, date/drug/unit normalization, staging
├── privacy.py             # Salted HMAC-SHA256 pseudonymizer, per-patient date shift, PII scanner
├── report.py              # DuckDB loader, quality checks, date-shift invariance proof, PipelineReport
├── pipeline.py            # Lean orchestrator wiring ingest -> normalize -> privacy -> report
├── normalizers/
│   ├── dates.py           # Calendar date parsing, validation, exact calendar age
│   ├── drugs.py           # RxNorm / brand-pack -> canonical generic active ingredient normalizer
│   └── units.py           # Canonical LOINC units, UCUM aliases, dimensional & IFCC converters
├── query_engine.py        # Clinical-only aggregate SQL engine + global QueryPrivacyFirewall
├── break_tests.py         # 7 isolated synthetic adversarial & privacy-attack scenarios
├── api.py                 # Local FastAPI REST endpoints & minimal static console
├── cli.py                 # One-command CLI (`run`, `query`, `bonuses`, `break-tests`, `serve`)
└── static/                # Lean HTML/CSS/JS console (index.html, styles.css, app.js)
tests/                     # Unit, privacy, API, and real-dataset integration tests
DESIGN_AND_AI_LOG.md       # One-page design rationale, multi-query defense, limits, and AI log
```
