# Design Notes and AI Log

## Architecture and data choices
I split the ETL into four modules (`ingest.py`, `normalize.py`, `privacy.py`, `report.py`, run via `pipeline.py`) that load any matching four-CSV folder into a zone-map-sorted, de-identified DuckDB store, served locally on `127.0.0.1` by FastAPI (`query_engine.py`, `analytics.py`, `api.py`) and a five-view vanilla HTML/CSS/JS Research Console. The query API accepts only diagnosis, medication, and lab filters; Pydantic `extra="forbid"` rejects demographic or PII fields with HTTP 422.

Nothing is dropped silently. Extra-column or short CSV rows, duplicate headers, exact duplicates (1,249 observations), orphan patient IDs, invalid dates or UTC offsets, and incompatible lab units go to `quarantine_log` (`REJECTED`) with a hashed fingerprint, rule code, and sanitized non-PII reason. Rows with a valid `START` date and `STOP < START` (70 medications) are kept with `stop_date = NULL` and logged as `FLAGGED_KEPT`. A transparent Data Quality Score (99.22/100, Grade A on MITRE Coherent) weights admission, duplicates, validity, canonical units, and privacy audit results.

Dates normalize to literal `YYYY-MM-DD`, keeping post-mortem codes (`69453-9`, `QALY`, `DALY`, `QOLS`) and prescriptions up to `DEATHDATE + 1 day` for UTC rollover. Drugs map offline to generics, and labs use one UCUM unit per LOINC (`g/dL` to `g/L`, IFCC `mmol/mol` to `%` for HbA1c). Before loading DuckDB, I strip 19 direct and quasi-identifying columns (including `RACE`, `ETHNICITY`, `STATE`, `MARITAL`), hash linkage IDs with a validated >=16-byte ephemeral 96-bit HMAC-SHA256 salt (never stored), and scan all 7 tables via schema checks, 1,783 identifier probes, and SSN/UUID regex scans (0 leaks).

## Bonuses and multi-query privacy
Each patient gets a deterministic ±180-day shift across all tables; integer age is computed pre-shift so leap-year birthdays do not drift. Exact DuckDB SQL checksums verify birth-date shifts, cross-table intervals, and pre-shift ages across 100% of rows; both unshifted and shifted runs return **66 patients** (3,539 -> 382 T2D -> 215 metformin -> 215 aged 18+ -> 66 with HbA1c > 5.7% strictly later).

The query guard enforces `k >= 10` (including `0`), blocks complements near `N`, and checks pairwise and 3-query differences against one shared hex-bitmask history persisted beside DuckDB with `fcntl`/`msvcrt` locks. History fails closed at capacity (2,048) or corruption, records allowed and blocked queries in a non-PII audit log, and pre-registers the headline cohort so earlier queries cannot block it. Lab charts expose `P10-P90` percentiles only (no raw `MIN`/`MAX`) and complementary-suppressed bins.

In production, local differencing guards cannot stop collusion or linear reconstruction. A multi-user deployment needs authenticated differential privacy (`epsilon, delta`) with durable budgets, query-seeded noise, rate limits, and HIPAA age > 89 top-coding.

## Limits
I omitted DP noise and login so the benchmark stays exact (66) and auditable on `127.0.0.1`. Sidecar history covers one host and resets on rebuild. Offline drug/unit rules fall back to lowercase for unseen brands, and only exact duplicates are removed.

## AI log
I used AI for CSV profiling, RxNorm/LOINC rules, scaffolding, and tests. Four mistakes were caught and fixed:
1. *Session-header bypass:* Early history keyed on `X-Researcher-Session`. Replaced with fail-closed global locked history and headline pre-registration.
2. *Small-group leaks:* Earlier docs, raw `MAX` text, and zero bins risked small-group disclosure. Scrubbed all small-group counts, switched to P10-P90 quantiles and complementary bin suppression, and kept attack demos on synthetic fixtures.
3. *Destructive `STOP < START` & audit gaps:* Early rules dropped inverted-stop rows, accepted extra CSV columns, and hardcoded two shift booleans. Switched to keep+null+flag, exact row lengths, and real DuckDB SQL checksums.
4. *Scope bloat:* Cut DP noise and race/state filters (`extra="forbid"`), bound to `127.0.0.1`, and kept ETL split into four modules.
