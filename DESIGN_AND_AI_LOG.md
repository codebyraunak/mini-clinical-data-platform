# Mini Clinical Data Platform — Design Brief & AI Log

## 1. Architecture & Data Decisions
Modular ETL (`ingest.py`, `normalize.py`, `privacy.py`, `report.py`, wired by `pipeline.py`) transforms any four-CSV folder into an atomic, de-identified **DuckDB** store behind a local `127.0.0.1` **FastAPI** aggregate API (diagnosis, medication, and lab filters only).

- **Quarantine & Non-Destructive Repair:** Exact duplicates (`1,249` observations), orphan IDs, impossible/pre-birth/post-death dates, and incompatible units are logged as `REJECTED` in `quarantine_log` with non-PII HMAC fingerprints (zero silent drops). For `STOP < START` with a valid `START` (`70` medication rows), we **keep the row, null `STOP`, and log `FLAGGED_KEPT`** so valid start dates are never dropped.
- **Normalization & De-Identification:** Maps dates to literal `YYYY-MM-DD` (`+1 day` UTC end-of-life tolerance and post-mortem `69453-9`/`QALY`/`DALY`/`QOLS` kept), all `164` drugs to generics, and labs to one unit per LOINC (`UCUM` aliases, `g/dL → g/L`, IFCC `mmol/mol → %`). Strips `19` PII/quasi-ID columns (including `RACE`, `ETHNICITY`, `STATE`, `MARITAL`), pseudonymizes IDs via ephemeral HMAC-SHA256 (salt never stored), and runs a zero-PII scan (`0` leaks, `488` probes).

## 2. Bonuses & Multi-Query Defense
- **Date Shifting:** Deterministic `±180`-day per-patient offset across all tables with pre-shift `age_at_event_years` (leap-year safe). Unshifted and shifted runs both yield **66 patients** (`3,539 → 382` T2D `→ 215` metformin `→ 215` aged `≥ 18 →` **66** with HbA1c `> 5.7%` strictly later).
- **Persisted Global Privacy Firewall:** Enforces `k ≥ 10` (including `0`), complement blocking, and pairwise + 3-query triangulation over one global history of opaque hex bitmasks persisted beside DuckDB (`fcntl`-locked atomic writes surviving restarts and CLI runs). Pre-registering the headline cohort ensures earlier queries cannot block it; attack demos use synthetic fixtures only.
- **Production Defense:** Needs authenticated per-user differential privacy (`ε, δ`) with durable budgets, query-seeded noise, complementary suppression in cross-tabs, rate limits, and HIPAA age `> 89` top-coding.

## 3. Limits & What We Left Out
- **No DP noise or login in code:** Keeps the benchmark exact (`66`) and code auditable; binds strictly to `127.0.0.1`.
- **Single-host history:** Persisted file guards one host/DB (reset on rebuild) but does not replace central storage in multi-node setups or block arbitrary linear reconstruction.
- **Offline rules:** Deterministic drug/LOINC tables require no API keys; unseen brand-only strings fall back to lowercase text. Only exact duplicates are removed.

## 4. AI Log
- **Used AI for:** CSV profiling, RxNorm/LOINC rules, modular ETL/API scaffolding, and pytest/synthetic fixtures.
- **Mistakes caught & changes made:**
  1. *Session bypass:* AI keyed history on `X-Researcher-Session`. **Fixed:** Replaced with one persisted global history shared across restarts/CLI calls and pre-registered the headline cohort.
  2. *Small-group leaks:* Earlier docs/UI cited real small-group counts and rare codes. **Fixed:** Removed all real small-group numbers from docs, UI, API, and git history; demos use synthetic fixtures only.
  3. *Destructive `STOP < START` & edge cases:* AI dropped inverted-stop rows, rejected post-mortem/UTC+1 records, over-tightened HDL bounds, and drifted leap-year ages under shifting. **Fixed:** Keep valid `START` + null `STOP` + flag, add UTC+1/post-mortem allowlists, set lipid floor `0.0`, warn on bimodal `10834-0`, and pre-compute ages.
  4. *Scope bloat:* Cut DP code, race/state filters, and heavy UI; bound to `127.0.0.1` and split `pipeline.py` into four modules.
