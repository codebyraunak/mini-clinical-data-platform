"""Privacy & de-identification engine: HMAC-SHA256 pseudonymization, date shifting, and PII leak audit.

Key invariants:
- Never persists raw PII (names, addresses, SSN/Drivers/Passport, or raw UUIDs) into the store
  or into quarantine logs.
- Never persists the HMAC salt inside the output database so tokens cannot be reversed from disk.
- Validates explicit/environment salts to reject weak or blank values.
- Consistent per-patient date shifting shifts all dates for a patient across all 4 tables by the
  exact same non-zero delta in [-180, +180] days, preserving within-patient chronological order.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from datetime import date, timedelta
from typing import Any

import duckdb

from clinical_platform.config import DATE_SHIFT_MAX_DAYS, STRIPPED_PII_COLUMNS

_ENTITY_PREFIX: dict[str, str] = {
    "patient": "PAT",
    "encounter": "ENC",
    "payer": "PAY",
    "row": "ROW",
}

MIN_SALT_BYTES: int = 16

# Regex patterns to catch leaked SSNs or raw standard UUIDs anywhere in the output database
_SSN_REGEX = r"(?:^|[^0-9])\d{3}-\d{2}-\d{4}(?:[^0-9]|$)"
_UUID_REGEX = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"


class PrivacyEngine:
    """Deterministic within-run pseudonymizer and per-patient date shifter."""

    def __init__(
        self,
        *,
        salt: bytes | None = None,
        enable_date_shift: bool = True,
        max_shift_days: int = DATE_SHIFT_MAX_DAYS,
    ) -> None:
        if salt is not None:
            if not isinstance(salt, (bytes, bytearray)) or len(salt) < MIN_SALT_BYTES:
                raise ValueError(
                    f"Explicit pseudonymization salt must be at least {MIN_SALT_BYTES} bytes."
                )
            self._salt = bytes(salt)
            self.salt_source = "explicit"
        else:
            env_salt = os.environ.get("CLINICAL_PSEUDO_SALT")
            if env_salt is not None and env_salt != "":
                cleaned_env = env_salt.strip().encode("utf-8")
                if len(cleaned_env) < MIN_SALT_BYTES:
                    raise ValueError(
                        f"CLINICAL_PSEUDO_SALT must be at least {MIN_SALT_BYTES} non-whitespace bytes."
                    )
                self._salt = cleaned_env
                self.salt_source = "env:CLINICAL_PSEUDO_SALT"
            else:
                self._salt = secrets.token_bytes(32)
                self.salt_source = "ephemeral_random"

        if max_shift_days < 1:
            raise ValueError("max_shift_days must be >= 1")
        self.enable_date_shift = enable_date_shift
        self.max_shift_days = max_shift_days
        self._id_cache: dict[tuple[str, str], str] = {}
        self._shift_cache: dict[str, int] = {}

    def pseudonymize(self, entity_type: str, raw_value: str | None) -> str | None:
        """Replace a raw identifier with a stable salted 96-bit HMAC-SHA256 pseudonym."""
        if raw_value is None:
            return None
        cleaned = raw_value.strip()
        if not cleaned:
            return None

        cache_key = (entity_type, cleaned)
        cached = self._id_cache.get(cache_key)
        if cached is not None:
            return cached

        prefix = _ENTITY_PREFIX.get(entity_type, "ID")
        digest = hmac.new(
            self._salt,
            f"{entity_type}:{cleaned}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:24]
        token = f"{prefix}_{digest}"
        self._id_cache[cache_key] = token
        return token

    def date_shift_days(self, raw_patient_id: str) -> int:
        """Return the consistent non-zero per-patient date shift in days."""
        if not self.enable_date_shift:
            return 0
        cached = self._shift_cache.get(raw_patient_id)
        if cached is not None:
            return cached

        digest = hmac.new(
            self._salt,
            f"date_shift:{raw_patient_id}".encode("utf-8"),
            hashlib.sha256,
        ).digest()
        # Map uniformly onto [-max_shift_days..-1] U [+1..+max_shift_days]
        span = self.max_shift_days * 2
        idx = int.from_bytes(digest[:4], "big") % span
        delta = idx - self.max_shift_days
        if delta >= 0:
            delta += 1
        self._shift_cache[raw_patient_id] = delta
        return delta

    @staticmethod
    def shift_date(value: date | None, delta_days: int) -> date | None:
        """Shift a calendar date by delta_days (returns None if input is None)."""
        if value is None:
            return None
        if delta_days == 0:
            return value
        return value + timedelta(days=delta_days)

    def row_fingerprint(self, table_name: str, row_num: int, raw_row: tuple[str, ...]) -> str:
        """Compute a non-identifying HMAC fingerprint for quarantine audit traceability."""
        payload = f"{table_name}:{row_num}:" + "\x1f".join(raw_row)
        digest = hmac.new(self._salt, payload.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
        return f"QROW_{digest}"


def scan_database_for_pii(
    con: duckdb.DuckDBPyConnection,
    pii_probes: dict[str, set[str]],
) -> dict[str, Any]:
    """Verify that zero raw PII, prohibited columns, SSNs, or raw UUIDs exist in DuckDB.

    Runs three independent checks across all clinical and audit tables:
    1. Schema check: confirms zero stripped PII column names exist in any DuckDB table.
    2. Probe scan: checks sampled raw identifiers (patient/encounter/payer IDs, SSN,
       drivers, passport, names, addresses) against every VARCHAR column.
    3. Regex scan: checks all VARCHAR columns for raw SSN or standard UUID patterns.
    """
    tables_to_scan = [
        "patients",
        "conditions",
        "medications",
        "observations",
        "quarantine_log",
        "normalization_audit",
        "data_quality_warnings",
    ]
    prohibited_names = {col.lower() for col in STRIPPED_PII_COLUMNS}
    prohibited_columns_found: list[dict[str, str]] = []
    varchar_columns_by_table: dict[str, list[str]] = {}

    for tbl in tables_to_scan:
        all_cols = con.execute(
            """
            SELECT column_name, data_type
            FROM information_schema.columns
            WHERE table_schema = 'main'
              AND table_name = ?
            """,
            [tbl],
        ).fetchall()
        if not all_cols:
            continue
        vcols: list[str] = []
        for col_name, dtype in all_cols:
            if col_name.lower() in prohibited_names:
                prohibited_columns_found.append({"table": tbl, "column": col_name})
            if dtype == "VARCHAR":
                vcols.append(col_name)
        varchar_columns_by_table[tbl] = vcols

    # Filter to reasonably distinctive tokens (>= 5 chars) to avoid false positives on short strings
    probe_tokens: list[tuple[str, str]] = []
    for category, values in pii_probes.items():
        for val in sorted(values):
            cleaned = val.strip()
            if len(cleaned) >= 5:
                probe_tokens.append((category, cleaned))

    leaks: list[dict[str, Any]] = []
    regex_hits: list[dict[str, Any]] = []

    if probe_tokens:
        con.execute("CREATE TEMP TABLE _pii_probes (category VARCHAR, token VARCHAR)")
        con.executemany("INSERT INTO _pii_probes VALUES (?, ?)", probe_tokens)

    try:
        for tbl, vcols in varchar_columns_by_table.items():
            for col_name in vcols:
                if probe_tokens:
                    if tbl in ("quarantine_log", "data_quality_warnings") or col_name in (
                        "description",
                        "text_value",
                        "reason",
                        "non_pii_context",
                        "detail",
                    ):
                        q = f"""
                            SELECT p.category, COUNT(*) AS hits
                            FROM {tbl} t
                            JOIN _pii_probes p
                              ON t.{col_name} IS NOT NULL
                             AND instr(t.{col_name}, p.token) > 0
                            GROUP BY p.category
                        """
                    else:
                        q = f"""
                            SELECT p.category, COUNT(*) AS hits
                            FROM {tbl} t
                            JOIN _pii_probes p
                              ON t.{col_name} = p.token
                            GROUP BY p.category
                        """
                    for category, count in con.execute(q).fetchall():
                        leaks.append(
                            {
                                "table": tbl,
                                "column": col_name,
                                "pii_category": category,
                                "hit_count": int(count),
                            }
                        )

                # Regex scan for raw SSN or standard UUIDs in every VARCHAR column
                for pattern_name, pattern_sql in (("raw_ssn_pattern", _SSN_REGEX), ("raw_uuid_pattern", _UUID_REGEX)):
                    row = con.execute(
                        f"""
                        SELECT COUNT(*)
                        FROM {tbl}
                        WHERE {col_name} IS NOT NULL
                          AND regexp_matches({col_name}, ?)
                        """,
                        [pattern_sql],
                    ).fetchone()
                    hit_cnt = int(row[0]) if row and row[0] else 0
                    if hit_cnt > 0:
                        regex_hits.append(
                            {
                                "table": tbl,
                                "column": col_name,
                                "pattern": pattern_name,
                                "hit_count": hit_cnt,
                            }
                        )
    finally:
        if probe_tokens:
            con.execute("DROP TABLE IF EXISTS _pii_probes")

    schema_ok = len(prohibited_columns_found) == 0
    regex_ok = len(regex_hits) == 0
    probes_ok = len(leaks) == 0
    total_leaks = (
        sum(item["hit_count"] for item in leaks)
        + len(prohibited_columns_found)
        + sum(item["hit_count"] for item in regex_hits)
    )

    return {
        "passed": schema_ok and regex_ok and probes_ok,
        "probes_checked": len(probe_tokens),
        "tables_scanned": len(varchar_columns_by_table),
        "leaks_found": total_leaks,
        "leak_details": leaks,
        "schema_check_passed": schema_ok,
        "prohibited_columns_found": prohibited_columns_found,
        "regex_pattern_scan_passed": regex_ok,
        "regex_pattern_hits": regex_hits,
    }
