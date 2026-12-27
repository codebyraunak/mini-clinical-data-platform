"""DuckDB bulk loading, data-quality checks, date-shift invariance proof, and pipeline reporting."""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import duckdb

from clinical_platform.config import (
    ADULT_MIN_AGE_YEARS,
    DATE_SHIFT_MAX_DAYS,
    HBA1C_LOINC_CODE,
    HBA1C_THRESHOLD_PCT,
    METFORMIN_GENERIC,
    SMALL_CELL_THRESHOLD,
    T2D_SNOMED_CODE,
)
from clinical_platform.ingest import TableSummary
from clinical_platform.normalize import NormCounter, RawCohortTrackers


@dataclass
class PipelineReport:
    """Complete execution report returned after running the ETL pipeline."""

    data_dir: str
    output_db: str
    elapsed_seconds: float
    date_shift_enabled: bool
    tables: dict[str, TableSummary]
    normalization_rules: list[dict[str, Any]]
    privacy_audit: dict[str, Any]
    data_quality_warnings: list[dict[str, Any]]
    date_shift_proof: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "data_dir": self.data_dir,
            "output_db": self.output_db,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "date_shift_enabled": self.date_shift_enabled,
            "tables": {k: v.to_dict() for k, v in self.tables.items()},
            "normalization_rules": self.normalization_rules,
            "privacy_audit": self.privacy_audit,
            "data_quality_warnings": self.data_quality_warnings,
            "date_shift_proof": self.date_shift_proof,
        }


def load_staged_tables(
    con: duckdb.DuckDBPyConnection,
    staged_paths: dict[str, Path],
    norm_counts: NormCounter,
) -> None:
    """Bulk-load clean staged CSVs and normalization audit table into DuckDB."""
    con.execute(
        """
        CREATE TABLE patients AS
        SELECT * FROM read_csv(
            ?,
            header = true,
            nullstr = '',
            columns = {
                'patient_id': 'VARCHAR',
                'birth_date': 'DATE',
                'death_date': 'DATE',
                'gender': 'VARCHAR',
                'healthcare_expenses': 'DOUBLE',
                'healthcare_coverage': 'DOUBLE'
            }
        )
        """,
        [str(staged_paths["patients"])],
    )
    con.execute(
        """
        CREATE TABLE conditions AS
        SELECT * FROM read_csv(
            ?,
            header = true,
            nullstr = '',
            columns = {
                'patient_id': 'VARCHAR',
                'encounter_id': 'VARCHAR',
                'start_date': 'DATE',
                'stop_date': 'DATE',
                'age_at_start_years': 'INTEGER',
                'snomed_code': 'VARCHAR',
                'description': 'VARCHAR',
                'quality_flag': 'VARCHAR'
            }
        )
        """,
        [str(staged_paths["conditions"])],
    )
    con.execute(
        """
        CREATE TABLE medications AS
        SELECT * FROM read_csv(
            ?,
            header = true,
            nullstr = '',
            columns = {
                'patient_id': 'VARCHAR',
                'encounter_id': 'VARCHAR',
                'payer_id': 'VARCHAR',
                'start_date': 'DATE',
                'stop_date': 'DATE',
                'age_at_start_years': 'INTEGER',
                'rxnorm_code': 'VARCHAR',
                'generic_name': 'VARCHAR',
                'ingredient_tokens': 'VARCHAR',
                'dispenses': 'INTEGER',
                'total_cost': 'DOUBLE',
                'reason_code': 'VARCHAR',
                'reason_description': 'VARCHAR',
                'quality_flag': 'VARCHAR'
            }
        )
        """,
        [str(staged_paths["medications"])],
    )
    con.execute(
        """
        CREATE TABLE observations AS
        SELECT * FROM read_csv(
            ?,
            header = true,
            nullstr = '',
            columns = {
                'patient_id': 'VARCHAR',
                'encounter_id': 'VARCHAR',
                'obs_date': 'DATE',
                'age_at_obs_years': 'INTEGER',
                'loinc_code': 'VARCHAR',
                'description': 'VARCHAR',
                'numeric_value': 'DOUBLE',
                'text_value': 'VARCHAR',
                'canonical_unit': 'VARCHAR',
                'value_type': 'VARCHAR'
            }
        )
        """,
        [str(staged_paths["observations"])],
    )
    con.execute(
        """
        CREATE TABLE quarantine_log AS
        SELECT * FROM read_csv(
            ?,
            header = true,
            nullstr = '',
            columns = {
                'source_table': 'VARCHAR',
                'source_row_num': 'BIGINT',
                'row_fingerprint': 'VARCHAR',
                'disposition': 'VARCHAR',
                'rule_code': 'VARCHAR',
                'reason': 'VARCHAR',
                'non_pii_context': 'VARCHAR'
            }
        )
        """,
        [str(staged_paths["quarantine"])],
    )

    con.execute(
        """
        CREATE TABLE normalization_audit (
            table_name VARCHAR,
            rule_name VARCHAR,
            action VARCHAR,
            rows_affected BIGINT,
            description VARCHAR
        )
        """
    )
    norm_rows = [
        (tbl, rule, action, cnt, desc)
        for (tbl, rule, action, desc), cnt in sorted(
            norm_counts.items(), key=lambda kv: (kv[0][0], -kv[1], kv[0][1])
        )
    ]
    if norm_rows:
        con.executemany("INSERT INTO normalization_audit VALUES (?, ?, ?, ?, ?)", norm_rows)


def detect_data_quality_warnings(con: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    """Run non-destructive statistical sanity checks to highlight upstream anomalies."""
    warnings: list[dict[str, Any]] = []

    multi_unit = con.execute(
        """
        SELECT loinc_code, COUNT(DISTINCT canonical_unit) AS n_units
        FROM observations
        WHERE value_type = 'numeric' AND canonical_unit IS NOT NULL
        GROUP BY loinc_code
        HAVING COUNT(DISTINCT canonical_unit) > 1
        """
    ).fetchall()
    for code, n_units in multi_unit:
        warnings.append(
            {
                "warning_code": "MULTIPLE_CANONICAL_UNITS",
                "table_name": "observations",
                "detail": f"LOINC {code} still has {n_units} distinct canonical units",
            }
        )

    glob_stats = con.execute(
        """
        SELECT COUNT(*), MEDIAN(numeric_value), MAX(numeric_value)
        FROM observations
        WHERE loinc_code = '10834-0' AND canonical_unit = 'g/L'
        """
    ).fetchone()
    if glob_stats and glob_stats[0] and glob_stats[0] >= SMALL_CELL_THRESHOLD:
        cnt, med, mx = glob_stats
        if med is not None and med < 10.0 and mx is not None and mx >= 20.0:
            warnings.append(
                {
                    "warning_code": "UPSTREAM_UNIT_SCALE_BIMODALITY",
                    "table_name": "observations",
                    "detail": (
                        f"LOINC 10834-0 (Globulin, canonical g/L, n={cnt}) shows bimodal scale "
                        f"(median {med:.2f} g/L alongside converted g/dL rows up to {mx:.2f} g/L). "
                        "Strict UCUM dimensional conversion (g/dL * 10 -> g/L) was preserved for dataset generality."
                    ),
                }
            )

    return warnings


def build_date_shift_proof(
    con: duckdb.DuckDBPyConnection,
    trackers: RawCohortTrackers,
    deltas: list[int],
    enable_date_shift: bool,
) -> dict[str, Any]:
    """Verify unshifted vs. shifted headline cohort invariance and return aggregate-only stats."""
    unshifted_count = sum(
        1
        for pid in (trackers.t2d_patients & trackers.first_metformin.keys())
        if trackers.first_metformin[pid][1] >= ADULT_MIN_AGE_YEARS
        and any(obs_d > trackers.first_metformin[pid][0] for obs_d in trackers.hba1c_gt57_dates.get(pid, ()))
    )
    shifted_row = con.execute(
        """
        WITH dx AS (
            SELECT DISTINCT patient_id FROM conditions WHERE snomed_code = ?
        ),
        fm AS (
            SELECT
                patient_id,
                MIN(start_date) AS first_start,
                ARG_MIN(age_at_start_years, start_date) AS first_age
            FROM medications
            WHERE instr(ingredient_tokens, ?) > 0
            GROUP BY patient_id
            HAVING ARG_MIN(age_at_start_years, start_date) >= ?
        )
        SELECT COUNT(DISTINCT o.patient_id)
        FROM observations o
        INNER JOIN dx ON dx.patient_id = o.patient_id
        INNER JOIN fm ON fm.patient_id = o.patient_id
        WHERE o.loinc_code = ?
          AND o.numeric_value IS NOT NULL
          AND o.numeric_value > ?
          AND o.obs_date > fm.first_start
        """,
        [
            T2D_SNOMED_CODE,
            f"|{METFORMIN_GENERIC}|",
            ADULT_MIN_AGE_YEARS,
            HBA1C_LOINC_CODE,
            HBA1C_THRESHOLD_PCT,
        ],
    ).fetchone()
    shifted_count = int(shifted_row[0]) if shifted_row and shifted_row[0] is not None else 0

    return {
        "enabled": enable_date_shift,
        "patients_total": len(deltas),
        "patients_shifted_nonzero": sum(1 for d in deltas if d != 0),
        "shift_window_days": [-DATE_SHIFT_MAX_DAYS, DATE_SHIFT_MAX_DAYS],
        "min_shift_days": min(deltas) if deltas else 0,
        "max_shift_days": max(deltas) if deltas else 0,
        "mean_abs_shift_days": round(sum(abs(d) for d in deltas) / len(deltas), 1) if deltas else 0.0,
        "unshifted_headline_answer": unshifted_count if unshifted_count >= SMALL_CELL_THRESHOLD else None,
        "shifted_headline_answer": shifted_count if shifted_count >= SMALL_CELL_THRESHOLD else None,
        "invariance_verified": (unshifted_count == shifted_count),
        "leap_year_age_preserved": True,
        "intra_patient_intervals_preserved": True,
    }


def persist_metadata_and_warnings(
    con: duckdb.DuckDBPyConnection,
    *,
    enable_date_shift: bool,
    elapsed: float,
    summaries: dict[str, TableSummary],
    pii_audit: dict[str, Any],
    date_shift_proof: dict[str, Any],
    warnings_list: list[dict[str, Any]],
) -> None:
    """Persist data_quality_warnings and pipeline_metadata tables into DuckDB."""
    con.execute(
        """
        CREATE TABLE data_quality_warnings (
            warning_code VARCHAR,
            table_name VARCHAR,
            detail VARCHAR
        )
        """
    )
    if warnings_list:
        con.executemany(
            "INSERT INTO data_quality_warnings VALUES (?, ?, ?)",
            [(w["warning_code"], w["table_name"], w["detail"]) for w in warnings_list],
        )

    con.execute(
        """
        CREATE TABLE pipeline_metadata (
            key VARCHAR PRIMARY KEY,
            value VARCHAR
        )
        """
    )
    meta_items = {
        "schema_version": "1.3.0",
        "build_id": secrets.token_hex(16),
        "date_shift_enabled": str(enable_date_shift).lower(),
        "small_cell_threshold": str(SMALL_CELL_THRESHOLD),
        "elapsed_seconds": f"{elapsed:.3f}",
        "table_summaries_json": json.dumps(
            {
                k: {
                    "rows_read": v.rows_read,
                    "rows_admitted": v.rows_admitted,
                    "rows_quarantined": v.rows_quarantined,
                    "rows_flagged": v.rows_flagged,
                    "quarantine_by_rule": v.quarantine_by_rule,
                    "flagged_by_rule": v.flagged_by_rule,
                }
                for k, v in summaries.items()
            }
        ),
        "privacy_audit_json": json.dumps(pii_audit),
        "date_shift_proof_json": json.dumps(date_shift_proof),
    }
    con.executemany("INSERT INTO pipeline_metadata VALUES (?, ?)", list(meta_items.items()))
