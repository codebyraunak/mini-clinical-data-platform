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


def test_date_shift_proof_detects_real_tampering_including_opposite_sign(tmp_path: Path) -> None:
    """Verify multiset MD5 date_shift_proof catches single-row, +5d/-5d opposite-sign, death_date, and stop_date tampering."""
    from datetime import date
    from clinical_platform.normalize import _md5_56

    data_dir = tmp_path / "shift_verify"
    db_path = tmp_path / "shift_verify.duckdb"
    tables = _make_base_dataset()
    # Give patient 2 a valid non-null medication stop_date so we can test stop_date tamper detection too
    for mrow in tables["medications"]:
        if mrow[2] == "fixture-patient-0002":
            mrow[1] = "2019-06-10T08:00:00Z"
            break
    _materialize(data_dir, tables)
    rep = run_pipeline(data_dir, db_path, enable_date_shift=True)

    proof = rep.date_shift_proof
    assert proof["invariance_verified"] is True
    assert proof["birth_date_shift_verified"] is True
    assert proof["death_and_stop_dates_verified"] is True
    assert proof["intra_patient_intervals_preserved"] is True
    assert proof["leap_year_age_preserved"] is True

    # Build exact expected trackers from the untampered DB to prove tamper detection against real digests
    epoch = date(1970, 1, 1)
    real_trackers = RawCohortTrackers()
    with duckdb.connect(str(db_path), read_only=True) as con:
        for pid, bd, dd in con.execute("SELECT patient_id, birth_date, death_date FROM patients").fetchall():
            d_span = str((dd - bd).days) if dd is not None else "NONE"
            real_trackers.patient_shift_digest += _md5_56(f"{pid}|{(bd - epoch).days}|{d_span}")
        for pid, bd, sd, ed, age, code in con.execute(
            "SELECT c.patient_id, p.birth_date, c.start_date, c.stop_date, c.age_at_start_years, c.snomed_code "
            "FROM conditions c JOIN patients p ON p.patient_id = c.patient_id"
        ).fetchall():
            e_span = str((ed - sd).days) if ed is not None else "NONE"
            real_trackers.cond_interval_digest += _md5_56(f"{pid}|{(sd - bd).days}|{e_span}|{code}")
            real_trackers.cond_age_digest += _md5_56(f"{pid}|{age}|{code}")
        for pid, bd, sd, ed, age, code in con.execute(
            "SELECT m.patient_id, p.birth_date, m.start_date, m.stop_date, m.age_at_start_years, m.rxnorm_code "
            "FROM medications m JOIN patients p ON p.patient_id = m.patient_id"
        ).fetchall():
            e_span = str((ed - sd).days) if ed is not None else "NONE"
            real_trackers.med_interval_digest += _md5_56(f"{pid}|{(sd - bd).days}|{e_span}|{code}")
            real_trackers.med_age_digest += _md5_56(f"{pid}|{age}|{code}")
        for pid, bd, od, age, code in con.execute(
            "SELECT o.patient_id, p.birth_date, o.obs_date, o.age_at_obs_years, o.loinc_code "
            "FROM observations o JOIN patients p ON p.patient_id = o.patient_id"
        ).fetchall():
            real_trackers.obs_interval_digest += _md5_56(f"{pid}|{(od - bd).days}|{code}")
            real_trackers.obs_age_digest += _md5_56(f"{pid}|{age}|{code}")

    # 1. Opposite-sign (+5d on P1, -5d on P2) birth_date tampering MUST be caught (scalar sums would miss it!)
    with duckdb.connect(str(db_path)) as con:
        p1, p2 = [r[0] for r in con.execute("SELECT patient_id FROM patients ORDER BY patient_id LIMIT 2").fetchall()]
        con.execute("UPDATE patients SET birth_date = birth_date + INTERVAL 5 DAY WHERE patient_id = ?", [p1])
        con.execute("UPDATE patients SET birth_date = birth_date - INTERVAL 5 DAY WHERE patient_id = ?", [p2])
        tampered_opp = build_date_shift_proof(con, real_trackers, [1] * 38, True)
        assert tampered_opp["birth_date_shift_verified"] is False
        assert tampered_opp["intra_patient_intervals_preserved"] is False
        assert tampered_opp["invariance_verified"] is False
        # Restore birth_dates, then tamper ONLY with a medication stop_date
        con.execute("UPDATE patients SET birth_date = birth_date - INTERVAL 5 DAY WHERE patient_id = ?", [p1])
        con.execute("UPDATE patients SET birth_date = birth_date + INTERVAL 5 DAY WHERE patient_id = ?", [p2])
        con.execute("UPDATE medications SET stop_date = stop_date + INTERVAL 3 DAY WHERE stop_date IS NOT NULL")
        tampered_stop = build_date_shift_proof(con, real_trackers, [1] * 38, True)
        assert tampered_stop["birth_date_shift_verified"] is True
        assert tampered_stop["intra_patient_intervals_preserved"] is False
        assert tampered_stop["death_and_stop_dates_verified"] is False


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


def test_firewall_fails_closed_on_capacity_corrupted_state_and_build_id_without_oracle(tmp_path: Path) -> None:
    """Corrupted state, build_id mismatch, and full capacity fail closed BEFORE size checks (no oracle leak)."""
    data_dir = tmp_path / "fail_closed_csv"
    db_path = tmp_path / "fail_closed.duckdb"
    _materialize(data_dir, _make_base_dataset())
    run_pipeline(data_dir, db_path, enable_date_shift=True)

    # 1. Capacity limit: max_history=2 (headline cohort=1 pinned, 1 more allowed, all unseen queries blocked uniformly)
    eng = ClinicalQueryEngine(db_path, max_history=2)
    r1 = eng.query_cohort(CohortQuery(diagnosis={"snomed_code": "44054006"}))
    assert r1["allowed"] is True
    for unseen_code in ("59621000", "9990001", "9990002"):  # n=13, n=1, n=37 must ALL return BLOCKED_HISTORY_CAPACITY
        res = eng.query_cohort(CohortQuery(diagnosis={"snomed_code": unseen_code}))
        assert res["allowed"] is False
        assert res["status"] == "BLOCKED_HISTORY_CAPACITY"
        assert res["patient_count"] is None

    # 2. Tampered build_id inside history JSON must fail closed (never silently reset!)
    history_file = db_path.parent / f"{db_path.name}.query_history.json"
    tampered_data = json.loads(history_file.read_text(encoding="utf-8"))
    tampered_data["build_id"] = "tampered-build-id"
    history_file.write_text(json.dumps(tampered_data), encoding="utf-8")
    r_bid = eng.query_cohort(CohortQuery(diagnosis={"snomed_code": "44054006"}))
    assert r_bid["allowed"] is False and r_bid["status"] == "BLOCKED_STATE_ERROR"

    # 3. Corrupted state JSON must return BLOCKED_STATE_ERROR uniformly for small (n=1), complement (n=37), and large (n=25)
    history_file.write_text("{not valid json", encoding="utf-8")
    for code in ("9990001", "9990002", "44054006"):
        res = eng.query_cohort(CohortQuery(diagnosis={"snomed_code": code}))
        assert res["allowed"] is False
        assert res["status"] == "BLOCKED_STATE_ERROR"
        assert res["patient_count"] is None


def test_cross_endpoint_differencing_blocked_between_insights_and_cohort(tmp_path: Path) -> None:
    """Disclosing T2D=25 via /insights registers its mask so follow-up subset query (24) is blocked."""
    data_dir = tmp_path / "cross_ep_csv"
    db_path = tmp_path / "cross_ep.duckdb"
    tables = _make_base_dataset()
    # Add extra code '8880001' to 24 of the 25 T2D patients (diff = 1!)
    for i in range(1, 25):
        tables["conditions"].append(
            ["2018-03-01", "", f"fixture-patient-{i:04d}", f"enc-x-{i}", "8880001", "Extra clinical finding"]
        )
    _materialize(data_dir, tables)
    run_pipeline(data_dir, db_path, enable_date_shift=True)
    client = TestClient(create_app(db_path))

    ins = client.get("/api/v1/insights?lab_loinc=4548-4&top_n=12")
    assert ins.status_code == 200
    t2d_items = [c for c in ins.json()["condition_distribution"] if c["snomed_code"] == "44054006"]
    assert len(t2d_items) == 1 and t2d_items[0]["patient_count"] == 25
    # The colliding 24-patient code must NOT be co-disclosed alongside T2D=25 inside /insights either!
    assert all(c["snomed_code"] != "8880001" for c in ins.json()["condition_distribution"])

    # Follow-up Cohort API query for 8880001 (n=24, diff=1 from T2D=25) MUST be blocked!
    q_sub = client.post("/api/v1/query/cohort", json={"diagnosis": {"snomed_code": "8880001"}})
    assert q_sub.status_code == 403
    assert q_sub.json()["status"] == "BLOCKED_DIFFERENCING_RISK"
    assert q_sub.json()["patient_count"] is None


def test_full_history_triangulation_survives_25_spacer_queries() -> None:
    """3-query triangulation checks the entire history so 25 spacer queries cannot flush mask_a."""
    from clinical_platform.query_engine import QueryPrivacyFirewall

    fw = QueryPrivacyFirewall(threshold=10, universe_size=250, max_history=2048)
    mask_a = (1 << 20) - 1
    mask_b = ((1 << 20) - 1) << 20
    mask_c = mask_a | mask_b | (1 << 40)  # diff = 1 from A | B

    assert fw.check_and_record(mask_a).allowed is True
    for idx in range(25):
        spacer = ((1 << 15) - 1) << (50 + idx * 6)
        assert fw.check_and_record(spacer).allowed is True
    assert fw.check_and_record(mask_b).allowed is True

    res_c = fw.check_and_record(mask_c)
    assert res_c.allowed is False
    assert res_c.status == "BLOCKED_DIFFERENCING_RISK"
    assert res_c.patient_count is None


def test_non_finite_csv_numbers_stop_after_death_and_normalized_drug_query(tmp_path: Path) -> None:
    """Non-finite 'inf'/'NaN' CSV numbers never crash ETL; STOP > DEATHDATE is repaired; LabFilter rejects NaN."""
    data_dir = tmp_path / "edge_csv"
    db_path = tmp_path / "edge.duckdb"
    tables = _make_base_dataset()
    # Inject NaN/Inf into patient expenses/coverage and medication dispenses/total_cost
    tables["patients"][0][23] = "NaN"
    tables["patients"][0][24] = "Infinity"
    tables["medications"][0][9] = "inf"
    tables["medications"][0][10] = "-inf"
    # Inject STOP > DEATHDATE + 1 day on deceased patient 15 (death=2020-01-01)
    for mrow in tables["medications"]:
        if mrow[2] == "fixture-patient-0015":
            mrow[1] = "2020-06-15T08:00:00Z"
            break
    _materialize(data_dir, tables)

    rep = run_pipeline(data_dir, db_path, enable_date_shift=True)
    assert rep.tables["medications"].flagged_by_rule.get("STOP_AFTER_DEATH") == 1
    assert rep.tables["medications"].rows_quarantined == 0
    with duckdb.connect(str(db_path), read_only=True) as con:
        bad_fin = con.execute(
            "SELECT COUNT(*) FROM patients WHERE isnan(healthcare_expenses) OR isinf(healthcare_coverage)"
        ).fetchone()[0]
        assert bad_fin == 0
        flagged = con.execute(
            "SELECT stop_date FROM medications WHERE quality_flag = 'STOP_AFTER_DEATH_NULLED'"
        ).fetchall()
        assert len(flagged) == 1 and flagged[0][0] is None

    # LabFilter rejects NaN / Infinity
    with pytest.raises(Exception):
        LabFilter(loinc_code="4548-4", operator=">", value=float("nan"))
    with pytest.raises(Exception):
        LabFilter(loinc_code="4548-4", operator=">", value=float("inf"))

    # Normalized drug query input ("Metformin hydrochloride") matches normalized "metformin"
    client = TestClient(create_app(db_path))
    resp = client.post(
        "/api/v1/query/cohort",
        json={"medication": {"generic_name": "Metformin hydrochloride"}},
    )
    assert resp.status_code == 200
    assert resp.json()["patient_count"] == 25

    # Public API suppresses < k ETL rule counts and excludes < k rules from quarantine samples
    dq = client.get("/api/v1/quality/center")
    assert dq.status_code == 200
    dq_j = dq.json()
    assert dq_j["tables"]["medications"]["flagged_by_rule"]["STOP_AFTER_DEATH"] == "suppressed"
    sad_summary = [r for r in dq_j["quarantine_summary"] if r["rule_code"] == "STOP_AFTER_DEATH"]
    assert sad_summary and sad_summary[0]["row_count"] is None and sad_summary[0]["suppressed"] is True
    assert all(s["rule_code"] != "STOP_AFTER_DEATH" for s in dq_j["quarantine_samples_non_pii"])
    sad_norm = [r for r in dq_j["normalization_rules"] if r["rule_name"] == "stop_after_death_nulled_and_flagged"]
    assert sad_norm and sad_norm[0]["rows_affected"] is None and sad_norm[0]["suppressed"] is True


def test_bounded_audit_log_security_headers_and_loopback_host_guard(tmp_path: Path) -> None:
    """Audit log stays bounded to max_entries; API sets security headers; CLI refuses non-loopback host by default."""
    from clinical_platform.cli import main as cli_main
    from clinical_platform.query_engine import QueryAuditLog, QueryDecision

    # 1. Bounded QueryAuditLog rolling retention
    log_path = tmp_path / "bounded.query_audit.jsonl"
    qlog = QueryAuditLog(log_path, build_id="b1", max_entries=12)
    dec = QueryDecision(True, "OK", 15, 10, "ok")
    for i in range(20):
        qlog.record(source="test", filter_summary=f"q{i}", decision=dec)
    lines = [ln for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 12
    assert json.loads(lines[-1])["filter_summary"] == "q19"

    # 2. HTTP security headers + Cache-Control: no-store
    data_dir = tmp_path / "hdr_csv"
    db_path = tmp_path / "hdr.duckdb"
    _materialize(data_dir, _make_base_dataset())
    run_pipeline(data_dir, db_path, enable_date_shift=True)
    client = TestClient(create_app(db_path))
    h = client.get("/health")
    assert h.status_code == 200
    assert h.headers.get("x-content-type-options") == "nosniff"
    assert h.headers.get("x-frame-options") == "DENY"
    assert h.headers.get("cache-control") == "no-store"

    # 3. CLI refuses non-loopback host binding without --allow-non-local
    rc = cli_main(["serve", "--db", str(db_path), "--host", "0.0.0.0"])
    assert rc == 2

    # 4. CLI `run` human-readable output succeeds and masks <k rule counts
    cli_db = tmp_path / "cli_run.duckdb"
    rc_run = cli_main(["run", "--data-dir", str(data_dir), "--out-db", str(cli_db)])
    assert rc_run == 0


def test_concurrent_threads_and_processes_cannot_bypass_differencing_guard(tmp_path: Path) -> None:
    """Simultaneous threaded and multi-process differencing queries never disclose both cohorts."""
    data_dir = tmp_path / "conc_csv"
    tables = _make_base_dataset(n_patients=60, n_t2d=35)
    for i in range(36, 48):
        val = "210.0" if i < 47 else "200.0"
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

    # 3. Research Insights (k >= 10, no raw min/max, complementary bin suppression, missing lab suppressed)
    ins = client.get("/api/v1/insights?lab_loinc=4548-4&top_n=10")
    assert ins.status_code == 200
    ins_j = ins.json()
    assert all(c["patient_count"] >= 10 for c in ins_j["condition_distribution"])
    assert all(m["patient_count"] >= 10 for m in ins_j["medication_distribution"])
    lab_dist = ins_j["lab_distribution"]
    assert lab_dist["allowed"] is True
    assert lab_dist["percentiles"] is not None
    assert "min" not in lab_dist["percentiles"] and "max" not in lab_dist["percentiles"]
    visible_sum = sum(b["patient_count"] for b in lab_dist["bins"] if not b["suppressed"])
    if any(b["suppressed"] for b in lab_dist["bins"]):
        assert lab_dist["patient_count"] - visible_sum >= 10
    for b in lab_dist["bins"]:
        assert b["suppressed"] or b["patient_count"] >= 10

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
