# System Architecture — Mini Clinical Data Platform

## 1. High-Level Overview

The Mini Clinical Data Platform transforms raw, messy EHR CSV exports (`patients.csv`, `conditions.csv`, `medications.csv`, `observations.csv`) into a cleaned, de-identified analytical DuckDB database exposed strictly through an aggregate-only FastAPI research API (loopback-only `127.0.0.1` by default) and a 5-view responsive Clinical Research Console.

```mermaid
flowchart LR
    CSV["Raw Clinical CSVs<br/>(patients, conditions,<br/>medications, observations)"]
    ING["ingest.py<br/>UTF-8 BOM, headers,<br/>exact col count,<br/>128-bit dedupe"]
    NORM["normalize.py<br/>dates, RxNorm generics,<br/>canonical LOINC units,<br/>stop-date repairs, MD5 trackers"]
    PRIV["privacy.py<br/>drop 19 PII cols,<br/>96-bit HMAC pseudonyms,<br/>±180d shift, 3-layer PII scan"]
    REP["report.py<br/>sorted DuckDB atomic load,<br/>MD5 SQL shift proof,<br/>Data Quality Score"]
    DB[("clinical.duckdb<br/>(de-identified,<br/>zone-map sorted)")]
    FW["query_engine.py<br/>extra=forbid, k>=10,<br/>oracle-free full-history<br/>unified firewall + bounded log"]
    AN["analytics.py + api.py<br/>Overview, Privacy, Quality,<br/>Insights, Compare, Export<br/>(security headers, 127.0.0.1)"]
    UI["Clinical Research Console<br/>(5-view responsive HTML/CSS/JS<br/>+ inline SVG charts)"]

    CSV --> ING --> NORM --> PRIV --> REP --> DB
    DB --> FW --> AN --> UI
```

## 2. Module Responsibilities

| Module | Purpose |
|---|---|
| `clinical_platform/config.py` | Required CSV headers, 19 stripped PII/quasi-ID columns, `k = 10` threshold, `±180`-day shift bounds, dynamic `MAX_PLAUSIBLE_DATE` (`today + 365d`), reference clinical codes |
| `clinical_platform/ingest.py` | Directory/header validation (`utf-8-sig` BOM handling, whitespace trimming, blank & duplicate header rejection), exact column-length validation (`len(row) != expected_len`), context-managed streaming 128-bit exact deduplication, salted non-PII quarantine/flag logger |
| `clinical_platform/normalizers/dates.py` | Literal `YYYY-MM-DD` calendar parser with strict UTC offset bounds (`-14:00` to `+14:00`) and exact leap-year calendar age computation |
| `clinical_platform/normalizers/drugs.py` | Offline RxNorm & brand-pack normalization to lowercase generic active ingredients and canonical ingredient tokens (used at both ETL and query time) |
| `clinical_platform/normalizers/units.py` | Per-LOINC canonical UCUM unit resolution, `g/dL -> g/L` and IFCC HbA1c `mmol/mol -> %` conversion, strict UCUM allowlist unit sanitization (redacts free-text/names), non-echoing outlier reasons |
| `clinical_platform/normalize.py` | Row-level clinical validation, finite-float/int guards (`NaN`/`Inf` safe), non-destructive `STOP_BEFORE_START` & `STOP_AFTER_DEATH` repair (`stop_date = NULL`, `FLAGGED_KEPT`), UTC+1 / post-mortem rules, missing-value telemetry, uniform 250-patient reservoir + 100% raw patient ID probe collection, order-independent multiset MD5 shift trackers |
| `clinical_platform/privacy.py` | Ephemeral/env 96-bit HMAC-SHA256 pseudonymizer (enforcing `>= 16`-byte salt strength), deterministic per-patient date shift, case-insensitive 3-layer post-load PII leak scanner (schema check + 100% patient ID exact checks + 250-patient reservoir with word-boundary name checks + SSN/UUID/email regex scans across all 7 tables + `pipeline_metadata`) |
| `clinical_platform/report.py` | Collision-free atomic `.tmp -> replace` DuckDB load (with `.wal` cleanup on error) with zone-map `ORDER BY`, deterministic Data Quality Score (`0–100`), non-hardcoded DuckDB SQL multiset MD5 verification of birth dates, death dates, stop dates, cross-table intervals, and pre-shift ages |
| `clinical_platform/pipeline.py` | Orchestrates `ingest -> normalize -> privacy -> report`, runs post-persist `pipeline_metadata` PII scan, cleans temporary staged CSVs in `finally`, and resets sidecar query history/audit files on DB rebuild |
| `clinical_platform/query_engine.py` | Parameterized aggregate SQL builder (`LIKE` wildcard escaping, `ConfigDict(extra="forbid")`, finite `LabFilter` values, generic drug input normalization), cross-platform file-locked (`fcntl` + `msvcrt`) oracle-free fail-closed full-history `QueryPrivacyFirewall` with batch checking, bounded rolling `QueryAuditLog` (500 entries), immutable metadata/audit caching, primary + complementary `< k` suppression on researcher-facing ETL audit rule counts |
| `clinical_platform/analytics.py` | Unified firewall-guarded (`k >= 10`) endpoints for Overview, Privacy Center, Data Quality Center, Research Insights (DuckDB SQL histogram binning, `P10–P90` quantiles, complementary bin suppression), Cohort Comparison, and JSON/CSV aggregate exports |
| `clinical_platform/api.py` | FastAPI application exposing REST endpoints, HTTP security/no-cache header middleware (`nosniff`, `DENY`, `no-referrer`, `no-store`), lock-serialized `POST /api/v1/break-tests/run`, static console assets, and sanitized HTTP 500 error handling |
| `clinical_platform/break_tests.py` | 7 adversarial bad-input and privacy attack tests executed strictly on isolated synthetic fixtures |
| `clinical_platform/cli.py` | CLI commands: `run`, `query`, `bonuses`, `break-tests`, `serve` (enforces loopback-only host bind unless `--allow-non-local` is passed, and suppresses `< k` rule counts in human-readable summaries) |

## 3. DuckDB Schema & Zone-Map Optimization

All tables are staged to temporary CSVs inside a `tempfile.TemporaryDirectory()` and bulk-loaded via DuckDB `read_csv(...)` into a collision-free temporary DB file (`os.replace` on commit, full `.tmp`/`.wal` cleanup on error) with explicit `ORDER BY` sorting to maximize DuckDB min/max row-group zone-map pruning:

| Table | Sort Order | Contents |
|---|---|---|
| `patients` | `ORDER BY patient_id` | `patient_id` (`PAT_*`), shifted `birth_date`, shifted `death_date`, `gender`, `healthcare_expenses`, `healthcare_coverage` |
| `conditions` | `ORDER BY snomed_code, patient_id, start_date` | Pseudonymized patient/encounter IDs, shifted dates, pre-shift `age_at_start_years`, `snomed_code`, `description`, `quality_flag` |
| `medications` | `ORDER BY generic_name, patient_id, start_date` | Pseudonymized patient/encounter/payer IDs, shifted dates, pre-shift `age_at_start_years`, `rxnorm_code`, `generic_name`, `ingredient_tokens`, `dispenses`, `total_cost`, `reason_code`, `reason_description`, `quality_flag` |
| `observations` | `ORDER BY loinc_code, obs_date, patient_id` | Pseudonymized patient/encounter IDs, shifted `obs_date`, pre-shift `age_at_obs_years`, `loinc_code`, `description`, `numeric_value`, `text_value`, `canonical_unit`, `value_type` |
| `quarantine_log` | Insertion order | `source_table`, `source_row_num`, `row_fingerprint` (salted hash), `disposition` (`REJECTED` / `FLAGGED_KEPT`), `rule_code`, `reason`, `non_pii_context` (sanitized) |
| `normalization_audit` | Table / frequency order | `table_name`, `rule_name`, `action`, `rows_affected`, `description` |
| `data_quality_warnings` | Insertion order | Non-destructive statistical alerts (e.g., bimodal Globulin `10834-0` scale) |
| `pipeline_metadata` | Key/value | Schema version, build ID, elapsed time, table summaries, Data Quality Score JSON, PII audit JSON, verified MD5 date-shift proof JSON |

## 4. Clinical Data Processing Rules

- **Strict CSV framing & numeric safety:** UTF-8 BOM stripped (`utf-8-sig`), header whitespace trimmed, blank and duplicate headers rejected, rows with fewer or more columns than the header quarantined as `MALFORMED_ROW_LENGTH`, and non-finite `NaN`/`Infinity` strings safely coerced to `NULL` rather than crashing ETL or storing `NaN`.
- **Non-destructive stop-date repairs:** Medication and condition rows with a valid `START` date and inverted (`STOP < START`) or post-death (`STOP > DEATHDATE + 1 day`) stop date are preserved with `stop_date = NULL`, tagged `STOP_BEFORE_START_NULLED` or `STOP_AFTER_DEATH_NULLED`, and logged in `quarantine_log` as `FLAGGED_KEPT`. This avoids silently dropping valid prescription start dates that determine first-exposure eligibility.
- **Temporal edge cases:** ISO timestamps and bare dates normalize to literal `YYYY-MM-DD` (avoiding timezone rollover bugs). Prescriptions up to `DEATHDATE + 1 day` and post-mortem codes (`69453-9`, `QALY`, `DALY`, `QOLS`) are permitted. Exact integer ages are calculated from raw unshifted dates before date shifting so leap-year (`Feb 29`) birthdays never drift.
- **Standardization:** Prescriptions map offline to lowercase generic active ingredients (applied both during ETL and as a fallback in `/query/cohort`); labs normalize to one canonical UCUM unit per LOINC code (e.g., `g/dL -> g/L`, IFCC HbA1c `mmol/mol -> %`) with incompatible units quarantined and free-text unit labels redacted.

## 5. Data Quality Score Formula

The Overview and Data Quality Center display a deterministic `0–100` score computed directly from actual pipeline telemetry in `report.py`:

$$\text{Score} = 0.30\,\text{Admission} + 0.20\,\text{DuplicateFree} + 0.20\,\text{Validity} + 0.15\,\text{UnitConsistency} + 0.15\,\text{PrivacyAudit}$$

- If the post-load PII leak scan fails (`leaks_found > 0`, prohibited schema columns, or raw SSN/UUID/email regex matches), the overall score is forced to `0.0` (Grade `D`).
- Grade bands: `A` (`>= 95`), `B` (`>= 85`), `C` (`>= 70`), `D` (`< 70`).

## 6. Privacy & Security Model

### Layer 1: De-Identification & Verified Zero-PII Audit
- 19 direct and quasi-identifying columns are dropped before staging (`SSN`, `DRIVERS`, `PASSPORT`, `PREFIX`, `FIRST`, `LAST`, `SUFFIX`, `MAIDEN`, `BIRTHPLACE`, `ADDRESS`, `CITY`, `COUNTY`, `ZIP`, `LAT`, `LON`, `RACE`, `ETHNICITY`, `STATE`, `MARITAL`).
- Linkage keys (`Id`/`PATIENT`, `ENCOUNTER`, `PAYER`) are replaced with deterministic 96-bit HMAC-SHA256 pseudonyms (`PAT_*`, `ENC_*`, `PAY_*`) keyed by an ephemeral 256-bit secret (or validated `>= 16`-byte `CLINICAL_PSEUDO_SALT`) that is never written to DuckDB.
- `scan_database_for_pii()` verifies all 7 clinical/audit tables plus `pipeline_metadata` post-persist via:
  1. **Schema check:** zero prohibited PII column names exist in DuckDB.
  2. **Case-insensitive probe check:** exact match across **100% of raw patient IDs** plus case-insensitive substring/word-boundary checks from a uniform 250-patient reservoir sample (`5,073` probes on MITRE Coherent; word-boundary enforcement for `first_name`/`last_name` eliminates base64 PNG false positives in `observations.text_value` while still catching lowercased leaked names).
  3. **Regex scan:** DuckDB regex scan across all text columns for raw SSNs (`\d{3}-\d{2}-\d{4}`), unhashed UUIDs, and email addresses.

### Layer 2: Consistent Per-Patient Date Shifting & Multiset MD5 SQL Proof
- Every patient receives a deterministic non-zero HMAC shift in `[-180, +180]` days applied uniformly across `patients`, `conditions`, `medications`, and `observations`.
- `build_date_shift_proof()` verifies three order-independent, duplicate-safe **56-bit multiset MD5 row-digest sums** against DuckDB SQL (never hardcoded, impervious to opposite-sign `+5d/-5d` cancellation):
  1. Per-patient `birth_date` and `death_date` shift digest across 100% of `patients`.
  2. Intra-patient cross-table intervals (`event_date - birth_date` and `stop_date - birth_date`) across 100% of rows in `conditions`, `medications`, and `observations`.
  3. Pre-shift exact `age_at_start_years` / `age_at_obs_years` digests across 100% of rows, plus headline cohort invariance (`unshifted == shifted`, `66 == 66`).

### Layer 3: Unified Oracle-Free Persisted Global Query Privacy Firewall
- Gates **every** patient-count disclosure surface through one shared persisted bitmask history (`<db>.query_history.json`): `/query/cohort`, `/query/compare`, `/catalog`, `/insights` (conditions, medications, yearly trends, lab totals & visible histogram bins), and `/quality/center` (`canonical_lab_units`).
- Enforces `k >= 10` (including suppressing `0`), complement blocking (`N - count in 1..9`), and **full-history** pairwise + exact 3-query triangulation differencing (no sliding-window eviction).
- Checks corrupted state, `build_id` mismatch, and history capacity (`2048`) **before** cohort size or complement checks (eliminating corrupted-state and full-capacity `< 10` size oracles).
- Uses one global history (ignoring client session headers) protected by cross-platform exclusive locks (`fcntl` / `msvcrt`), pins the Overview funnel stages at startup so earlier queries cannot block the primary research question, logs non-PII decisions to a bounded rolling `QueryAuditLog` (500 entries), applies primary + complementary `< k` suppression to researcher-facing ETL audit rule counts & samples, and never exposes raw `MIN`/`MAX` lab values.

## 7. Known Limitations & Future Scope

1. **No differential privacy noise:** Intentionally omitted so local benchmark answers remain exact (`66`) and auditable. A production multi-user deployment should add calibrated `(epsilon, delta)` discrete Laplace/Gaussian noise with durable per-user/org budgets and query-seeded determinism.
2. **Local single-host scope:** Enforces loopback `127.0.0.1` binding by default without user authentication. Production deployments require authenticated SSO/RBAC over TLS, centralized Redis/PostgreSQL firewall state, and query rate limiting.
3. **Differencing limits:** Full-history pairwise and 3-query bitmask checks defeat direct differencing, cross-endpoint subtraction, and 3-query triangulation, but cannot defeat arbitrary k-way linear reconstruction or cross-host collusion without DP noise.
4. **Offline clinical mappings:** Generic drug and UCUM rules run offline with zero external API keys; unseen brand-only strings fall back to cleaned lowercase, and only exact duplicates are removed.
5. **HIPAA Safe Harbor scope:** This local prototype is not a certified HIPAA compliance assessment; production exports require formal legal/expert determination and age `> 89` top-coding.
