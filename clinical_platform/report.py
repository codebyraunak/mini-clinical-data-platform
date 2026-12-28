"""DuckDB bulk loading, data-quality scoring, verified date-shift invariance proof, and reporting."""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import duckdb

from clinical_platform import __version__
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
    data_quality_score: dict[str, Any] = field(default_factory=dict)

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
            "data_quality_score": self.data_quality_score,
        }


def load_staged_tables(
    con: duckdb.DuckDBPyConnection,
    staged_paths: dict[str, Path],
    norm_counts: NormCounter,
) -> None:
    """Bulk-load sorted clinical tables (for DuckDB zone-map pruning) and audit tables."""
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
        ORDER BY patient_id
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
        ORDER BY snomed_code, patient_id, start_date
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
        ORDER BY generic_name, patient_id, start_date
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
        ORDER BY loinc_code, obs_date, patient_id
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
        SELECT COUNT(*), MEDIAN(numeric_value), QUANTILE_CONT(numeric_value, 0.90), MAX(numeric_value)
        FROM observations
        WHERE loinc_code = '10834-0' AND canonical_unit = 'g/L'
        """
    ).fetchone()
    if glob_stats and glob_stats[0] and glob_stats[0] >= SMALL_CELL_THRESHOLD:
        cnt, med, p90, mx = glob_stats
        if med is not None and med < 10.0 and mx is not None and mx >= 20.0:
            p90_text = f"{p90:.2f}" if p90 is not None else "n/a"
            warnings.append(
                {
                    "warning_code": "UPSTREAM_UNIT_SCALE_BIMODALITY",
                    "table_name": "observations",
                    "detail": (
                        f"LOINC 10834-0 (Globulin, canonical g/L, n={cnt}) shows bimodal scale "
                        f"(median {med:.2f} g/L, P90 {p90_text} g/L alongside converted g/dL rows >= 20 g/L). "
                        "Strict UCUM dimensional conversion (g/dL * 10 -> g/L) was preserved for dataset generality."
                    ),
                }
            )

    return warnings


def persist_warnings(
    con: duckdb.DuckDBPyConnection,
    warnings_list: list[dict[str, Any]],
) -> None:
    """Create and populate data_quality_warnings prior to the PII leak scan."""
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


def compute_data_quality_score(
    summaries: dict[str, TableSummary],
    pii_audit: dict[str, Any],
    warnings_list: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute a transparent, deterministic 0-100 data quality score from actual run metrics."""
    total_read = sum(s.rows_read for s in summaries.values())
    total_admitted = sum(s.rows_admitted for s in summaries.values())
    total_quarantined = sum(s.rows_quarantined for s in summaries.values())
    total_flagged = sum(s.rows_flagged for s in summaries.values())
    total_dupes = sum(s.quarantine_by_rule.get("EXACT_DUPLICATE", 0) for s in summaries.values())
    total_non_dupe_issues = max(0, (total_quarantined - total_dupes) + total_flagged)

    denom = max(total_read, 1)
    admission_ratio = total_admitted / denom
    dupe_free_ratio = max(0.0, 1.0 - (total_dupes / denom))
    validity_ratio = max(0.0, 1.0 - (total_non_dupe_issues / denom))

    multi_unit_warnings = sum(1 for w in warnings_list if w["warning_code"] == "MULTIPLE_CANONICAL_UNITS")
    bimodal_warnings = sum(1 for w in warnings_list if w["warning_code"] == "UPSTREAM_UNIT_SCALE_BIMODALITY")
    unit_ratio = max(0.0, 1.0 - (0.25 * multi_unit_warnings) - (0.05 * bimodal_warnings))

    privacy_passed = bool(pii_audit.get("passed"))
    privacy_ratio = 1.0 if privacy_passed else 0.0

    components = [
        {
            "name": "Admission Integrity",
            "weight": 0.30,
            "score_pct": round(admission_ratio * 100.0, 2),
            "detail": f"{total_admitted:,} of {total_read:,} rows admitted to clean tables",
        },
        {
            "name": "Duplicate-Free Rate",
            "weight": 0.20,
            "score_pct": round(dupe_free_ratio * 100.0, 2),
            "detail": f"{total_dupes:,} exact duplicate rows quarantined",
        },
        {
            "name": "Temporal & Schema Validity",
            "weight": 0.20,
            "score_pct": round(validity_ratio * 100.0, 2),
            "detail": f"{total_quarantined - total_dupes:,} non-duplicate rows rejected, {total_flagged:,} repaired & flagged",
        },
        {
            "name": "Canonical Unit Consistency",
            "weight": 0.15,
            "score_pct": round(unit_ratio * 100.0, 2),
            "detail": (
                f"{multi_unit_warnings} multi-unit conflicts, {bimodal_warnings} upstream scale warnings"
            ),
        },
        {
            "name": "Privacy & De-Identification Audit",
            "weight": 0.15,
            "score_pct": round(privacy_ratio * 100.0, 2),
            "detail": (
                f"0 leaks across {pii_audit.get('probes_checked', 0)} probes, schema & regex scans"
                if privacy_passed
                else f"FAILED ({pii_audit.get('leaks_found', 0)} leaks detected)"
            ),
        },
    ]

    weighted = sum(c["weight"] * (c["score_pct"] / 100.0) for c in components)
    overall = round(weighted * 100.0, 2) if privacy_passed else 0.0
    if overall >= 95.0:
        grade = "A"
    elif overall >= 85.0:
        grade = "B"
    elif overall >= 70.0:
        grade = "C"
    else:
        grade = "D"

    return {
        "overall_score": overall,
        "grade": grade,
        "formula": (
            "30% Admission Integrity + 20% Duplicate-Free Rate + 20% Temporal/Schema Validity "
            "+ 15% Canonical Unit Consistency + 15% Privacy Audit (0 if PII scan fails)"
        ),
        "components": components,
    }


def build_date_shift_proof(
    con: duckdb.DuckDBPyConnection,
    trackers: RawCohortTrackers,
    deltas: list[int],
    enable_date_shift: bool,
) -> dict[str, Any]:
    """Verify date-shift invariance, cross-table day intervals, and pre-shift ages against DuckDB."""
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

    # Order-independent, duplicate-safe multiset MD5 56-bit digest verification across 100% of rows
    # (immune to opposite-sign +N/-N cancellation; covers birth_date, death_date, start_date, stop_date, obs_date, ages)
    pat_digest_row = con.execute(
        """
        SELECT COALESCE(
            SUM(
                CAST(
                    '0x' || substr(
                        md5(
                            patient_id || '|' ||
                            CAST(DATEDIFF('day', DATE '1970-01-01', birth_date) AS VARCHAR) || '|' ||
                            COALESCE(CAST(DATEDIFF('day', birth_date, death_date) AS VARCHAR), 'NONE')
                        ),
                        1,
                        14
                    )
                    AS HUGEINT
                )
            ),
            0
        )
        FROM patients
        """
    ).fetchone()
    db_patient_digest = int(pat_digest_row[0]) if pat_digest_row and pat_digest_row[0] is not None else 0
    birth_shift_verified = db_patient_digest == trackers.patient_shift_digest

    cond_chk = con.execute(
        """
        SELECT
            COALESCE(
                SUM(
                    CAST(
                        '0x' || substr(
                            md5(
                                c.patient_id || '|' ||
                                CAST(DATEDIFF('day', p.birth_date, c.start_date) AS VARCHAR) || '|' ||
                                COALESCE(CAST(DATEDIFF('day', c.start_date, c.stop_date) AS VARCHAR), 'NONE') || '|' ||
                                c.snomed_code
                            ),
                            1,
                            14
                        )
                        AS HUGEINT
                    )
                ),
                0
            ),
            COALESCE(
                SUM(
                    CAST(
                        '0x' || substr(
                            md5(c.patient_id || '|' || CAST(c.age_at_start_years AS VARCHAR) || '|' || c.snomed_code),
                            1,
                            14
                        )
                        AS HUGEINT
                    )
                ),
                0
            )
        FROM conditions c
        INNER JOIN patients p ON p.patient_id = c.patient_id
        """
    ).fetchone()
    med_chk = con.execute(
        """
        SELECT
            COALESCE(
                SUM(
                    CAST(
                        '0x' || substr(
                            md5(
                                m.patient_id || '|' ||
                                CAST(DATEDIFF('day', p.birth_date, m.start_date) AS VARCHAR) || '|' ||
                                COALESCE(CAST(DATEDIFF('day', m.start_date, m.stop_date) AS VARCHAR), 'NONE') || '|' ||
                                m.rxnorm_code
                            ),
                            1,
                            14
                        )
                        AS HUGEINT
                    )
                ),
                0
            ),
            COALESCE(
                SUM(
                    CAST(
                        '0x' || substr(
                            md5(m.patient_id || '|' || CAST(m.age_at_start_years AS VARCHAR) || '|' || m.rxnorm_code),
                            1,
                            14
                        )
                        AS HUGEINT
                    )
                ),
                0
            )
        FROM medications m
        INNER JOIN patients p ON p.patient_id = m.patient_id
        """
    ).fetchone()
    obs_chk = con.execute(
        """
        SELECT
            COALESCE(
                SUM(
                    CAST(
                        '0x' || substr(
                            md5(
                                o.patient_id || '|' ||
                                CAST(DATEDIFF('day', p.birth_date, o.obs_date) AS VARCHAR) || '|' ||
                                o.loinc_code
                            ),
                            1,
                            14
                        )
                        AS HUGEINT
                    )
                ),
                0
            ),
            COALESCE(
                SUM(
                    CAST(
                        '0x' || substr(
                            md5(o.patient_id || '|' || CAST(o.age_at_obs_years AS VARCHAR) || '|' || o.loinc_code),
                            1,
                            14
                        )
                        AS HUGEINT
                    )
                ),
                0
            )
        FROM observations o
        INNER JOIN patients p ON p.patient_id = o.patient_id
        """
    ).fetchone()

    intervals_ok = (
        int(cond_chk[0]) == trackers.cond_interval_digest
        and int(med_chk[0]) == trackers.med_interval_digest
        and int(obs_chk[0]) == trackers.obs_interval_digest
    )
    ages_ok = (
        int(cond_chk[1]) == trackers.cond_age_digest
        and int(med_chk[1]) == trackers.med_age_digest
        and int(obs_chk[1]) == trackers.obs_age_digest
    )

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
        "invariance_verified": (unshifted_count == shifted_count) and birth_shift_verified and intervals_ok and ages_ok,
        "birth_date_shift_verified": birth_shift_verified,
        "death_and_stop_dates_verified": birth_shift_verified and intervals_ok,
        "leap_year_age_preserved": ages_ok,
        "intra_patient_intervals_preserved": intervals_ok,
        "verification_method": "multiset_md5_56bit_row_digests",
    }


def persist_metadata(
    con: duckdb.DuckDBPyConnection,
    *,
    enable_date_shift: bool,
    elapsed: float,
    summaries: dict[str, TableSummary],
    pii_audit: dict[str, Any],
    date_shift_proof: dict[str, Any],
    data_quality_score: dict[str, Any],
) -> None:
    """Persist pipeline_metadata into DuckDB."""
    con.execute(
        """
        CREATE TABLE pipeline_metadata (
            key VARCHAR PRIMARY KEY,
            value VARCHAR
        )
        """
    )
    meta_items = {
        "schema_version": __version__,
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
                    "missing_by_column": v.missing_by_column,
                }
                for k, v in summaries.items()
            }
        ),
        "privacy_audit_json": json.dumps(pii_audit),
        "date_shift_proof_json": json.dumps(date_shift_proof),
        "data_quality_score_json": json.dumps(data_quality_score),
    }
    con.executemany("INSERT INTO pipeline_metadata VALUES (?, ?)", list(meta_items.items()))
