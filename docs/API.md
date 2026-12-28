# API Documentation — Mini Clinical Data Platform

All endpoints are served locally over HTTP on `127.0.0.1` (default port `8000`) by FastAPI (`clinical_platform/api.py`). The CLI enforces loopback-only binding (`127.0.0.1`, `localhost`, `::1`) unless `--allow-non-local` is explicitly passed. Interactive OpenAPI documentation is available at `/docs`.

## Design, Security & Privacy Guarantees

- **Aggregate-only:** No endpoint returns individual patient rows, encounter rows, raw identifiers, or pseudonyms (`PAT_*`, `ENC_*`, `PAY_*`).
- **HTTP security headers:** Every response sets `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, and `Referrer-Policy: no-referrer`; all `/api/*` and `/health` responses additionally set `Cache-Control: no-store`.
- **Clinical filters only:** Request schemas use Pydantic `ConfigDict(extra="forbid")`. Passing disallowed demographic or PII fields (such as `race`, `ethnicity`, `state`, `zip`, `ssn`, or `patient_id`) or non-finite numeric values (`NaN`, `Infinity`) immediately fails with HTTP `422 Unprocessable Entity`.
- **Unified global firewall (`k = 10`):** Every patient-count disclosing endpoint (`/query/cohort`, `/query/compare`, `/catalog`, `/insights`, and `/quality/center` lab units) shares one global hex-bitmask history persisted beside DuckDB (`<db>.query_history.json`) with cross-platform file locking (`fcntl` on Linux/macOS, `msvcrt` on Windows). It ignores client-supplied session headers, survives restarts and separate CLI invocations, and enforces `k >= 10` (including `0`), complement blocking (`N - count in 1..9`), and exact full-history pairwise + 3-query triangulation differencing.
- **Oracle-free fail-closed ordering:** Corrupted state, database `build_id` mismatches, and history capacity (`2048` entries) fail closed *before* small-cell or complement checks so error responses never leak whether a cohort is `< 10` vs `>= 10`.
- **Audit small-cell suppression:** Researcher-facing ETL audit rule counts (`quarantine_summary`, `normalization_rules`, `tables.*_by_rule`, `missing_by_column`) apply primary (`< k`) and complementary sibling suppression, and `quarantine_samples_non_pii` excludes rules with `< k` total rows.
- **Sanitized errors & bounded audit log:** Unhandled server errors return a generic HTTP `500` JSON payload (`{"status": "INTERNAL_ERROR", "message": "..."}`) without leaking stack traces, file paths, or SQL. Allowed and blocked queries are recorded in a rolling, atomic non-PII `QueryAuditLog` capped at 500 entries.

---

## Decision Status Codes

| Status | HTTP Code | Meaning |
|---|---|---|
| `OK` | `200` | Aggregate count satisfies `k >= 10`, complement safety, and full-history differencing checks |
| `SUPPRESSED_SMALL_CELL` | `403` | Cohort count is below `k = 10` (including `0`); `patient_count` is `null` |
| `BLOCKED_COMPLEMENT_DISCLOSURE` | `403` | Query excludes `1..(k-1)` patients from total universe `N` |
| `BLOCKED_DIFFERENCING_RISK` | `403` | Set difference against one or two prior queries isolates `1..(k-1)` patients |
| `BLOCKED_HISTORY_CAPACITY` | `403` | Global history reached capacity (`2048` entries); checked before size checks |
| `BLOCKED_STATE_ERROR` | `403` | Persisted firewall history file is corrupted or belongs to a different DB `build_id`; checked before size checks |

---

## Endpoints

### `GET /health`
Returns server liveness, active database filename, date-shift flag, `k` threshold, and global firewall history count.

```bash
curl -i http://127.0.0.1:8000/health
```

### `GET /api/v1/overview`
Returns Overview dashboard metrics directly from DuckDB:
- `kpis`: `patients_processed`, `conditions_recorded`, `medication_records`, `laboratory_observations`, `total_rows_read`, `total_rows_admitted`, `total_rows_quarantined`, `total_rows_flagged`.
- `data_quality_score`: weighted `0–100` score, letter grade (`A`–`D`), documented formula, and 5 measured components (`Admission Integrity`, `Duplicate-Free Rate`, `Temporal & Schema Validity`, `Canonical Unit Consistency`, `Privacy & De-Identification Audit`).
- `privacy_summary`: `pii_audit_passed`, `pii_probes_checked`, `pii_leaks_found`, `date_shift_enabled`, `small_cell_threshold`, `invariance_verified`.
- `research_question`: headline cohort count and 5-stage funnel.
- `example_questions`: safe pre-configured clinical queries for interactive exploration.

### `GET /api/v1/research-question`
Returns the primary hackathon research question answer and 5-stage attrition funnel (`3,539 -> 382 -> 215 -> 215 -> 66` on MITRE Coherent). The Overview funnel stages and headline cohort are pre-registered in the global firewall at initialization so earlier ad-hoc queries cannot block them.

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
- `medication` requires at least one of `generic_name` or `rxnorm_code`. `generic_name` also matches through offline drug normalization (e.g., `"Metformin hydrochloride"` resolves to `"metformin"`). `min_age_at_first_start` and `max_age_at_first_start` are integers in `[0, 130]`.
- `lab.operator` accepts `>`, `>=`, `<`, `<=`, `=`. `lab.value` must be a finite float (`NaN` and `Infinity` return HTTP `422`).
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

#### Example: Disallowed Demographic Field or Non-Finite Lab (`HTTP 422`)
```bash
curl -i -X POST http://127.0.0.1:8000/api/v1/query/cohort \
  -H "Content-Type: application/json" \
  -d '{"diagnosis": {"snomed_code": "44054006"}, "race": "white"}'
```

### `POST /api/v1/query/compare`
Evaluates two cohorts (`cohort_a` and `cohort_b`, with human labels `label_a` and `label_b`) sequentially through the same persisted global privacy firewall.

- Returns both firewall decisions (`cohort_a`, `cohort_b`) and `ratio_b_to_a` when both cohorts are allowed.
- Deliberately omits unguarded overlap or difference counts (`A \ B`, `A ∩ B`) to prevent differencing disclosure.

### `GET /api/v1/privacy/center?limit=40`
Returns full privacy verification telemetry:
- `deidentification`: stripped columns list, pseudonym prefixes, 96-bit HMAC status, case-insensitive probe leak count (`5,073` probes on MITRE Coherent), schema check (`prohibited_columns_found`), and DuckDB regex check (`regex_matches_found` for raw SSNs, UUIDs, and emails across all 7 tables + `pipeline_metadata`).
- `date_shift_proof`: MD5 SQL-verified `birth_date_shift_verified`, `death_and_stop_dates_verified`, `intra_patient_intervals_preserved`, `leap_year_age_preserved`, `invariance_verified`, and `shifted_patients_count`.
- `firewall`: `small_cell_threshold`, history persistence/capacity, oracle-free fail-closed policy, unified cross-endpoint active guardrails, and honest limitations.
- `query_audit`: bounded rolling non-PII summary (`total_queries`, `allowed_count`, `blocked_count`, `blocked_by_status`, and `recent` audit entries).

### `GET /api/v1/quality/center`
Returns Data Quality Center metrics:
- `data_quality_score` (score, grade, formula, components)
- `tables` (per-table read, admitted, quarantined, flagged, duplicates, `missing_by_column`, and primary + complementarily suppressed `quarantine_by_rule`/`flagged_by_rule`)
- `missing_values` (flattened non-zero missing column counts with `< k` suppression)
- `quarantine_summary` & `quarantine_samples_non_pii` (primary + complementarily suppressed counts; samples restricted to rules with `>= k` rows)
- `normalization_rules` (counts per normalization rule with primary + complementary `< k` suppression)
- `data_quality_warnings` (e.g., bimodal Synthea Globulin `10834-0` scale alert)
- `canonical_lab_units` (one canonical unit per LOINC across qualifying numeric labs checked through the unified global firewall; blocked patient counts render as `patient_count: null`, `patient_count_suppressed: true`)

### `GET /api/v1/insights?lab_loinc=4548-4&top_n=12`
Returns unified firewall-guarded aggregate distributions (`k >= 10` and complement-safe):
- `condition_distribution`: top SNOMED diagnoses by distinct patients and prevalence %.
- `medication_distribution`: top normalized generic medications by distinct patients and prescription rows.
- `available_labs`: numeric LOINC dropdown metadata (omits unselected exact patient counts to avoid unguarded disclosure).
- `lab_distribution`: DuckDB SQL-binned patient-level histogram (latest reading per patient) with firewall-guarded total and visible bins, complementary bin suppression, and `P10 / P25 / P50 / P75 / P90` quantiles (never raw single-patient `MIN`/`MAX`).
- `yearly_trends`: firewall-checked annual distinct-patient activity (`observation_patients`, `medication_patients`, `condition_patients` suppressed to `null` if blocked or `< 10`), accompanied by a `date_shift_disclaimer` noting ±180-day shifting.

### `GET /api/v1/export/aggregate?format=json|csv`
Generates a downloadable aggregate-only summary file (`clinical_aggregate_report.json` or `clinical_aggregate_report.csv`). Only firewall-approved `k >= 10` aggregate metrics, quality scores, privacy audit status, and headline results are included—never row-level records or suppressed counts.

### `GET /api/v1/audit/summary`
Returns the cached, `< k`-suppressed ETL pipeline audit payload (table summaries, Data Quality Score, quarantine summary, safe non-PII samples, normalization rules, quality warnings, privacy audit, and MD5 date-shift proof).

### `GET /api/v1/bonuses/summary`
Returns verified Bonus 1 (consistent date-shift proof) and Bonus 2 (persisted global query privacy firewall) status.

### `GET /api/v1/catalog?limit=25`
Returns top conditions, generic medications, and canonical numeric labs approved and registered by the unified global firewall (`count >= k`, complement-safe, differencing-safe).

### `POST /api/v1/break-tests/run`
Serialized behind an in-process lock, executes all 7 adversarial bad-input and privacy attack checks against isolated temporary synthetic fixtures (zero real small-group data exposed) and returns per-test PASS/FAIL diagnostics.
