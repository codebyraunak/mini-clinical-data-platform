"""Privacy-preserving aggregate analytics for Overview, Privacy Center, Data Quality, Insights, and Exports.

Every disclosed patient count is routed through the same persisted global QueryPrivacyFirewall
as /api/v1/query/cohort so cross-endpoint differencing (e.g. Insights -> Cohort Query) is
blocked uniformly. Lab distributions expose P10/P25/P50/P75/P90 percentiles only (never raw
MIN/MAX) and apply small-cell + complementary suppression to histogram bins.
"""

from __future__ import annotations

import csv
import io
import json
from typing import Any, Literal

from clinical_platform.query_engine import ClinicalQueryEngine, CohortCompareRequest

# Fixed clinically meaningful histogram boundaries for common biomarkers
_CLINICAL_LAB_BINS: dict[str, list[tuple[str, float | None, float | None]]] = {
    "4548-4": [
        ("< 5.7%", None, 5.7),
        ("5.7 - 6.4%", 5.7, 6.5),
        ("6.5 - 7.9%", 6.5, 8.0),
        ("8.0 - 9.9%", 8.0, 10.0),
        (">= 10.0%", 10.0, None),
    ],
    "2339-0": [
        ("< 70", None, 70.0),
        ("70 - 99", 70.0, 100.0),
        ("100 - 125", 100.0, 126.0),
        ("126 - 199", 126.0, 200.0),
        (">= 200", 200.0, None),
    ],
    "2345-7": [
        ("< 70", None, 70.0),
        ("70 - 99", 70.0, 100.0),
        ("100 - 125", 100.0, 126.0),
        ("126 - 199", 126.0, 200.0),
        (">= 200", 200.0, None),
    ],
    "33914-3": [
        ("< 30", None, 30.0),
        ("30 - 59", 30.0, 60.0),
        ("60 - 89", 60.0, 90.0),
        (">= 90", 90.0, None),
    ],
    "2093-3": [
        ("< 160", None, 160.0),
        ("160 - 199", 160.0, 200.0),
        ("200 - 239", 200.0, 240.0),
        (">= 240", 240.0, None),
    ],
}

# Safe example clinical research questions researchers can run directly in the console
EXAMPLE_RESEARCH_QUESTIONS: list[dict[str, Any]] = [
    {
        "id": "headline_t2d_metformin_hba1c",
        "title": "Adult T2D on metformin with post-start HbA1c > 5.7%",
        "description": "Primary hackathon cohort question using strictly later calendar day comparison.",
        "query": {
            "diagnosis": {"snomed_code": "44054006"},
            "medication": {"generic_name": "metformin", "min_age_at_first_start": 18},
            "lab": {"loinc_code": "4548-4", "operator": ">", "value": 5.7, "relative_to_first_medication": "after"},
        },
    },
    {
        "id": "t2d_metformin_poor_control",
        "title": "Adult T2D on metformin with post-start HbA1c >= 6.5%",
        "description": "Patients remaining at or above the diabetic HbA1c threshold after starting metformin.",
        "query": {
            "diagnosis": {"snomed_code": "44054006"},
            "medication": {"generic_name": "metformin", "min_age_at_first_start": 18},
            "lab": {"loinc_code": "4548-4", "operator": ">=", "value": 6.5, "relative_to_first_medication": "after"},
        },
    },
    {
        "id": "hypertension_lisinopril",
        "title": "Hypertension patients prescribed lisinopril",
        "description": "Aggregate count of patients diagnosed with hypertension who received lisinopril.",
        "query": {
            "diagnosis": {"snomed_code": "59621000"},
            "medication": {"generic_name": "lisinopril"},
        },
    },
    {
        "id": "small_cell_refusal_demo",
        "title": "Unmatched diagnosis code (small-cell refusal test)",
        "description": "Demonstrates HTTP 403 SUPPRESSED_SMALL_CELL refusal on a synthetic unmatched code.",
        "query": {
            "diagnosis": {"snomed_code": "000000000"},
        },
    },
]


def get_overview(engine: ClinicalQueryEngine) -> dict[str, Any]:
    """Return Overview KPIs, Data Quality Score, headline research question, and safe examples."""
    audit = engine.get_audit_summary()
    rq = engine.answer_primary_research_question()
    tables = audit.get("tables", {})
    total_read = sum(int(t.get("rows_read", 0)) for t in tables.values())
    total_admitted = sum(int(t.get("rows_admitted", 0)) for t in tables.values())
    total_quarantined = sum(int(t.get("rows_quarantined", 0)) for t in tables.values())
    total_flagged = sum(int(t.get("rows_flagged", 0)) for t in tables.values())

    return {
        "schema_version": audit["schema_version"],
        "elapsed_seconds": audit["elapsed_seconds"],
        "kpis": {
            "patients_processed": int(tables.get("patients", {}).get("rows_admitted", 0)),
            "conditions_recorded": int(tables.get("conditions", {}).get("rows_admitted", 0)),
            "medication_records": int(tables.get("medications", {}).get("rows_admitted", 0)),
            "laboratory_observations": int(tables.get("observations", {}).get("rows_admitted", 0)),
            "total_rows_read": total_read,
            "total_rows_admitted": total_admitted,
            "total_rows_quarantined": total_quarantined,
            "total_rows_flagged": total_flagged,
        },
        "data_quality_score": audit.get("data_quality_score", {}),
        "privacy_summary": {
            "pii_audit_passed": bool(audit.get("privacy_audit", {}).get("passed")),
            "pii_probes_checked": int(audit.get("privacy_audit", {}).get("probes_checked", 0)),
            "pii_leaks_found": int(audit.get("privacy_audit", {}).get("leaks_found", 0)),
            "date_shift_enabled": audit["date_shift_enabled"],
            "small_cell_threshold": audit["small_cell_threshold"],
            "invariance_verified": bool(audit.get("date_shift_proof", {}).get("invariance_verified")),
        },
        "research_question": rq,
        "example_questions": EXAMPLE_RESEARCH_QUESTIONS,
    }


def get_privacy_center(engine: ClinicalQueryEngine, *, audit_limit: int = 40) -> dict[str, Any]:
    """Return full Privacy Center state: de-identification, PII scan, date shift, and query audit log."""
    audit = engine.get_audit_summary()
    bonuses = engine.get_bonuses_summary()
    query_audit = engine.audit_log.summarize(limit=audit_limit)

    return {
        "deidentification": audit.get("privacy_audit", {}),
        "date_shift_proof": audit.get("date_shift_proof", {}),
        "firewall": {
            "small_cell_threshold": engine.threshold,
            "complement_guard_enabled": True,
            "differencing_guard_enabled": True,
            "triangulation_guard_enabled": True,
            "cross_endpoint_unified": True,
            "history_persisted": engine.privacy_firewall.state_path is not None,
            "history_entries_recorded": engine.privacy_firewall.recorded_query_count,
            "history_capacity": engine.privacy_firewall.max_history,
            "eviction_policy": "fail_closed_no_eviction",
            "guardrails": bonuses["bonus_2_privacy_firewall"]["guardrails"],
            "limitations": [
                "Local differencing guards cannot prevent arbitrary k-way linear reconstruction or cross-host collusion.",
                "Differential privacy noise is intentionally not implemented so local benchmark counts stay exact.",
                "Sidecar query history covers one local host/database and resets when the database is rebuilt.",
            ],
        },
        "query_audit": query_audit,
    }


def get_data_quality_center(engine: ClinicalQueryEngine) -> dict[str, Any]:
    """Return Data Quality Center payload with complement-safe & firewall-guarded lab unit counts."""
    audit = engine.get_audit_summary()
    tables = audit.get("tables", {})
    k = engine.threshold
    n_total = engine.universe_size

    missing_summary: list[dict[str, Any]] = []
    for tbl_name in ("patients", "conditions", "medications", "observations"):
        t = tables.get(tbl_name, {})
        admitted = max(int(t.get("rows_admitted", 0)), 1)
        for col_name, miss_cnt in sorted(
            (t.get("missing_by_column") or {}).items(),
            key=lambda kv: (-(kv[1] if kv[1] is not None else -1), kv[0]),
        ):
            if miss_cnt is None:
                missing_summary.append(
                    {
                        "table": tbl_name,
                        "column": col_name,
                        "missing_count": None,
                        "missing_pct": None,
                        "suppressed": True,
                    }
                )
            elif miss_cnt > 0:
                missing_summary.append(
                    {
                        "table": tbl_name,
                        "column": col_name,
                        "missing_count": int(miss_cnt),
                        "missing_pct": round((int(miss_cnt) / admitted) * 100.0, 2),
                        "suppressed": False,
                    }
                )

    with engine._connect() as con:
        unit_stats_rows = con.execute(
            """
            SELECT
                loinc_code,
                ANY_VALUE(description) AS description,
                COUNT(DISTINCT canonical_unit) AS unit_count,
                ANY_VALUE(canonical_unit) AS canonical_unit,
                COUNT(*) AS obs_rows,
                LIST(DISTINCT patient_id) AS pids
            FROM observations
            WHERE value_type = 'numeric' AND canonical_unit IS NOT NULL
            GROUP BY loinc_code
            HAVING COUNT(DISTINCT patient_id) >= ?
               AND (? - COUNT(DISTINCT patient_id) = 0 OR ? - COUNT(DISTINCT patient_id) >= ?)
            ORDER BY obs_rows DESC
            LIMIT 15
            """,
            [k, n_total, n_total, k],
        ).fetchall()

    unit_masks = [engine.mask_from_patient_ids(r[5]) for r in unit_stats_rows]
    unit_decisions = engine.privacy_firewall.check_and_record_batch(unit_masks)

    canonical_lab_units = []
    for r, dec in zip(unit_stats_rows, unit_decisions):
        canonical_lab_units.append(
            {
                "loinc_code": r[0],
                "description": r[1],
                "distinct_units": int(r[2]),
                "canonical_unit": r[3],
                "observation_rows": int(r[4]),
                "patient_count": dec.patient_count if dec.allowed else None,
                "patient_count_suppressed": not dec.allowed,
            }
        )

    return {
        "data_quality_score": audit.get("data_quality_score", {}),
        "tables": tables,
        "missing_values": missing_summary,
        "quarantine_summary": audit.get("quarantine_summary", []),
        "quarantine_samples_non_pii": audit.get("quarantine_samples_non_pii", []),
        "normalization_rules": audit.get("normalization_rules", []),
        "data_quality_warnings": audit.get("data_quality_warnings", []),
        "canonical_lab_units": canonical_lab_units,
    }


def _safe_lab_distribution(engine: ClinicalQueryEngine, loinc_code: str) -> dict[str, Any]:
    """Compute firewall-guarded patient-level lab histogram in DuckDB SQL and P10-P90 quantiles."""
    k = engine.threshold
    code = loinc_code.strip()

    with engine._connect() as con:
        meta_row = con.execute(
            """
            SELECT
                ANY_VALUE(description) AS description,
                ANY_VALUE(canonical_unit) AS canonical_unit,
                COUNT(*) AS n_obs,
                LIST(DISTINCT patient_id) AS pids
            FROM observations
            WHERE loinc_code = ?
              AND numeric_value IS NOT NULL
            """,
            [code],
        ).fetchone()

        if not meta_row or not meta_row[3]:
            return {
                "loinc_code": code,
                "allowed": False,
                "status": "SUPPRESSED_SMALL_CELL",
                "message": f"No qualifying numeric lab distribution available for LOINC {code} (k >= {k}).",
                "bins": [],
                "percentiles": None,
            }

        desc, unit, n_obs, pids = meta_row[0], meta_row[1], int(meta_row[2]), meta_row[3]
        total_mask = engine.mask_from_patient_ids(pids)
        total_dec = engine.privacy_firewall.check_and_record(total_mask)
        if not total_dec.allowed or total_dec.patient_count is None:
            return {
                "loinc_code": code,
                "description": desc,
                "canonical_unit": unit,
                "allowed": False,
                "status": total_dec.status,
                "message": total_dec.message,
                "bins": [],
                "percentiles": None,
            }

        n_patients = total_dec.patient_count

        q_row = con.execute(
            """
            WITH latest AS (
                SELECT ARG_MAX(numeric_value, obs_date) AS v
                FROM observations
                WHERE loinc_code = ?
                  AND numeric_value IS NOT NULL
                GROUP BY patient_id
            )
            SELECT
                QUANTILE_CONT(v, 0.10),
                QUANTILE_CONT(v, 0.25),
                QUANTILE_CONT(v, 0.50),
                QUANTILE_CONT(v, 0.75),
                QUANTILE_CONT(v, 0.90)
            FROM latest
            """,
            [code],
        ).fetchone()

        percentiles = None
        if n_patients >= max(20, k * 2) and q_row and all(x is not None for x in q_row):
            percentiles = {
                "p10": round(float(q_row[0]), 2),
                "p25": round(float(q_row[1]), 2),
                "p50_median": round(float(q_row[2]), 2),
                "p75": round(float(q_row[3]), 2),
                "p90": round(float(q_row[4]), 2),
                "note": "Percentiles P10-P90 only; raw single-patient MIN/MAX extremes are never exposed.",
            }

        # Choose clinical bin edges or P10..P90 equal-width edges
        bin_defs = _CLINICAL_LAB_BINS.get(code)
        if bin_defs is None:
            if percentiles and percentiles["p90"] > percentiles["p10"]:
                lo, hi = percentiles["p10"], percentiles["p90"]
                step = (hi - lo) / 3.0
                e1, e2, e3, e4 = round(lo, 2), round(lo + step, 2), round(lo + 2 * step, 2), round(hi, 2)
                bin_defs = [
                    (f"< {e1}", None, e1),
                    (f"{e1} - {e2}", e1, e2),
                    (f"{e2} - {e3}", e2, e3),
                    (f"{e3} - {e4}", e3, e4),
                    (f">= {e4}", e4, None),
                ]
            else:
                bin_defs = [("All qualifying values", None, None)]

        # Perform binning directly inside DuckDB SQL to avoid pulling all values into Python
        case_clauses: list[str] = []
        bin_params: list[Any] = [code]
        for idx, (_label, lo_edge, hi_edge) in enumerate(bin_defs):
            conds: list[str] = []
            if lo_edge is not None:
                conds.append("v >= ?")
                bin_params.append(lo_edge)
            if hi_edge is not None:
                conds.append("v < ?")
                bin_params.append(hi_edge)
            when_expr = " AND ".join(conds) if conds else "TRUE"
            case_clauses.append(f"WHEN {when_expr} THEN {idx}")

        case_sql = "CASE " + " ".join(case_clauses) + " ELSE -1 END"
        binned_rows = con.execute(
            f"""
            WITH latest AS (
                SELECT patient_id, ARG_MAX(numeric_value, obs_date) AS v
                FROM observations
                WHERE loinc_code = ?
                  AND numeric_value IS NOT NULL
                GROUP BY patient_id
            ),
            assigned AS (
                SELECT patient_id, {case_sql} AS bin_idx
                FROM latest
            )
            SELECT bin_idx, LIST(patient_id) AS pids
            FROM assigned
            WHERE bin_idx >= 0
            GROUP BY bin_idx
            """,
            bin_params,
        ).fetchall()

    pids_by_bin: dict[int, list[str]] = {int(r[0]): r[1] for r in binned_rows}
    raw_bins: list[dict[str, Any]] = []
    for idx, (label, _lo, _hi) in enumerate(bin_defs):
        bin_pids = pids_by_bin.get(idx, [])
        mask = engine.mask_from_patient_ids(bin_pids)
        raw_bins.append({"label": label, "raw_count": mask.bit_count(), "mask": mask})

    # Apply small-cell suppression (including 0) + complementary suppression so
    # subtracting visible bins from total never reveals a <k count or exact zero.
    suppressed_indices: set[int] = {i for i, b in enumerate(raw_bins) if b["raw_count"] < k}

    def _enforce_complementary_suppression() -> None:
        if not suppressed_indices:
            return
        suppressed_sum = sum(raw_bins[i]["raw_count"] for i in suppressed_indices)
        while len(suppressed_indices) < 2 or suppressed_sum < k:
            candidates = [
                (b["raw_count"], i)
                for i, b in enumerate(raw_bins)
                if i not in suppressed_indices and b["raw_count"] >= k
            ]
            if not candidates:
                break
            candidates.sort()
            chosen_count, chosen_idx = candidates[0]
            suppressed_indices.add(chosen_idx)
            suppressed_sum += chosen_count

    _enforce_complementary_suppression()

    # Check every candidate visible bin against the global firewall so cross-endpoint differencing is blocked
    visible_indices = [i for i in range(len(raw_bins)) if i not in suppressed_indices]
    bin_decisions = engine.privacy_firewall.check_and_record_batch(
        [raw_bins[i]["mask"] for i in visible_indices]
    )
    newly_suppressed = False
    for idx, dec in zip(visible_indices, bin_decisions):
        if not dec.allowed:
            suppressed_indices.add(idx)
            newly_suppressed = True
    if newly_suppressed:
        _enforce_complementary_suppression()

    safe_bins = []
    for i, b in enumerate(raw_bins):
        if i in suppressed_indices or b["raw_count"] < k:
            safe_bins.append({"label": b["label"], "patient_count": None, "suppressed": True})
        else:
            safe_bins.append({"label": b["label"], "patient_count": b["raw_count"], "suppressed": False})

    return {
        "loinc_code": code,
        "description": desc,
        "canonical_unit": unit,
        "allowed": True,
        "status": "OK",
        "patient_count": n_patients,
        "observation_rows": n_obs,
        "percentiles": percentiles,
        "bins": safe_bins,
    }


def get_research_insights(
    engine: ClinicalQueryEngine,
    *,
    lab_loinc: str = "4548-4",
    top_n: int = 12,
) -> dict[str, Any]:
    """Return firewall-guarded aggregate clinical distributions, lab histogram, and yearly trends."""
    k = engine.threshold
    n_total = engine.universe_size
    meta = engine.get_metadata()
    date_shift_on = meta.get("date_shift_enabled") == "true"
    fetch_lim = min(top_n * 2, 40)

    with engine._connect() as con:
        cond_rows = con.execute(
            """
            SELECT snomed_code, ANY_VALUE(description) AS description,
                   LIST(DISTINCT patient_id) AS pids
            FROM conditions
            GROUP BY snomed_code
            HAVING COUNT(DISTINCT patient_id) >= ?
               AND (? - COUNT(DISTINCT patient_id) = 0 OR ? - COUNT(DISTINCT patient_id) >= ?)
            ORDER BY COUNT(DISTINCT patient_id) DESC
            LIMIT ?
            """,
            [k, n_total, n_total, k, fetch_lim],
        ).fetchall()

        med_rows = con.execute(
            """
            SELECT generic_name, COUNT(*) AS rx_rows, LIST(DISTINCT patient_id) AS pids
            FROM medications
            GROUP BY generic_name
            HAVING COUNT(DISTINCT patient_id) >= ?
               AND (? - COUNT(DISTINCT patient_id) = 0 OR ? - COUNT(DISTINCT patient_id) >= ?)
            ORDER BY COUNT(DISTINCT patient_id) DESC
            LIMIT ?
            """,
            [k, n_total, n_total, k, fetch_lim],
        ).fetchall()

        # Dropdown options do not disclose exact counts (only qualifying LOINC labels);
        # counts are checked through the firewall when a lab is selected.
        lab_catalog_rows = con.execute(
            """
            SELECT loinc_code, ANY_VALUE(description) AS description,
                   ANY_VALUE(canonical_unit) AS canonical_unit,
                   COUNT(DISTINCT patient_id) AS n
            FROM observations
            WHERE value_type = 'numeric' AND canonical_unit IS NOT NULL
            GROUP BY loinc_code
            HAVING COUNT(DISTINCT patient_id) >= ?
               AND (? - COUNT(DISTINCT patient_id) = 0 OR ? - COUNT(DISTINCT patient_id) >= ?)
            ORDER BY
                CASE loinc_code
                    WHEN '4548-4' THEN 1
                    WHEN '2339-0' THEN 2
                    WHEN '2345-7' THEN 3
                    WHEN '33914-3' THEN 4
                    WHEN '2093-3' THEN 5
                    ELSE 10
                END ASC,
                n DESC
            LIMIT 20
            """,
            [max(k, 10), n_total, n_total, k],
        ).fetchall()

        # Yearly de-identified activity trends with per-year patient sets for firewall checks
        yearly_rows = con.execute(
            """
            WITH obs_y AS (
                SELECT CAST(EXTRACT(YEAR FROM obs_date) AS INTEGER) AS yr,
                       LIST(DISTINCT patient_id) AS obs_pids
                FROM observations
                WHERE obs_date IS NOT NULL
                GROUP BY yr
            ),
            med_y AS (
                SELECT CAST(EXTRACT(YEAR FROM start_date) AS INTEGER) AS yr,
                       LIST(DISTINCT patient_id) AS med_pids
                FROM medications
                WHERE start_date IS NOT NULL
                GROUP BY yr
            ),
            dx_y AS (
                SELECT CAST(EXTRACT(YEAR FROM start_date) AS INTEGER) AS yr,
                       LIST(DISTINCT patient_id) AS dx_pids
                FROM conditions
                WHERE start_date IS NOT NULL
                GROUP BY yr
            ),
            years AS (
                SELECT yr FROM obs_y UNION SELECT yr FROM med_y UNION SELECT yr FROM dx_y
            )
            SELECT
                y.yr,
                o.obs_pids,
                m.med_pids,
                d.dx_pids
            FROM years y
            LEFT JOIN obs_y o ON o.yr = y.yr
            LEFT JOIN med_y m ON m.yr = y.yr
            LEFT JOIN dx_y d ON d.yr = y.yr
            WHERE len(COALESCE(o.obs_pids, [])) >= ?
              AND (? - len(COALESCE(o.obs_pids, [])) = 0 OR ? - len(COALESCE(o.obs_pids, [])) >= ?)
            ORDER BY y.yr DESC
            LIMIT 15
            """,
            [k, n_total, n_total, k],
        ).fetchall()

    # Batch-check all disclosed condition, medication, and yearly cohort masks under one firewall lock
    ordered_years = list(reversed(yearly_rows))
    batch_masks: list[int] = []
    batch_masks.extend(engine.mask_from_patient_ids(r[2]) for r in cond_rows)
    batch_masks.extend(engine.mask_from_patient_ids(r[2]) for r in med_rows)
    for _yr, obs_pids, med_pids, dx_pids in ordered_years:
        batch_masks.append(engine.mask_from_patient_ids(obs_pids or []))
        batch_masks.append(engine.mask_from_patient_ids(med_pids or []))
        batch_masks.append(engine.mask_from_patient_ids(dx_pids or []))

    decisions = engine.privacy_firewall.check_and_record_batch(batch_masks)
    pos = 0

    condition_distribution: list[dict[str, Any]] = []
    for r in cond_rows:
        dec = decisions[pos]
        pos += 1
        if dec.allowed and dec.patient_count is not None and len(condition_distribution) < top_n:
            condition_distribution.append(
                {
                    "snomed_code": r[0],
                    "description": r[1],
                    "patient_count": dec.patient_count,
                    "prevalence_pct": round((dec.patient_count / max(n_total, 1)) * 100.0, 1),
                }
            )

    medication_distribution: list[dict[str, Any]] = []
    for r in med_rows:
        dec = decisions[pos]
        pos += 1
        if dec.allowed and dec.patient_count is not None and len(medication_distribution) < top_n:
            medication_distribution.append(
                {
                    "generic_name": r[0],
                    "patient_count": dec.patient_count,
                    "prescription_rows": int(r[1]),
                    "prevalence_pct": round((dec.patient_count / max(n_total, 1)) * 100.0, 1),
                }
            )

    yearly_trends: list[dict[str, Any]] = []
    for yr, _obs_pids, _med_pids, _dx_pids in ordered_years:
        dec_obs, dec_med, dec_dx = decisions[pos], decisions[pos + 1], decisions[pos + 2]
        pos += 3
        if dec_obs.allowed and dec_obs.patient_count is not None:
            yearly_trends.append(
                {
                    "year": int(yr),
                    "observation_patients": dec_obs.patient_count,
                    "medication_patients": dec_med.patient_count if dec_med.allowed else None,
                    "condition_patients": dec_dx.patient_count if dec_dx.allowed else None,
                }
            )

    available_labs = [
        {
            "loinc_code": r[0],
            "description": r[1],
            "canonical_unit": r[2],
        }
        for r in lab_catalog_rows
    ]
    selected_code = lab_loinc.strip()
    if available_labs and not selected_code:
        selected_code = available_labs[0]["loinc_code"]

    return {
        "privacy_threshold": k,
        "date_shift_enabled": date_shift_on,
        "date_shift_disclaimer": (
            "Dates are shifted uniformly per patient within ±180 days; yearly trends reflect de-identified approximate timing."
            if date_shift_on
            else "Date shifting is disabled for this database."
        ),
        "condition_distribution": condition_distribution,
        "medication_distribution": medication_distribution,
        "available_labs": available_labs,
        "lab_distribution": _safe_lab_distribution(engine, selected_code),
        "yearly_trends": yearly_trends,
    }


def compare_cohorts(engine: ClinicalQueryEngine, req: CohortCompareRequest) -> dict[str, Any]:
    """Compare two cohorts side-by-side through the same persisted global privacy firewall."""
    res_a = engine.query_cohort(req.cohort_a, source="api_compare", record_audit=True)
    res_b = engine.query_cohort(req.cohort_b, source="api_compare", record_audit=True)

    ratio = None
    if res_a["allowed"] and res_b["allowed"] and res_a["patient_count"] and res_b["patient_count"]:
        ratio = round(res_b["patient_count"] / res_a["patient_count"], 3)

    return {
        "privacy_threshold": engine.threshold,
        "cohort_a": {"label": req.label_a, **res_a},
        "cohort_b": {"label": req.label_b, **res_b},
        "ratio_b_to_a": ratio,
        "privacy_note": (
            "Both cohorts are checked sequentially against the same persisted global firewall. "
            "Unguarded overlap or difference counts are omitted to prevent differencing disclosure."
        ),
    }


def build_safe_aggregate_export(
    engine: ClinicalQueryEngine,
    export_format: Literal["json", "csv"] = "json",
) -> tuple[str, str, str]:
    """Build a downloadable aggregate-only report (zero row-level data or suppressed counts).

    Returns (content, media_type, filename).
    """
    overview = get_overview(engine)
    insights = get_research_insights(engine, top_n=15)
    privacy = get_privacy_center(engine, audit_limit=20)

    report_payload = {
        "report_type": "aggregate_clinical_summary",
        "privacy_guarantee": f"Aggregate-only output enforcing k >= {engine.threshold}; zero PII or patient-level rows.",
        "kpis": overview["kpis"],
        "data_quality_score": overview["data_quality_score"],
        "privacy_posture": {
            "pii_audit_passed": privacy["deidentification"].get("passed"),
            "leaks_found": privacy["deidentification"].get("leaks_found"),
            "date_shift_enabled": overview["privacy_summary"]["date_shift_enabled"],
            "invariance_verified": overview["privacy_summary"]["invariance_verified"],
            "blocked_queries_logged": privacy["query_audit"]["blocked_count"],
        },
        "headline_research_question": {
            "question": overview["research_question"]["question"],
            "allowed": overview["research_question"]["allowed"],
            "answer": overview["research_question"]["answer"],
            "status": overview["research_question"]["status"],
        },
        "top_conditions_k_safe": insights["condition_distribution"],
        "top_medications_k_safe": insights["medication_distribution"],
    }

    if export_format == "json":
        return (
            json.dumps(report_payload, indent=2),
            "application/json",
            "clinical_aggregate_report.json",
        )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["section", "metric_or_code", "label", "aggregate_value", "unit_or_note"])
    for key, val in overview["kpis"].items():
        writer.writerow(["overview_kpi", key, key.replace("_", " "), val, "rows_or_patients"])
    dq = overview["data_quality_score"]
    if dq:
        writer.writerow(["data_quality", "overall_score", f"Grade {dq.get('grade', '')}", dq.get("overall_score"), "pct"])
    rq = overview["research_question"]
    writer.writerow(
        [
            "research_question",
            "headline_cohort",
            "Adult T2D on metformin with HbA1c > 5.7% after first start",
            rq["answer"] if rq["allowed"] else "SUPPRESSED",
            rq["status"],
        ]
    )
    for item in insights["condition_distribution"]:
        writer.writerow(["condition_distribution", item["snomed_code"], item["description"], item["patient_count"], f"{item['prevalence_pct']}%"])
    for item in insights["medication_distribution"]:
        writer.writerow(["medication_distribution", item["generic_name"], item["generic_name"], item["patient_count"], f"{item['prevalence_pct']}%"])
    return (
        buf.getvalue(),
        "text/csv",
        "clinical_aggregate_report.csv",
    )
