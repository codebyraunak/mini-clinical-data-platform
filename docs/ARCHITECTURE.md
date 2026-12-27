# System Architecture — Mini Clinical Data Platform

## 1. High-Level Overview

The Mini Clinical Data Platform transforms raw, messy EHR CSV exports (`patients.csv`, `conditions.csv`, `medications.csv`, `observations.csv`) into a cleaned, de-identified analytical DuckDB database exposed strictly through an aggregate-only FastAPI research API and a 5-view local Clinical Research Console.

```mermaid
flowchart LR
    CSV["Raw Clinical CSVs<br/>(patients, conditions,<br/>medications, observations)"]
    ING["ingest.py<br/>UTF-8 BOM, headers,<br/>exact col count,<br/>128-bit dedupe"]
    NORM["normalize.py<br/>dates, RxNorm generics,<br/>canonical LOINC units,<br/>STOP < START repair"]
    PRIV["privacy.py<br/>drop 19 PII cols,<br/>96-bit HMAC pseudonyms,<br/>±180d date shift"]
    REP["report.py<br/>sorted DuckDB bulk load,<br/>PII + SQL shift proof,<br/>Data Quality Score"]
    DB[("clinical.duckdb<br/>(de-identified,<br/>zone-map sorted)")]
    FW["query_engine.py<br/>extra=forbid, k>=10,<br/>persisted global firewall<br/>+ audit JSONL"]
    AN["analytics.py + api.py<br/>Overview, Privacy, Quality,<br/>Insights, Compare, Export<br/>(127.0.0.1 only)"]
    UI["Clinical Research Console<br/>(5-view HTML/CSS/JS +<br/>inline SVG charts)"]

    CSV --> ING --> NORM --> PRIV --> REP --> DB
    DB --> FW --> AN --> UI
```

## 2. Module Responsibilities

| Module | Purpose |
|---|---|
| `clinical_platform/config.py` | Required CSV headers, 19 stripped PII/quasi-ID columns, `k = 10` threshold, `±180`-day shift bounds, reference clinical codes |
| `clinical_platform/ingest.py` | Directory/header validation (`utf-8-sig` BOM handling, duplicate header rejection), exact column-length validation (`len(row) != expected_len` rejects both short and extra-column rows), streaming 128-bit exact deduplication, salted non-PII quarantine/flag logger |
| `clinical_platform/normalizers/dates.py` | Literal `YYYY-MM-DD` calendar parser with strict UTC offset bounds (`-14:00` to `+14:00`) and exact leap-year calendar age computation |
| `clinical_platform/normalizers/drugs.py` | Offline RxNorm & brand-pack normalization to lowercase generic active ingredients and canonical ingredient tokens |
| `clinical_platform/normalizers/units.py` | Per-LOINC canonical UCUM unit resolution, `g/dL -> g/L` and IFCC HbA1c `mmol/mol -> %` conversion, `obs_type` validation, sanitized error labels |
| `clinical_platform/normalize.py` | Row-level clinical validation, `STOP < START` non-destructive repair (`stop_date = NULL`, `FLAGGED_KEPT`), UTC+1 / post-mortem rules, missing-value telemetry, raw pre-shift cohort & checksum trackers |
| `clinical_platform/privacy.py` | Ephemeral/env 96-bit HMAC-SHA256 pseudonymizer (enforcing `>= 16`-byte salt strength), deterministic per-patient date shift, 3-layer post-load PII leak scanner across all 7 DuckDB tables |
| `clinical_platform/report.py` | Atomic `.tmp -> replace` DuckDB load with zone-map `ORDER BY`, deterministic Data Quality Score (`0–100`), non-hardcoded DuckDB SQL verification of birth-date shifts, cross-table intervals, and pre-shift ages |
| `clinical_platform/pipeline.py` | Orchestrates `ingest -> normalize -> privacy -> report`, cleans temporary staged CSVs in `finally`, and resets sidecar query history/audit files on DB rebuild |
| `clinical_platform/query_engine.py` | Parameterized aggregate SQL builder (`LIKE` wildcard escaping, `ConfigDict(extra="forbid")`), cross-platform file-locked (`fcntl` + `msvcrt`) fail-closed `QueryPrivacyFirewall`, non-PII `QueryAuditLog` |
| `clinical_platform/analytics.py` | Privacy-safe (`k >= 10`) endpoints for Overview, Privacy Center, Data Quality Center, Research Insights (`P10–P90` quantiles + complementary-suppressed histograms), Cohort Comparison, and JSON/CSV aggregate exports |
| `clinical_platform/api.py` | FastAPI application exposing REST endpoints, static console assets, and sanitized HTTP 500 error handling |
| `clinical_platform/break_tests.py` | 7 adversarial bad-input and privacy attack tests executed strictly on isolated synthetic fixtures |
| `clinical_platform/cli.py` | CLI commands: `run`, `query`, `bonuses`, `break-tests`, `serve` (bound strictly to `127.0.0.1`) |

## 3. DuckDB Schema & Zone-Map Optimization

All tables are staged to temporary CSVs inside a `tempfile.TemporaryDirectory()` and bulk-loaded via DuckDB `read_csv(...)` with explicit `ORDER BY` sorting to maximize DuckDB min/max row-group zone-map pruning on common research predicates:

| Table | Sort Order | Contents |
|---|---|---|
| `patients` | `ORDER BY patient_id` | `patient_id` (`PAT_*`), shifted `birth_date`, shifted `death_date`, `gender`, `healthcare_expenses`, `healthcare_coverage` |
| `conditions` | `ORDER BY snomed_code, patient_id, start_date` | Pseudonymized patient/encounter IDs, shifted dates, pre-shift `age_at_start_years`, `snomed_code`, `description`, `quality_flag` |
| `medications` | `ORDER BY generic_name, patient_id, start_date` | Pseudonymized patient/encounter/payer IDs, shifted dates, pre-shift `age_at_start_years`, `rxnorm_code`, `generic_name`, `ingredient_tokens`, `dispenses`, `total_cost`, `reason_code`, `reason_description`, `quality_flag` |
| `observations` | `ORDER BY loinc_code, obs_date, patient_id` | Pseudonymized patient/encounter IDs, shifted `obs_date`, pre-shift `age_at_obs_years`, `loinc_code`, `description`, `numeric_value`, `text_value`, `canonical_unit`, `value_type` |
| `quarantine_log` | Insertion order | `source_table`, `source_row_num`, `row_fingerprint` (salted hash), `disposition` (`REJECTED` / `FLAGGED_KEPT`), `rule_code`, `reason`, `non_pii_context` (sanitized) |
| `normalization_audit` | Table / frequency order | `table_name`, `rule_name`, `action`, `rows_affected`, `description` |
| `data_quality_warnings` | Insertion order | Non-destructive statistical alerts (e.g., bimodal Globulin `10834-0` scale) |
| `pipeline_metadata` | Key/value | Schema version, elapsed time, table summaries, Data Quality Score JSON, PII audit JSON, verified date-shift proof JSON |

## 4. Clinical Data Processing Rules

- **Strict CSV framing:** UTF-8 BOM stripped (`utf-8-sig`), duplicate headers rejected, rows with fewer or more columns than the header quarantined as `MALFORMED_ROW_LENGTH`.
- **Non-destructive `STOP < START` repair:** Rows with a valid `START` date and inverted `STOP` date are preserved with `stop_date = NULL`, tagged `STOP_BEFORE_START_NULLED`, and logged in `quarantine_log` as `FLAGGED_KEPT`. This avoids dropping valid prescription start dates that determine first-exposure eligibility.
- **Temporal edge cases:** ISO timestamps and bare dates normalize to literal `YYYY-MM-DD` (avoiding timezone rollover bugs). Prescriptions up to `DEATHDATE + 1 day` and post-mortem codes (`69453-9`, `QALY`, `DALY`, `QOLS`) are permitted. Exact integer ages are calculated from raw unshifted dates before date shifting so leap-year (`Feb 29`) birthdays never drift.
- **Standardization:** Prescriptions map offline to lowercase generic active ingredients; labs normalize to one canonical UCUM unit per LOINC code (e.g., `g/dL -> g/L`, IFCC HbA1c `mmol/mol -> %`) with incompatible units quarantined.

## 5. Data Quality Score Formula

The Overview and Data Quality Center display a deterministic `0–100` score computed directly from actual pipeline telemetry in `report.py`:

$$\text{Score} = 0.30\,\text{Admission} + 0.20\,\text{DuplicateFree} + 0.20\,\text{Validity} + 0.15\,\text{UnitConsistency} + 0.15\,\text{PrivacyAudit}$$

- If the post-load PII leak scan fails (`leaks_found > 0` or prohibited schema columns or raw SSN/UUID regex matches), the overall score is forced to `0.0` (Grade `D`).
- Grade bands: `A` (`>= 95`), `B` (`>= 85`), `C` (`>= 70`), `D` (`< 70`).

## 6. Privacy & Security Model

### Layer 1: De-Identification & Verified Zero-PII Audit
- 19 direct and quasi-identifying columns are dropped before staging (`SSN`, `DRIVERS`, `PASSPORT`, `PREFIX`, `FIRST`, `LAST`, `SUFFIX`, `MAIDEN`, `BIRTHPLACE`, `ADDRESS`, `CITY`, `COUNTY`, `ZIP`, `LAT`, `LON`, `RACE`, `ETHNICITY`, `STATE`, `MARITAL`).
- Linkage keys (`Id`/`PATIENT`, `ENCOUNTER`, `PAYER`) are replaced with deterministic 96-bit HMAC-SHA256 pseudonyms (`PAT_*`, `ENC_*`, `PAY_*`) keyed by an ephemeral 256-bit secret (or validated `>= 16`-byte `CLINICAL_PSEUDO_SALT`) that is never written to DuckDB.
- `scan_database_for_pii()` verifies all 7 clinical/audit tables via:
  1. **Schema check:** zero prohibited PII column names exist in DuckDB.
  2. **Stratified probe check:** up to 250 sampled patients' raw names, SSNs, drivers, passports, addresses, UUIDs, encounter IDs, and payer IDs checked for exact/substring presence across every text column.
  3. **Regex scan:** DuckDB regex scan across all text columns for raw SSN patterns (`\d{3}-\d{2}-\d{4}`) and unhashed UUIDs.

### Layer 2: Consistent Per-Patient Date Shifting & SQL Proof
- Every patient receives a deterministic non-zero HMAC shift in `[-180, +180]` days applied uniformly across `patients`, `conditions`, `medications`, and `observations`.
- `build_date_shift_proof()` verifies three exact invariants against DuckDB SQL (never hardcoded):
  1. Sum of shifted `birth_date` epochs equals sum of `(raw_birth_date + patient_delta)`.
  2. Sum of intra-patient cross-table intervals (`event_date - birth_date`) across 100% of rows in `conditions`, `medications`, and `observations` matches the unshifted raw tracker.
  3. Sum of stored `age_at_start_years` / `age_at_obs_years` matches pre-shift raw exact ages across 100% of rows, and the headline cohort answer matches (`unshifted == shifted`).

### Layer 3: Persisted Global Query Privacy Firewall
- Enforces `k >= 10` (including suppressing `0`), complement blocking (`N - count in 1..9`), and pairwise + 3-query triangulation differencing detection over opaque hex bitmasks stored in `<db>.query_history.json`.
- Uses one global history (never client-supplied session headers), protected by cross-platform exclusive file locks (`fcntl` / `msvcrt`), with fail-closed behavior on capacity (`2048` entries) or file corruption.
- Pre-registers the primary headline cohort so earlier ad-hoc queries cannot block it.
- Lab distributions expose `P10–P90` percentiles only (never raw single-patient `MIN`/`MAX`) and apply complementary suppression to histogram bins so suppressed cells cannot be subtracted from totals.

## 7. Known Limitations & Future Scope

1. **No differential privacy noise:** Intentionally omitted so local benchmark answers remain exact (`66`) and auditable. A production multi-user deployment should add calibrated `(epsilon, delta)` discrete Laplace/Gaussian noise with durable per-user/org budgets and query-seeded determinism.
2. **Local single-host scope:** Binds strictly to `127.0.0.1` without authentication. Production deployments require authenticated SSO/RBAC over TLS, centralized Redis/PostgreSQL firewall state, and query rate limiting.
3. **Differencing limits:** Local pairwise and 3-query bitmask checks stop simple differencing and triangulation, not arbitrary k-way linear reconstruction or cross-host collusion.
4. **Offline clinical mappings:** Generic drug and UCUM rules run offline with zero external API keys; unseen brand-only strings fall back to cleaned lowercase, and only exact duplicates are removed.
5. **HIPAA Safe Harbor age top-coding:** Ages above 89 are not top-coded in the local benchmark schema to preserve exact age criteria; production exports should top-code ages `> 89`.
