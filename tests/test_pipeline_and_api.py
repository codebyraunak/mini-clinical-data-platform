"""End-to-end tests for ETL pipeline, FastAPI Query API, persisted global privacy firewall, and 7 synthetic break tests."""

import json
import subprocess
import sys
from pathlib import Path

import duckdb
from fastapi.testclient import TestClient

from clinical_platform.api import create_app
from clinical_platform.break_tests import (
    SYNTH_COMMON_DX,
    SYNTH_RARE_DX,
    _make_base_dataset,
    _materialize,
    run_break_tests,
)
from clinical_platform.pipeline import run_pipeline
from clinical_platform.query_engine import ClinicalQueryEngine


def test_break_tests_suite_all_seven_scenarios_pass() -> None:
    report = run_break_tests()
    assert report["all_passed"] is True
    assert report["passed_count"] == 7
    assert report["total_scenarios"] == 7


def test_stop_before_start_keeps_valid_start_nulls_stop_and_preserves_cohort(tmp_path: Path) -> None:
    """STOP_BEFORE_START keeps rows with valid START, nulls STOP, logs flag, and preserves cohort counts."""
    data_dir = tmp_path / "stop_before_start_csv"
    db_path = tmp_path / "stop_before_start.duckdb"
    tables = _make_base_dataset()

    # Invert STOP < START on patient 2's metformin row (qualifying cohort member!) and on patient 3's T2D condition
    for row in tables["medications"]:
        if row[2] == "fixture-patient-0002" and "Metformin" in row[6]:
            row[1] = "2018-11-01T08:00:00Z"
            break
    for row in tables["conditions"]:
        if row[2] == "fixture-patient-0003" and row[4] == "44054006":
            row[1] = "2016-06-01"
            break

    _materialize(data_dir, tables)
    rep = run_pipeline(data_dir, db_path, enable_date_shift=True)

    # Zero rows dropped; both rows kept with nulled STOP and logged as FLAGGED_KEPT
    assert rep.tables["medications"].rows_quarantined == 0
    assert rep.tables["medications"].rows_flagged == 1
    assert rep.tables["medications"].flagged_by_rule.get("STOP_BEFORE_START") == 1
    assert rep.tables["conditions"].rows_quarantined == 0
    assert rep.tables["conditions"].rows_flagged == 1
    assert rep.tables["conditions"].flagged_by_rule.get("STOP_BEFORE_START") == 1

    with duckdb.connect(str(db_path), read_only=True) as con:
        med_flagged = con.execute(
            "SELECT start_date, stop_date, quality_flag FROM medications WHERE quality_flag = 'STOP_BEFORE_START_NULLED'"
        ).fetchall()
        cond_flagged = con.execute(
            "SELECT start_date, stop_date, quality_flag FROM conditions WHERE quality_flag = 'STOP_BEFORE_START_NULLED'"
        ).fetchall()
        q_log = con.execute(
            "SELECT source_table, disposition, rule_code FROM quarantine_log ORDER BY source_table"
        ).fetchall()

    assert len(med_flagged) == 1 and med_flagged[0][0] is not None and med_flagged[0][1] is None
    assert len(cond_flagged) == 1 and cond_flagged[0][0] is not None and cond_flagged[0][1] is None
    assert q_log == [
        ("conditions", "FLAGGED_KEPT", "STOP_BEFORE_START"),
        ("medications", "FLAGGED_KEPT", "STOP_BEFORE_START"),
    ]

    # Headline cohort answer MUST remain 12 (valid metformin START & T2D diagnosis preserved)
    ans = ClinicalQueryEngine(db_path).answer_primary_research_question()
    assert ans["allowed"] is True
    assert ans["answer"] == 12


def test_earlier_queries_cannot_block_headline_research_question(tmp_path: Path) -> None:
    """Running similar or unrelated queries first must never cause the headline research question to be refused."""
    data_dir = tmp_path / "order_csv"
    db_path = tmp_path / "order.duckdb"
    _materialize(data_dir, _make_base_dataset())
    run_pipeline(data_dir, db_path, enable_date_shift=True)

    client = TestClient(create_app(db_path))

    # 1. Attempting an overlapping differencing query BEFORE calling /research-question is blocked immediately
    near_dup = client.post(
        "/api/v1/query/cohort",
        json={
            "diagnosis": {"snomed_code": "44054006"},
            "medication": {"generic_name": "metformin", "min_age_at_first_start": 18},
            "lab": {"loinc_code": "4548-4", "operator": ">=", "value": 5.7, "relative_to_first_medication": "after"},
        },
    )
    assert near_dup.status_code == 403
    assert near_dup.json()["status"] == "BLOCKED_DIFFERENCING_RISK"

    # 2. Running unrelated legitimate queries first succeeds
    dx_t2d = client.post("/api/v1/query/cohort", json={"diagnosis": {"snomed_code": "44054006"}})
    dx_htn = client.post("/api/v1/query/cohort", json={"diagnosis": {"snomed_code": "59621000"}})
    assert dx_t2d.status_code == 200 and dx_t2d.json()["patient_count"] == 25
    assert dx_htn.status_code == 200 and dx_htn.json()["patient_count"] == 13

    # 3. Headline research question still succeeds with the exact answer (12)
    rq = client.get("/api/v1/research-question")
    assert rq.status_code == 200
    assert rq.json()["allowed"] is True
    assert rq.json()["answer"] == 12


def test_query_history_persists_across_server_restart_and_cli_calls(tmp_path: Path) -> None:
    """Global query history survives server restarts and separate CLI invocations without storing PII."""
    data_dir = tmp_path / "persist_csv"
    tables = _make_base_dataset(n_patients=60, n_t2d=35)
    # Add an independent non-headline lab (LOINC 2093-3 Cholesterol) on 12 non-T2D patients (36..47):
    # 11 patients with value 210.0 (> 200), 1 patient with exact 200.0 (>= 200 differs by 1).
    for i in range(36, 48):
        val = "210.0" if i < 47 else "200.0"
        tables["observations"].append(
            [
                "2019-06-15T09:00:00Z", f"fixture-patient-{i:04d}", f"enc-chol-{i}",
                "2093-3", "Total Cholesterol", val, "mg/dL", "numeric",
            ]
        )
    _materialize(data_dir, tables)

    # Part A: Simulated FastAPI server restart
    db_srv = tmp_path / "persist_srv.duckdb"
    run_pipeline(data_dir, db_srv, enable_date_shift=True)

    client1 = TestClient(create_app(db_srv))
    q1 = client1.post(
        "/api/v1/query/cohort",
        json={"lab": {"loinc_code": "2093-3", "operator": ">", "value": 200}},
    )
    assert q1.status_code == 200
    assert q1.json()["patient_count"] == 11

    # Fresh app instance on the same DB simulates a full server restart
    client2 = TestClient(create_app(db_srv))
    q2 = client2.post(
        "/api/v1/query/cohort",
        json={"lab": {"loinc_code": "2093-3", "operator": ">=", "value": 200}},
    )
    assert q2.status_code == 403
    assert q2.json()["status"] == "BLOCKED_DIFFERENCING_RISK"
    assert q2.json()["patient_count"] is None

    # Verify persisted state file contains zero PII or patient IDs
    history_file = db_srv.parent / f"{db_srv.name}.query_history.json"
    assert history_file.is_file()
    history_text = history_file.read_text(encoding="utf-8")
    assert "fixture-patient-" not in history_text
    assert "PAT_" not in history_text

    # Part B: Separate CLI subprocess calls share the persisted history
    db_cli = tmp_path / "persist_cli.duckdb"
    run_pipeline(data_dir, db_cli, enable_date_shift=True)

    p1 = subprocess.run(
        [
            sys.executable, "-m", "clinical_platform", "query",
            "--db", str(db_cli), "--loinc", "2093-3", "--lab-op", ">", "--lab-value", "200",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert p1.returncode == 0
    assert json.loads(p1.stdout)["patient_count"] == 11

    p2 = subprocess.run(
        [
            sys.executable, "-m", "clinical_platform", "query",
            "--db", str(db_cli), "--loinc", "2093-3", "--lab-op", ">=", "--lab-value", "200",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert p2.returncode == 2
    p2_json = json.loads(p2.stdout)
    assert p2_json["allowed"] is False
    assert p2_json["status"] == "BLOCKED_DIFFERENCING_RISK"
    assert p2_json["patient_count"] is None

    # Research question still succeeds in a third CLI subprocess
    p3 = subprocess.run(
        [sys.executable, "-m", "clinical_platform", "query", "--db", str(db_cli), "--research-question"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert p3.returncode == 0
    assert json.loads(p3.stdout)["answer"] == 12


def test_fastapi_endpoints_and_global_privacy_firewall(tmp_path: Path) -> None:
    data_dir = tmp_path / "synthetic_csv"
    db_path = tmp_path / "test_clinical.duckdb"
    _materialize(data_dir, _make_base_dataset())
    rep = run_pipeline(data_dir, db_path, enable_date_shift=True)
    assert rep.date_shift_proof["invariance_verified"] is True
    assert rep.date_shift_proof["unshifted_headline_answer"] == 12
    assert rep.date_shift_proof["shifted_headline_answer"] == 12

    app = create_app(db_path)
    client = TestClient(app)

    # 1. Health, UI, and modular static assets
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["history_persisted"] is True
    ui = client.get("/")
    assert ui.status_code == 200
    assert "Mini Clinical Data Platform" in ui.text
    assert client.get("/static/styles.css").status_code == 200
    assert client.get("/static/app.js").status_code == 200

    # 2. Primary research question returns exact fixture count = 12 + date-shift proof
    rq = client.get("/api/v1/research-question")
    assert rq.status_code == 200
    assert rq.json()["answer"] == 12
    assert rq.json()["date_shift_proof"]["invariance_verified"] is True

    # 3. Bonuses summary endpoint reports both bonuses with zero real small-group leaks
    bon = client.get("/api/v1/bonuses/summary")
    assert bon.status_code == 200
    assert bon.json()["bonus_1_date_shifting"]["proof"]["invariance_verified"] is True
    assert bon.json()["bonus_2_privacy_firewall"]["history_persisted"] is True

    # 4. Audit summary contains zero raw PII
    audit = client.get("/api/v1/audit/summary")
    assert audit.status_code == 200
    assert audit.json()["privacy_audit"]["passed"] is True
    assert "FixtureFirst1" not in audit.text
    assert "999-00-0001" not in audit.text

    # 5. Catalog enforces k >= 10
    cat = client.get("/api/v1/catalog")
    assert cat.status_code == 200
    for item in cat.json()["diagnoses"]:
        assert item["patient_count"] >= 10

    # 6. Singling-out clinical query (< 10) returns HTTP 403 and count=None
    singling = client.post(
        "/api/v1/query/cohort",
        json={"diagnosis": {"snomed_code": SYNTH_RARE_DX}},
    )
    assert singling.status_code == 403
    assert singling.json()["status"] == "SUPPRESSED_SMALL_CELL"
    assert singling.json()["patient_count"] is None

    # 7. Complement disclosure attack (37 of 38) returns HTTP 403
    comp = client.post(
        "/api/v1/query/cohort",
        json={"diagnosis": {"snomed_code": SYNTH_COMMON_DX}},
    )
    assert comp.status_code == 403
    assert comp.json()["status"] == "BLOCKED_COMPLEMENT_DISCLOSURE"
    assert comp.json()["patient_count"] is None

    # 8. Global differencing attack cannot be bypassed by spoofing a new client header!
    diff_attempt = client.post(
        "/api/v1/query/cohort",
        headers={"X-Researcher-Session": "spoofed-attacker-session"},
        json={
            "diagnosis": {"snomed_code": "44054006"},
            "medication": {"generic_name": "metformin", "min_age_at_first_start": 18},
            "lab": {"loinc_code": "4548-4", "operator": ">=", "value": 5.7, "relative_to_first_medication": "after"},
        },
    )
    assert diff_attempt.status_code == 403
    assert diff_attempt.json()["status"] == "BLOCKED_DIFFERENCING_RISK"
    assert diff_attempt.json()["patient_count"] is None

    # 9. Confirm no reset-session or DP endpoints exist
    assert client.post("/api/v1/query/reset-session").status_code == 404
    assert client.get("/api/v1/query/budget").status_code == 404

    # 10. Live break-tests endpoint passes all 7 scenarios
    bt = client.post("/api/v1/break-tests/run")
    assert bt.status_code == 200
    assert bt.json()["all_passed"] is True
    assert bt.json()["passed_count"] == 7
