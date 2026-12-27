# Design Notes and AI Log

## Architecture and data choices
I split the ETL into four modules (`ingest.py`, `normalize.py`, `privacy.py`, `report.py`, run from `pipeline.py`) that load any matching four-CSV folder into a de-identified DuckDB store, served locally on `127.0.0.1` by FastAPI. The query API only accepts diagnosis, medication, and lab filters.

Nothing is dropped silently. Exact duplicates (1,249 observations), unknown patient IDs, invalid or pre-birth/post-death dates, and incompatible lab units go to `quarantine_log` (`REJECTED`) with a hashed fingerprint and rule code. When a row has a valid `START` date but `STOP < START` (70 medication rows), I keep it, set `stop_date` to null, and log `FLAGGED_KEPT` so valid start dates stay intact.

Dates normalize to literal `YYYY-MM-DD`, keeping post-mortem codes (`69453-9`, `QALY`, `DALY`, `QOLS`) and prescriptions up to `DEATHDATE + 1 day` for UTC rollover. All 164 drugs map to generics, and labs use one unit per LOINC (UCUM aliases, `g/dL` to `g/L`, IFCC `mmol/mol` to `%` for HbA1c). Before loading DuckDB, I strip 19 direct and quasi-identifying columns (including `RACE`, `ETHNICITY`, `STATE`, and `MARITAL`), hash linkage IDs with an ephemeral HMAC-SHA256 salt that is never saved, and scan every table (0 leaks across 488 probes).

## Bonuses and multi-query privacy
Each patient gets a deterministic date shift within ±180 days across all tables; integer age is computed before shifting so leap-year birthdays do not drift. Both unshifted and shifted runs return **66 patients** (3,539 -> 382 T2D -> 215 metformin -> 215 aged 18+ -> 66 with HbA1c > 5.7% strictly later).

The query guard enforces `k >= 10` (including `0`), blocks complement queries close to `N`, and checks pairwise and 3-query differences against one shared history of hex bitmasks persisted beside DuckDB (`fcntl`-locked) across restarts and CLI runs. The headline cohort is pre-registered so earlier queries cannot block it; attack demos run on synthetic fixtures only.

In production, local differencing checks cannot stop collusion or linear reconstruction. A multi-user deployment needs authenticated differential privacy (`epsilon, delta`) with durable budgets, query-seeded noise, complementary suppression in cross-tabs, rate limits, and HIPAA age > 89 top-coding.

## Limits
I left out DP noise and login so the benchmark stays exact (66) and the code stays small to audit; the server binds only to `127.0.0.1`. File-backed history covers one host and resets on rebuild. Drug and unit rules run offline (unseen brand-only strings fall back to lowercase), and only exact duplicates are removed.

## AI log
I used AI for CSV profiling, drafting RxNorm/LOINC rules, module/API scaffolding, and synthetic fixtures. Four mistakes had to be fixed:
1. *Session-header bypass:* The first guard tracked history per `X-Researcher-Session`, letting callers reset it. Replaced with persisted global history and headline pre-registration.
2. *Small-group leaks:* Earlier docs and UI presets cited real small-group counts and rare codes. Removed from docs, UI, API, and git history; demos use synthetic fixtures only.
3. *Destructive `STOP < START` and edge cases:* Early rules dropped inverted-stop rows, broke post-mortem/UTC+1 rows, set a high HDL floor, and drifted leap-year ages. Switched `STOP < START` to keep+null+flag, added UTC+1/post-mortem rules, set lipid floors to `0.0`, warned on bimodal `10834-0`, and pre-computed ages.
4. *Scope bloat:* Cut DP code, race/state filters, and a heavy UI; bound to `127.0.0.1` and split `pipeline.py` into four files.
