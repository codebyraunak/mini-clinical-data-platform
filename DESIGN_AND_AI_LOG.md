# Design Notes and AI Log

## Architecture and data choices
I split the ETL into four modules (`ingest.py`, `normalize.py`, `privacy.py`, `report.py`, run via `pipeline.py`) loading any matching four-CSV folder into a zone-map-sorted, de-identified DuckDB store, served locally on `127.0.0.1` by FastAPI (`query_engine.py`, `analytics.py`, `api.py`) and a five-view responsive HTML/CSS/JS Research Console. The CLI refuses non-loopback binds unless `--allow-non-local` is set, and the API adds `nosniff`, `DENY`, `no-referrer`, and `no-store` headers. Queries accept only diagnosis, medication, and lab filters; `extra="forbid"` rejects demographic/PII fields and `NaN`/`Inf` with HTTP 422.

Nothing is dropped silently. Blank or duplicate headers, short or extra-column CSV rows, exact duplicates (1,249 observations), orphan IDs, invalid dates/UTC offsets, and bad lab units go to `quarantine_log` (`REJECTED`) with a salted hash fingerprint and sanitized non-PII reason. Rows with a valid `START` date and inverted (`STOP < START`) or post-death (`STOP > DEATHDATE + 1 day`) stop dates (73 medication rows on MITRE Coherent) are kept with `stop_date = NULL` and logged as `FLAGGED_KEPT`; researcher-facing APIs apply complementary `< 10` suppression to audit rule counts. A documented Data Quality Score (99.22/100, Grade A) weights admission, duplicates, validity, canonical units, and privacy audit results.

Dates normalize to literal `YYYY-MM-DD`, keeping post-mortem codes (`69453-9`, `QALY`, `DALY`, `QOLS`) and prescriptions up to `DEATHDATE + 1 day`. Drugs map offline to generics (at ETL and query time), and labs normalize to one UCUM unit per LOINC (`g/dL` to `g/L`, IFCC `mmol/mol` to `%` for HbA1c). Before loading DuckDB, I strip 19 direct/quasi-ID columns (`RACE`, `ETHNICITY`, `STATE`, `MARITAL`, etc.), hash linkage IDs with a validated >=16-byte ephemeral 96-bit HMAC-SHA256 salt (never stored), and scan all 7 tables plus `pipeline_metadata` via schema checks, 5,073 case-insensitive probes (100% raw patient IDs + 250-patient reservoir with word-boundary name checks), and SSN/UUID/email regex scans (0 leaks).

## Bonuses and multi-query privacy
Each patient gets a deterministic ±180-day shift across all tables; integer age is computed pre-shift so leap-year birthdays do not drift. Order-independent DuckDB SQL MD5 row digests verify birth dates, death dates, stop dates, cross-table intervals, and pre-shift ages across 100% of rows (catching opposite-sign `+5d/-5d` shifts); unshifted, shifted, and raw pandas (`check.py`) runs all return **66 patients** (3,539 -> 382 T2D -> 215 metformin -> 215 aged 18+ -> 66 with HbA1c > 5.7% strictly later).

One unified global firewall gates Cohort, Compare, Catalog, Insights, and Quality Center: enforcing `k >= 10` (including `0`), complement blocking, and full-history pairwise + 3-query triangulation over hex bitmasks persisted with `fcntl`/`msvcrt` locks. Corrupted state, build-ID mismatch, and capacity (2,048) fail closed *before* size checks (zero size oracle). History pins Overview funnel stages at startup, writes to a bounded 500-entry JSONL audit log, and lab charts show `P10–P90` quantiles with complementary bin suppression.

In production, local differencing guards cannot stop collusion or linear reconstruction; multi-user deployment needs authenticated differential privacy (`epsilon, delta`) with durable budgets, query-seeded noise, rate limits, and HIPAA age > 89 top-coding.

## Limits
DP noise and login are omitted so the local benchmark stays exact (66) on `127.0.0.1`. Sidecar history covers one host and resets on rebuild. Offline mappings fall back to lowercase for unseen brands, and only exact duplicates are dropped.

## AI log
I used AI for profiling, RxNorm/LOINC rules, scaffolding, and adversarial tests. Four mistakes were caught and fixed:
1. *Bypass & oracle holes:* Replaced `X-Researcher-Session`, unguarded Insights counts, a 24-entry triangulation slice, and post-size fail-closed checks with one oracle-free, full-history unified firewall.
2. *Small-group leaks:* Scrubbed real small-group counts from docs/UI/API, switched to `P10–P90` quantiles, added complementary suppression on lab bins and `< 10` audit rules, and kept attack demos on synthetic fixtures.
3. *ETL & audit gaps:* Kept valid `START` on inverted/post-death stop dates, guarded `NaN`/`Inf` inputs, blocked extra CSV columns, and upgraded scalar shift sums to multiset MD5 row digests.
4. *Scope & binding:* Cut DP noise and race/state filters (`extra="forbid"`), enforced `127.0.0.1` binding, and kept ETL split into four modules (54/54 tests passing).
