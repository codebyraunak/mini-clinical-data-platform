# API Documentation — Mini Clinical Data Platform

All endpoints are served locally over HTTP on `127.0.0.1` (default port `8000`) by FastAPI (`clinical_platform/api.py`). Interactive OpenAPI documentation is available at `/docs`.

## Design & Privacy Guarantees

- **Aggregate-only:** No endpoint returns individual patient rows, encounter rows, raw identifiers, or pseudonyms (`PAT_*`, `ENC_*`, `PAY_*`).
- **Clinical filters only:** Request schemas use Pydantic `ConfigDict(extra="forbid")`. Passing disallowed demographic or PII fields (such as `race`, `ethnicity`, `state`, `zip`, `ssn`, or `patient_id`) immediately fails with HTTP `422 Unprocessable Entity`.
- **Small-cell floor (`k = 10`):** Any cohort count `< 10` (including `0`) returns HTTP `403 Forbidden` with `patient_count: null`.
- **Complement & differencing protection:** Queries leaving `1..9` patients out of the universe `N`, or whose pairwise/3-query set difference against any previously answered query isolates `1..9` patients, return HTTP `403 Forbidden`.
- **Shared global history (fail-closed):** Query history is stored globally beside the DuckDB file (`<db>.query_history.json`) using cross-platform file locking (`fcntl` on Linux/macOS, `msvcrt` on Windows). It ignores client-supplied session headers, survives restarts and separate CLI invocations, and fails closed if history capacity (`2048` entries) is reached or state is corrupted.
- **Sanitized errors:** Unhandled server errors return a generic HTTP `500` JSON payload (`{"status": "INTERNAL_ERROR", "message": "..."}`) without leaking stack traces, file paths, or SQL.

---

## Decision Status Codes

| Status | HTTP Code | Meaning |
|---|---|---|
| `OK` | `200` | Aggregate count satisfies `k >= 10`, complement safety, and differencing checks |
| `SUPPRESSED_SMALL_CELL` | `403` | Cohort count is below `k = 10` (including `0`); `patient_count` is `null` |
| `BLOCKED_COMPLEMENT_DISCLOSURE` | `403` | Query excludes `1..(k-1)` patients from total universe `N` |
| `BLOCKED_DIFFERENCING_RISK` | `403` | Set difference against one or two prior queries isolates `1..(k-1)` patients |
| `BLOCKED_HISTORY_CAPACITY` | `403` | Global history reached capacity (`2048` entries); fails closed rather than evicting |
| `BLOCKED_STATE_ERROR` | `403` | Persisted firewall history file is unreadable or corrupted; fails closed |

---

## Endpoints

### `GET /health`
Returns server liveness, active database filename, date-shift flag, `k` threshold, and global firewall history count.

```bash
curl -s http://127.0.0.1:8000/health | jq
```

### `GET /api/v1/overview`
Returns Overview dashboard metrics directly from DuckDB:
- `kpis`: `patients_processed`, `conditions_recorded`, `medication_records`, `laboratory_observations`, `total_rows_read`, `total_rows_admitted`, `total_rows_quarantined`, `total_rows_flagged`.
- `data_quality_score`: weighted `0–100` score, letter grade (`A`–`D`), documented formula, and 5 measured components (`Admission Integrity`, `Duplicate-Free Rate`, `Temporal & Schema Validity`, `Canonical Unit Consistency`, `Privacy & De-Identification Audit`).
- `privacy_summary`: `pii_audit_passed`, `pii_probes_checked`, `pii_leaks_found`, `date_shift_enabled`, `small_cell_threshold`, `invariance_verified`.
- `research_question`: headline cohort count and 5-stage funnel.
- `example_questions`: safe pre-configured clinical queries for interactive exploration.

### `GET /api/v1/research-question`
Returns the primary hackathon research question answer and 5-stage attrition funnel (`3,539 -> 382 -> 215 -> 215 -> 66` on MITRE Coherent). The headline cohort is pre-registered in the global firewall at initialization so earlier ad-hoc queries cannot block it.

### `POST /api/v1/query/cohort`
Evaluates an aggregate clinical cohort query through parameterized DuckDB SQL and the persisted global privacy firewall.

#### Request Body (`CohortQuery`, `extra="forbid"`)
```json
{
  "diagnosis": {
    "snomed_code": "44054006",
    "description_contains": "diabetes"
  },
  "medication": {
    "generic_name": "metformin",
    "rxnorm_code": "860975",
    "min_age_at_first_start": 18,
    "max_age_at_first_start": 90
  },
  "lab": {
    "loinc_code": "4548-4",
    "operator": ">",
    "value": 5.7,
    "relative_to_first_medication": "after"
  }
}
```

- All three top-level blocks (`diagnosis`, `medication`, `lab`) are optional.
- `diagnosis` requires at least one of `snomed_code` or `description_contains` (SQL `LIKE` wildcards `%`, `_`, `\` are escaped literally).
- `medication` requires at least one of `generic_name` or `rxnorm_code`. `min_age_at_first_start` and `max_age_at_first_start` are integers in `[0, 130]`.
- `lab.operator` accepts `>`, `>=`, `<`, `<=`, `=`.
- `lab.relative_to_first_medication` accepts `"any"`, `"after"` (strictly later calendar day), `"on_or_after"`, or `"before"`. Any value other than `"any"` requires a `medication` filter.

#### Example: Allowed Query (`HTTP 200`)
```bash
curl -s -X POST http://127.0.0.1:8000/api/v1/query/cohort \
  -H "Content-Type: application/json" \
  -d '{
    "diagnosis": {"snomed_code": "44054006"},
    "medication": {"generic_name": "metformin", "min_age_at_first_start": 18},
    "lab": {"loinc_code": "4548-4", "operator": ">", "value": 5.7, "relative_to_first_medication": "after"}
  }' | jq
```

#### Example: Small-Cell Refusal (`HTTP 403`)
```bash
curl -i -X POST http://127.0.0.1:8000/api/v1/query/cohort \
  -H "Content-Type: application/json" \
  -d '{"diagnosis": {"snomed_code": "000000000"}}'
```

#### Example: Disallowed Demographic Field (`HTTP 422`)
```bash
curl -i -X POST http://127.0.0.1:8000/api/v1/query/cohort \
  -H "Content-Type: application/json" \
  -d '{"diagnosis": {"snomed_code": "44054006"}, "race": "white"}'
```

### `POST /api/v1/query/compare`
Evaluates two cohorts (`cohort_a` and `cohort_b`, with human labels `label_a` and `label_b`) sequentially through the same persisted global privacy firewall.

- Returns both firewall decisions (`cohort_a`, `cohort_b`) and `ratio_b_to_a` when both cohorts are allowed.
- Deliberately omits unguarded overlap or difference counts (`A \ B`, `A ∩ B`) to prevent differencing disclosure.

```bash
curl -s -X POST http://127.0.0.1:8000/api/v1/query/compare \
  -H "Content-Type: application/json" \
  -d '{
    "label_a": "Adult T2D on metformin (HbA1c > 5.7%)",
    "cohort_a": {
      "diagnosis": {"snomed_code": "44054006"},
      "medication": {"generic_name": "metformin", "min_age_at_first_start": 18},
      "lab": {"loinc_code": "4548-4", "operator": ">", "value": 5.7, "relative_to_first_medication": "after"}
    },
    "label_b": "Adult T2D on metformin (HbA1c >= 6.5%)",
    "cohort_b": {
      "diagnosis": {"snomed_code": "44054006"},
      "medication": {"generic_name": "metformin", "min_age_at_first_start": 18},
      "lab": {"loinc_code": "4548-4", "operator": ">=", "value": 6.5, "relative_to_first_medication": "after"}
    }
  }' | jq
```

### `GET /api/v1/privacy/center?limit=40`
Returns full privacy verification telemetry:
- `deidentification`: stripped columns list, pseudonym prefixes, 96-bit HMAC status, probe leak count, schema check (`prohibited_columns_found`), and DuckDB regex check (`regex_matches_found` for raw SSNs/UUIDs across all 7 tables).
- `date_shift_proof`: SQL-verified `birth_date_shift_verified`, `intra_patient_intervals_preserved`, `leap_year_age_preserved`, `invariance_verified`, and `shifted_patients_count`.
- `firewall`: `small_cell_threshold`, history persistence/capacity, fail-closed policy, active guardrails, and honest limitations.
- `query_audit`: non-PII summary (`total_queries`, `allowed_count`, `blocked_count`, `blocked_by_status`, and `recent` audit entries with timestamps, sources, clinical filter summaries, and decisions).

### `GET /api/v1/quality/center`
Returns Data Quality Center metrics:
- `data_quality_score` (score, grade, formula, components)
- `tables` (per-table read, admitted, quarantined, flagged, duplicates, and `missing_by_column`)
- `missing_values` (flattened non-zero missing column counts and percentages)
- `quarantine_summary` & `quarantine_samples_non_pii` (strictly non-PII rule/action counts and salted row fingerprints)
- `normalization_rules` (counts per normalization rule)
- `data_quality_warnings` (e.g., bimodal Synthea Globulin `10834-0` scale alert)
- `canonical_lab_units` (one canonical unit per LOINC across qualifying numeric labs with `k >= 10` patients)

### `GET /api/v1/insights?lab_loinc=4548-4&top_n=12`
Returns privacy-safe aggregate distributions (`k >= 10` and complement-safe):
- `condition_distribution`: top SNOMED diagnoses by distinct patients and prevalence %.
- `medication_distribution`: top normalized generic medications by distinct patients and prescription rows.
- `available_labs`: numeric LOINC codes with `>= 10` patients.
- `lab_distribution`: patient-level histogram (latest reading per patient) with small-cell and complementary bin suppression, plus `P10 / P25 / P50 / P75 / P90` quantiles (never raw single-patient `MIN`/`MAX`).
- `yearly_trends`: annual distinct-patient activity (`observation_patients`, `medication_patients`, `condition_patients` suppressed to `null` if `< 10`), accompanied by a `date_shift_disclaimer` noting ±180-day shifting.

### `GET /api/v1/export/aggregate?format=json|csv`
Generates a downloadable aggregate-only summary file (`clinical_aggregate_report.json` or `clinical_aggregate_report.csv`). Only `k >= 10` aggregate metrics, quality scores, privacy audit status, and headline results are included—never row-level records or suppressed counts.

### `GET /api/v1/audit/summary`
Returns the core ETL pipeline audit payload (table summaries, Data Quality Score, quarantine summary, non-PII samples, normalization rules, quality warnings, privacy audit, and date-shift proof).

### `GET /api/v1/bonuses/summary`
Returns verified Bonus 1 (consistent date-shift proof) and Bonus 2 (persisted global query privacy firewall) status.

### `GET /api/v1/catalog?limit=25`
Returns top conditions, generic medications, and canonical numeric labs that satisfy both `count >= k` and complement safety (`N - count == 0` or `N - count >= k`).

### `POST /api/v1/break-tests/run`
Executes all 7 adversarial bad-input and privacy attack checks against isolated in-memory/temporary synthetic fixtures (zero real small-group data exposed) and returns per-test PASS/FAIL diagnostics.
