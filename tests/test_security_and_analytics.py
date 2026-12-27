"""Security, CSV validation, date-shift verifier integrity, concurrency, and safe analytics tests."""

from __future__ import annotations

import csv
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import duckdb
import pytest
from fastapi.testclient import TestClient

from clinical_platform.api import create_app
from clinical_platform.break_tests import (
    CONDITION_HEADER,
    MEDICATION_HEADER,
    OBSERVATION_HEADER,
    PATIENT_HEADER,
    _make_base_dataset,
    _materialize,
)
from clinical_platform.ingest import validate_data_dir
from clinical_platform.normalize import RawCohortTrackers
from clinical_platform.pipeline import run_pipeline
from clinical_platform.query_engine import ClinicalQueryEngine, CohortQuery, LabFilter
from clinical_platform.report import build_date_shift_proof


def test_extra_column_short_row_and_utf8_bom_handling(tmp_path: Path) -> None:
    """Extra columns (shifted fields) and short rows are both quarantined; UTF-8 BOM headers are accepted."""
    data_dir = tmp_path / "bom_and_extra"
    db_path = tmp_path / "bom_and_extra.duckdb"
    tables = _make_base_dataset()
    _materialize(data_dir, tables)

    # Rewrite patients.csv with UTF-8 BOM
    p_path = data_dir / "patients.csv"
    raw_text = p_path.read_text(encoding="utf-8")
    p_path.write_text("\ufeff" + raw_text, encoding="utf-8")

    # Append 1 extra-column observation row and 1 short observation row
    with (data_dir / "observations.csv").open("a", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["2019-06-01T10:00:00Z", "fixture-patient-0001", "enc-x", "4548-4", "HbA1c", "6.5", "%", "numeric", "EXTRA_COL"])
        w.writerow(["2019-06-01T10:00:00Z", "fixture-patient-0001", "enc-y"])

    rep = run_pipeline(data_dir, db_path, enable_date_shift=True)
    assert rep.tables["patients"].rows_admitted == 38
    assert rep.tables["observations"].quarantine_by_rule.get("MALFORMED_ROW") == 2
    assert rep.privacy_audit["passed"] is True
    assert rep.data_quality_score["overall_score"] > 90.0


def test_duplicate_csv_header_rejected(tmp_path: Path) -> None:
    data_dir = tmp_path / "dup_header"
    _materialize(data_dir, _make_base_dataset())
    # Introduce duplicate column name in conditions.csv
    c_path = data_dir / "conditions.csv"
    with c_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(CONDITION_HEADER + ["CODE"])
    with pytest.raises(ValueError, match="duplicate column headers"):
        validate_data_dir(data_dir)


def test_date_shift_proof_detects_real_tampering(tmp_path: Path) -> None:
    """Verify date_shift_proof flags are backed by DuckDB checks and fail if dates are altered."""
    data_dir = tmp_path / "shift_verify"
    db_path = tmp_path / "shift_verify.duckdb"
    _materialize(data_dir, _make_base_dataset())
    rep = run_pipeline(data_dir, db_path, enable_date_shift=True)

    proof = rep.date_shift_proof
    assert proof["invariance_verified"] is True
    assert proof["birth_date_shift_verified"] is True
    assert proof["intra_patient_intervals_preserved"] is True
    assert proof["leap_year_age_preserved"] is True

    # Tamper with one patient's birth_date inside DuckDB and re-verify against empty/mismatched trackers
    with duckdb.connect(str(db_path)) as con:
        con.execute("UPDATE patients SET birth_date = birth_date + INTERVAL 5 DAY")
        tampered = build_date_shift_proof(con, RawCohortTrackers(), [1] * 38, True)
    assert tampered["birth_date_shift_verified"] is False
    assert tampered["intra_patient_intervals_preserved"] is False
    assert tampered["invariance_verified"] is False


def test_disallowed_extra_query_fields_and_like_wildcards(tmp_path: Path) -> None:
    """Unsupported fields (race, state, patient_id) return 422; SQL LIKE wildcards are escaped."""
    data_dir = tmp_path / "validation_csv"
    db_path = tmp_path / "validation.duckdb"
    _materialize(data_dir, _make_base_dataset())
    run_pipeline(data_dir, db_path, enable_date_shift=True)
    client = TestClient(create_app(db_path))

    # Disallowed demographic / PII fields MUST fail with HTTP 422 (extra="forbid")
    for bad_payload in (
        {"race": "white"},
        {"state": "Massachusetts"},
        {"patient_id": "PAT_123"},
        {"diagnosis": {"snomed_code": "44054006", "extra_field": "x"}},
        {"medication": {"generic_name": "metformin", "ssn": "999-00-0001"}},
    ):
        resp = client.post("/api/v1/query/cohort", json=bad_payload)
        assert resp.status_code == 422

    # LIKE wildcards '%' and '_' must match literally (0 matches -> HTTP 403 SUPPRESSED_SMALL_CELL)
    for wildcard in ("%", "____", "Diabetes%"):
        resp = client.post("/api/v1/query/cohort", json={"diagnosis": {"description_contains": wildcard}})
        assert resp.status_code == 403
        assert resp.json()["status"] == "SUPPRESSED_SMALL_CELL"
        assert resp.json()["patient_count"] is None


def test_firewall_fails_closed_on_capacity_and_corrupted_state(tmp_path: Path) -> None:
    data_dir = tmp_path / "fail_closed_csv"
    db_path = tmp_path / "fail_closed.duckdb"
    _materialize(data_dir, _make_base_dataset())
    run_pipeline(data_dir, db_path, enable_date_shift=True)

    # 1. Capacity limit: max_history=2 (headline cohort=1 pinned, 1 more allowed, next distinct cohort blocked)
    eng = ClinicalQueryEngine(db_path, max_history=2)
    r1 = eng.query_cohort(CohortQuery(diagnosis={"snomed_code": "44054006"}))
    assert r1["allowed"] is True
    r2 = eng.query_cohort(CohortQuery(diagnosis={"snomed_code": "59621000"}))
    assert r2["allowed"] is False
    assert r2["status"] == "BLOCKED_HISTORY_CAPACITY"
    assert r2["patient_count"] is None

    # 2. Corrupted state file must fail closed (BLOCKED_STATE_ERROR), never reset history
    history_file = db_path.parent / f"{db_path.name}.query_history.json"
    history_file.write_text("{not valid json", encoding="utf-8")
    r3 = eng.query_cohort(CohortQuery(diagnosis={"snomed_code": "44054006"}))
    assert r3["allowed"] is False
    assert r3["status"] == "BLOCKED_STATE_ERROR"
    assert r3["patient_count"] is None


def test_concurrent_threads_and_processes_cannot_bypass_differencing_guard(tmp_path: Path) -> None:
    """Simultaneous threaded and multi-process differencing queries never disclose both cohorts."""
    data_dir = tmp_path / "conc_csv"
    tables = _make_base_dataset()
    for i in range(14, 26):
        val = "210.0" if i < 25 else "200.0"
        tables["observations"].append(
            [
                "2019-06-15T09:00:00Z", f"fixture-patient-{i:04d}", f"enc-c-{i}",
                "2093-3", "Total Cholesterol", val, "mg/dL", "numeric",
            ]
        )
    _materialize(data_dir, tables)

    # Part A: 12 concurrent threads hammering >200 (n=11) vs >=200 (n=12)
    db_thr = tmp_path / "conc_thr.duckdb"
    run_pipeline(data_dir, db_thr, enable_date_shift=True)
    eng = ClinicalQueryEngine(db_thr)
    q_gt = CohortQuery(lab=LabFilter(loinc_code="2093-3", operator=">", value=200))
    q_ge = CohortQuery(lab=LabFilter(loinc_code="2093-3", operator=">=", value=200))

    def _run_one(idx: int) -> tuple[str, bool]:
        q = q_gt if idx % 2 == 0 else q_ge
        res = eng.query_cohort(q, record_audit=False)
        return (">" if idx % 2 == 0 else ">=", res["allowed"])

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(_run_one, range(12)))

    allowed_ops = {op for op, ok in outcomes if ok}
    assert len(allowed_ops) == 1  # Strictly one of '>' or '>=' was allowed; never both!

    # Part B: 4 concurrent CLI subprocesses racing >200 vs >=200
    db_proc = tmp_path / "conc_proc.duckdb"
    run_pipeline(data_dir, db_proc, enable_date_shift=True)
    procs = [
        subprocess.Popen(
            [
                sys.executable, "-m", "clinical_platform", "query",
                "--db", str(db_proc), "--loinc", "2093-3",
                "--lab-op", (">" if i % 2 == 0 else ">="), "--lab-value", "200",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for i in range(4)
    ]
    proc_allowed_ops: set[str] = set()
    for i, p in enumerate(procs):
        out, _ = p.communicate(timeout=30)
        payload = json.loads(out)
        if payload["allowed"]:
            proc_allowed_ops.add(">" if i % 2 == 0 else ">=")
    assert len(proc_allowed_ops) == 1


def test_research_console_analytics_compare_privacy_audit_and_exports(tmp_path: Path) -> None:
    """Verify Overview, Privacy Center, Data Quality Center, Research Insights, Compare, and Exports."""
    data_dir = tmp_path / "console_csv"
    db_path = tmp_path / "console.duckdb"
    _materialize(data_dir, _make_base_dataset())
    run_pipeline(data_dir, db_path, enable_date_shift=True)
    client = TestClient(create_app(db_path))

    # 1. Overview
    ov = client.get("/api/v1/overview")
    assert ov.status_code == 200
    ov_j = ov.json()
    assert ov_j["kpis"]["patients_processed"] == 38
    assert ov_j["data_quality_score"]["overall_score"] == 100.0
    assert ov_j["research_question"]["answer"] == 12
    assert len(ov_j["example_questions"]) >= 3

    # 2. Data Quality Center
    dq = client.get("/api/v1/quality/center")
    assert dq.status_code == 200
    dq_j = dq.json()
    assert dq_j["data_quality_score"]["grade"] == "A"
    assert any(m["column"] == "DEATHDATE" for m in dq_j["missing_values"])
    assert any(u["loinc_code"] == "4548-4" for u in dq_j["canonical_lab_units"])

    # 3. Research Insights (k >= 10, no raw min/max, missing lab suppressed)
    ins = client.get("/api/v1/insights?lab_loinc=4548-4&top_n=10")
    assert ins.status_code == 200
    ins_j = ins.json()
    assert all(c["patient_count"] >= 10 for c in ins_j["condition_distribution"])
    assert all(m["patient_count"] >= 10 for m in ins_j["medication_distribution"])
    lab_dist = ins_j["lab_distribution"]
    assert lab_dist["allowed"] is True
    assert lab_dist["percentiles"] is not None
    assert "min" not in lab_dist["percentiles"] and "max" not in lab_dist["percentiles"]
    for b in lab_dist["bins"]:
        assert b["suppressed"] or b["patient_count"] == 0 or b["patient_count"] >= 10

    ins_small = client.get("/api/v1/insights?lab_loinc=99999-9")
    assert ins_small.status_code == 200
    assert ins_small.json()["lab_distribution"]["allowed"] is False

    # 4. Guarded Cohort Comparison & Privacy Center live blocked-query audit trail
    cmp_resp = client.post(
        "/api/v1/query/compare",
        json={
            "label_a": "Type 2 Diabetes",
            "cohort_a": {"diagnosis": {"snomed_code": "44054006"}},
            "label_b": "Unmatched Code",
            "cohort_b": {"diagnosis": {"snomed_code": "000000000"}},
        },
    )
    assert cmp_resp.status_code == 200
    cmp_j = cmp_resp.json()
    assert cmp_j["cohort_a"]["allowed"] is True and cmp_j["cohort_a"]["patient_count"] == 25
    assert cmp_j["cohort_b"]["allowed"] is False and cmp_j["cohort_b"]["status"] == "SUPPRESSED_SMALL_CELL"

    priv = client.get("/api/v1/privacy/center")
    assert priv.status_code == 200
    priv_j = priv.json()
    assert priv_j["deidentification"]["schema_check_passed"] is True
    assert priv_j["deidentification"]["regex_pattern_scan_passed"] is True
    assert priv_j["query_audit"]["blocked_count"] >= 1
    assert priv_j["query_audit"]["blocked_by_status"].get("SUPPRESSED_SMALL_CELL", 0) >= 1

    # 5. Safe aggregate exports (JSON + CSV, zero raw PII or patient IDs)
    exp_json = client.get("/api/v1/export/aggregate?format=json")
    assert exp_json.status_code == 200
    assert "FixtureFirst" not in exp_json.text and "PAT_" not in exp_json.text
    assert exp_json.json()["headline_research_question"]["answer"] == 12

    exp_csv = client.get("/api/v1/export/aggregate?format=csv")
    assert exp_csv.status_code == 200
    assert "text/csv" in exp_csv.headers["content-type"]
    assert "FixtureFirst" not in exp_csv.text and "PAT_" not in exp_csv.text
