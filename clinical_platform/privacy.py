"""Privacy & de-identification engine: HMAC-SHA256 pseudonymization, date shifting, and PII leak audit.

Key invariants:
- Never persists raw PII (names, addresses, SSN/Drivers/Passport, or raw UUIDs) into the store
  or into quarantine logs.
- Never persists the HMAC salt inside the output database so tokens cannot be reversed from disk.
- Consistent per-patient date shifting shifts all dates for a patient across all 4 tables by the
  exact same non-zero delta in [-180, +180] days, preserving all within-patient chronological
  ordering while obfuscating calendar dates.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from datetime import date, timedelta
from typing import Any

import duckdb

from clinical_platform.config import DATE_SHIFT_MAX_DAYS

_ENTITY_PREFIX: dict[str, str] = {
    "patient": "PAT",
    "encounter": "ENC",
    "payer": "PAY",
    "row": "ROW",
}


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
            self._salt = salt
            self.salt_source = "explicit"
        else:
            env_salt = os.environ.get("CLINICAL_PSEUDO_SALT")
            if env_salt:
                self._salt = env_salt.encode("utf-8")
                self.salt_source = "env:CLINICAL_PSEUDO_SALT"
            else:
                self._salt = secrets.token_bytes(32)
                self.salt_source = "ephemeral_random"

        self.enable_date_shift = enable_date_shift
        self.max_shift_days = max_shift_days
        self._id_cache: dict[tuple[str, str], str] = {}
        self._shift_cache: dict[str, int] = {}

    def pseudonymize(self, entity_type: str, raw_value: str | None) -> str | None:
        """Replace a raw identifier with a stable salted HMAC-SHA256 pseudonym."""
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
        ).hexdigest()[:16]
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
        digest = hmac.new(self._salt, payload.encode("utf-8"), hashlib.sha256).hexdigest()[:16]
        return f"QROW_{digest}"


def scan_database_for_pii(
    con: duckdb.DuckDBPyConnection,
    pii_probes: dict[str, set[str]],
) -> dict[str, Any]:
    """Verify that sampled raw PII values (IDs, SSNs, names, addresses) do not appear anywhere in DuckDB.

    Scans all VARCHAR columns across clean clinical tables and quarantine/audit tables.
    """
    # Filter to reasonably distinctive tokens (>= 5 chars) to avoid false positives on short strings
    probe_tokens: list[tuple[str, str]] = []
    for category, values in pii_probes.items():
        for val in sorted(values):
            cleaned = val.strip()
            if len(cleaned) >= 5:
                probe_tokens.append((category, cleaned))

    if not probe_tokens:
        return {
            "passed": True,
            "probes_checked": 0,
            "tables_scanned": 0,
            "leaks_found": 0,
            "leak_details": [],
        }

    # Register probes in a transient temp table (dropped immediately after scan)
    con.execute("CREATE TEMP TABLE _pii_probes (category VARCHAR, token VARCHAR)")
    con.executemany("INSERT INTO _pii_probes VALUES (?, ?)", probe_tokens)

    tables_to_scan = [
        "patients",
        "conditions",
        "medications",
        "observations",
        "quarantine_log",
        "normalization_audit",
    ]
    leaks: list[dict[str, Any]] = []
    scanned_tables = 0

    for tbl in tables_to_scan:
        cols = con.execute(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'main'
              AND table_name = ?
              AND data_type = 'VARCHAR'
            """,
            [tbl],
        ).fetchall()
        if not cols:
            continue
        scanned_tables += 1
        for (col_name,) in cols:
            # Check exact match AND substring match on quarantine/description fields
            if tbl == "quarantine_log" or col_name in ("description", "text_value", "reason"):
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
            hits = con.execute(q).fetchall()
            for category, count in hits:
                leaks.append(
                    {
                        "table": tbl,
                        "column": col_name,
                        "pii_category": category,
                        "hit_count": int(count),
                    }
                )

    con.execute("DROP TABLE _pii_probes")

    return {
        "passed": len(leaks) == 0,
        "probes_checked": len(probe_tokens),
        "tables_scanned": scanned_tables,
        "leaks_found": sum(item["hit_count"] for item in leaks),
        "leak_details": leaks,
    }
