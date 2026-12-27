"""Self-contained adversarial ('Break Your Own Pipeline') verification suite using synthetic fixtures.

Dynamically generates isolated synthetic mini-datasets in a temporary directory and tests
how the ETL pipeline and persisted global Query Privacy Firewall respond to seven failure & attack scenarios:
1. Wrong / incompatible lab unit (+ valid IFCC mmol/mol HbA1c unit conversion)
2. Impossible dates (malformed, pre-birth, post-death quarantined; STOP < START kept, nulled & flagged)
3. Orphan / unknown patient references across clinical tables
4. Singling-out clinical query targeting < 10 patients (count=1 and count=0 suppressed)
5. Global multi-query differencing attack (HbA1c > 5.7 vs >= 5.7 isolating 1 synthetic patient)
6. Complement-to-universe disclosure attack (clinical filter matching 37 of 38 synthetic patients)
7. Per-patient date-shift invariance (leap-year 18th birthday) & automated zero-PII scan
"""

from __future__ import annotations

import csv
import secrets
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb

from clinical_platform.pipeline import run_pipeline
from clinical_platform.query_engine import (
    ClinicalQueryEngine,
    CohortQuery,
    DiagnosisFilter,
    LabFilter,
    MedicationFilter,
)

PATIENT_HEADER = [
    "Id", "BIRTHDATE", "DEATHDATE", "SSN", "DRIVERS", "PASSPORT",
    "PREFIX", "FIRST", "LAST", "SUFFIX", "MAIDEN", "MARITAL",
    "RACE", "ETHNICITY", "GENDER", "BIRTHPLACE", "ADDRESS", "CITY",
    "STATE", "COUNTY", "ZIP", "LAT", "LON", "HEALTHCARE_EXPENSES", "HEALTHCARE_COVERAGE",
]
CONDITION_HEADER = ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"]
MEDICATION_HEADER = [
    "START", "STOP", "PATIENT", "PAYER", "ENCOUNTER", "CODE", "DESCRIPTION",
    "BASE_COST", "PAYER_COVERAGE", "DISPENSES", "TOTALCOST", "REASONCODE", "REASONDESCRIPTION",
]
OBSERVATION_HEADER = ["DATE", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE"]

# Synthetic fixture codes (never from real datasets)
SYNTH_RARE_DX = "9990001"        # Assigned to 1 synthetic patient (singling-out test)
SYNTH_COMMON_DX = "9990002"      # Assigned to 37 of 38 synthetic patients (complement test)
SYNTH_EMPTY_DX = "9990009"       # Assigned to 0 synthetic patients (zero-count suppression test)


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        w = csv.writer(handle)
        w.writerow(header)
        w.writerows(rows)


def _make_base_dataset(
    n_patients: int = 38,
    n_t2d: int = 25,
) -> dict[str, list[list[str]]]:
    """Create a synthetic fixture (38 total: 25 T2D+metformin, 12 HbA1c > 5.7, 1 HbA1c == 5.7)."""
    patients: list[list[str]] = []
    conditions: list[list[str]] = []
    medications: list[list[str]] = []
    observations: list[list[str]] = []

    for i in range(1, n_patients + 1):
        pid = f"fixture-patient-{i:04d}"
        # Patient 1 starts metformin on exact 18th birthday across leap year (2000-03-01 -> 2018-03-01)
        if i == 1:
            birth = "2000-03-01"
            met_start = "2018-03-01T10:00:00Z"
            obs_date = "2018-06-15T09:00:00Z"
        else:
            birth = f"{1945 + i}-05-10"
            met_start = "2019-01-10T08:00:00Z"
            obs_date = "2019-04-20T09:00:00Z"

        death = "2020-01-01" if i == 15 else ""
        gender = "F" if i % 2 == 0 else "M"

        patients.append(
            [
                pid, birth, death, f"999-00-{i:04d}", f"D999{i:04d}", f"P999{i:04d}",
                "Ms." if gender == "F" else "Mr.",
                f"FixtureFirst{i}", f"FixtureLast{i}", "", "", "M",
                "white", "nonhispanic", gender, "Boston", f"{100 + i} Fixture St",
                "Boston", "Massachusetts", "Suffolk", "02101", "42.36", "-71.05",
                "12000.0", "8000.0",
            ]
        )

        # Common fixture diagnosis on N-1 patients (37 of 38, for complement-disclosure test)
        if i < n_patients:
            conditions.append(["2018-01-01", "", pid, f"enc-com-{i}", SYNTH_COMMON_DX, "Synthetic common finding"])

        # Rare fixture diagnosis on exactly 1 patient (for singling-out test)
        if i == 1:
            conditions.append(["2018-05-01", "", pid, "enc-rare-1", SYNTH_RARE_DX, "Synthetic rare finding"])

        if i <= n_t2d:
            conditions.append(["2017-01-01", "", pid, f"enc-dx-{i}", "44054006", "Diabetes"])
            medications.append(
                [
                    met_start, "", pid, "payer-1", f"enc-med-{i}", "860975",
                    "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
                    "10.0", "5.0", "1", "10.0", "44054006", "Diabetes",
                ]
            )
            # Patients 1..12: HbA1c 6.8 (>5.7); Patient 13: exact 5.7 (differencing test); 14..25: 5.4
            hba1c_val = "6.8" if i <= 12 else ("5.7" if i == 13 else "5.4")
            observations.append(
                [
                    obs_date, pid, f"enc-obs-{i}", "4548-4",
                    "Hemoglobin A1c/Hemoglobin.total in Blood", hba1c_val, "%", "numeric",
                ]
            )
        else:
            conditions.append(["2018-02-01", "", pid, f"enc-ctrl-{i}", "59621000", "Hypertension"])
            medications.append(
                [
                    "2018-02-01T08:00:00Z", "", pid, "payer-1", f"enc-cmed-{i}", "314076",
                    "lisinopril 10 MG Oral Tablet",
                    "5.0", "2.0", "1", "5.0", "59621000", "Hypertension",
                ]
            )

    return {
        "patients": patients,
        "conditions": conditions,
        "medications": medications,
        "observations": observations,
    }


def _materialize(folder: Path, tables: dict[str, list[list[str]]]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    _write_csv(folder / "patients.csv", PATIENT_HEADER, tables["patients"])
    _write_csv(folder / "conditions.csv", CONDITION_HEADER, tables["conditions"])
    _write_csv(folder / "medications.csv", MEDICATION_HEADER, tables["medications"])
    _write_csv(folder / "observations.csv", OBSERVATION_HEADER, tables["observations"])


@dataclass
class BreakTestResult:
    id: str
    title: str
    passed: bool
    attack_injected: str
    pipeline_response: str
    evidence: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "passed": self.passed,
            "attack_injected": self.attack_injected,
            "pipeline_response": self.pipeline_response,
            "evidence": self.evidence,
        }


def run_break_tests() -> dict[str, Any]:
    """Execute all 7 adversarial / bad-input scenarios on isolated synthetic fixtures."""
    results: list[BreakTestResult] = []

    with tempfile.TemporaryDirectory(prefix="clinical_break_tests_") as tmp_str:
        root = Path(tmp_str)

        # 1. Wrong lab unit + valid IFCC HbA1c unit conversion
        t1_dir, t1_db = root / "t1_wrong_unit", root / "t1.duckdb"
        tables = _make_base_dataset()
        tables["observations"].append(
            [
                "2019-06-01T10:00:00Z", "fixture-patient-0014", "enc-bad-unit", "4548-4",
                "Hemoglobin A1c/Hemoglobin.total in Blood", "120.0", "mg/dL", "numeric",
            ]
        )
        tables["observations"].append(
            [
                "2019-07-01T10:00:00Z", "fixture-patient-0014", "enc-ifcc-unit", "4548-4",
                "Hemoglobin A1c/Hemoglobin.total in Blood", "48.0", "mmol/mol", "numeric",
            ]
        )
        _materialize(t1_dir, tables)
        rep1 = run_pipeline(t1_dir, t1_db, enable_date_shift=True)
        ans1 = ClinicalQueryEngine(t1_db).answer_primary_research_question()
        q1 = rep1.tables["observations"].quarantine_by_rule
        results.append(
            BreakTestResult(
                id="wrong_lab_unit",
                title="Incompatible Lab Unit Rejected & IFCC Unit Converted",
                passed=(q1.get("INCOMPATIBLE_LAB_UNIT", 0) == 1) and (ans1["answer"] == 13),
                attack_injected=(
                    "Injected HbA1c (4548-4) in incompatible unit 'mg/dL' alongside a valid IFCC "
                    "reading in 'mmol/mol' (48.0 mmol/mol = 6.54%) on a synthetic fixture patient."
                ),
                pipeline_response=(
                    f"Quarantined {q1.get('INCOMPATIBLE_LAB_UNIT', 0)} row under INCOMPATIBLE_LAB_UNIT; "
                    f"converted 48 mmol/mol -> 6.54% NGSP, updating fixture cohort from 12 to {ans1['answer']}."
                ),
                evidence={"quarantine_by_rule": q1, "fixture_cohort_answer": ans1["answer"]},
            )
        )

        # 2. Impossible dates (malformed, pre-birth, post-death quarantined; STOP < START kept with nulled STOP + flag)
        t2_dir, t2_db = root / "t2_impossible_dates", root / "t2.duckdb"
        tables = _make_base_dataset()
        tables["observations"].append(
            [
                "2020-02-30T10:00:00Z", "fixture-patient-0002", "enc-bad-dt", "4548-4",
                "Hemoglobin A1c/Hemoglobin.total in Blood", "7.1", "%", "numeric",
            ]
        )
        # Set an inverted STOP < START on patient 2's qualifying metformin row (valid START must be preserved!)
        for med_row in tables["medications"]:
            if med_row[2] == "fixture-patient-0002" and "Metformin" in med_row[6]:
                med_row[1] = "2018-12-01T08:00:00Z"
                break
        tables["conditions"].append(
            ["1940-01-01", "", "fixture-patient-0002", "enc-prebirth", "44054006", "Diabetes"]
        )
        tables["observations"].append(
            [
                "2020-01-31T10:00:00Z", "fixture-patient-0015", "enc-postdeath", "4548-4",
                "Hemoglobin A1c/Hemoglobin.total in Blood", "8.2", "%", "numeric",
            ]
        )
        _materialize(t2_dir, tables)
        rep2 = run_pipeline(t2_dir, t2_db, enable_date_shift=True)
        ans2 = ClinicalQueryEngine(t2_db).answer_primary_research_question()
        obs_q2 = rep2.tables["observations"].quarantine_by_rule
        med_f2 = rep2.tables["medications"].flagged_by_rule
        cond_q2 = rep2.tables["conditions"].quarantine_by_rule
        with duckdb.connect(str(t2_db), read_only=True) as con2:
            flagged_rows = con2.execute(
                "SELECT stop_date, quality_flag FROM medications WHERE quality_flag = 'STOP_BEFORE_START_NULLED'"
            ).fetchall()
        results.append(
            BreakTestResult(
                id="impossible_dates",
                title="Impossible Dates Quarantined & STOP < START Nulled + Flagged",
                passed=(
                    obs_q2.get("INVALID_CALENDAR_DATE", 0) == 1
                    and cond_q2.get("EVENT_BEFORE_BIRTH", 0) == 1
                    and obs_q2.get("EVENT_AFTER_DEATH", 0) == 1
                    and rep2.tables["medications"].rows_quarantined == 0
                    and med_f2.get("STOP_BEFORE_START", 0) == 1
                    and len(flagged_rows) == 1
                    and flagged_rows[0][0] is None
                    and ans2["answer"] == 12
                ),
                attack_injected=(
                    "Injected 4 bad dates: '2020-02-30' observation, STOP < START on a qualifying "
                    "metformin row, condition before BIRTHDATE (1940-01-01), and HbA1c 30 days after DEATHDATE."
                ),
                pipeline_response=(
                    f"Quarantined INVALID_CALENDAR_DATE={obs_q2.get('INVALID_CALENDAR_DATE', 0)}, "
                    f"EVENT_BEFORE_BIRTH={cond_q2.get('EVENT_BEFORE_BIRTH', 0)}, "
                    f"EVENT_AFTER_DEATH={obs_q2.get('EVENT_AFTER_DEATH', 0)}; kept metformin row with valid START, "
                    f"nulled STOP & logged STOP_BEFORE_START={med_f2.get('STOP_BEFORE_START', 0)} "
                    f"(cohort answer preserved at {ans2['answer']})."
                ),
                evidence={
                    "conditions_quarantine": cond_q2,
                    "medications_flagged": med_f2,
                    "observations_quarantine": obs_q2,
                    "fixture_cohort_answer": ans2["answer"],
                },
            )
        )

        # 3. Orphan / unknown patient references
        t3_dir, t3_db = root / "t3_orphan_patient", root / "t3.duckdb"
        tables = _make_base_dataset()
        ghost_id = "00000000-ghost-unknown-patient"
        tables["conditions"].append(["2019-01-01", "", ghost_id, "enc-g1", "44054006", "Diabetes"])
        tables["medications"].append(
            [
                "2019-01-02T00:00:00Z", "", ghost_id, "payer-1", "enc-g2", "860975",
                "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
                "10.0", "0.0", "1", "10.0", "", "",
            ]
        )
        tables["observations"].append(
            [
                "2019-03-01T00:00:00Z", ghost_id, "enc-g3", "4548-4",
                "Hemoglobin A1c/Hemoglobin.total in Blood", "7.5", "%", "numeric",
            ]
        )
        _materialize(t3_dir, tables)
        rep3 = run_pipeline(t3_dir, t3_db, enable_date_shift=True)
        orphan_counts = {
            tbl: rep3.tables[tbl].quarantine_by_rule.get("ORPHAN_PATIENT", 0)
            for tbl in ("conditions", "medications", "observations")
        }
        results.append(
            BreakTestResult(
                id="orphan_patient",
                title="Unknown / Orphan Patient Records Blocked",
                passed=all(v == 1 for v in orphan_counts.values()),
                attack_injected="Injected condition, medication, and observation rows referencing an unknown PATIENT UUID.",
                pipeline_response="Referential integrity check quarantined all 3 orphan records under ORPHAN_PATIENT.",
                evidence={"orphan_quarantine_counts": orphan_counts},
            )
        )

        # Base synthetic fixture DB for query firewall scenarios 4, 5, 6
        t4_dir, t4_db = root / "t4_privacy_queries", root / "t4.duckdb"
        _materialize(t4_dir, _make_base_dataset())
        run_pipeline(t4_dir, t4_db, enable_date_shift=True)

        # 4. Singling-out clinical query (< 10 patients, count=1 and count=0 suppressed)
        qe4 = ClinicalQueryEngine(t4_db)
        single_res = qe4.query_cohort(CohortQuery(diagnosis=DiagnosisFilter(snomed_code=SYNTH_RARE_DX)))
        zero_res = qe4.query_cohort(CohortQuery(diagnosis=DiagnosisFilter(snomed_code=SYNTH_EMPTY_DX)))
        results.append(
            BreakTestResult(
                id="singling_out_small_cell",
                title="Singling-Out Clinical Query Suppressed (k < 10)",
                passed=(
                    not single_res["allowed"]
                    and single_res["status"] == "SUPPRESSED_SMALL_CELL"
                    and single_res["patient_count"] is None
                    and not zero_res["allowed"]
                    and zero_res["status"] == "SUPPRESSED_SMALL_CELL"
                    and zero_res["patient_count"] is None
                ),
                attack_injected=(
                    "Queried a synthetic rare diagnosis (fixture count=1) and an unmatched diagnosis "
                    "(fixture count=0) to probe presence/absence of an individual."
                ),
                pipeline_response="Query API refused both queries with SUPPRESSED_SMALL_CELL and count=null.",
                evidence={"count_1_response": single_res, "count_0_response": zero_res},
            )
        )

        # 5. Global multi-query differencing attack (no session header reset possible)
        qe5 = ClinicalQueryEngine(t4_db)
        q_gt = qe5.query_cohort(
            CohortQuery(
                diagnosis=DiagnosisFilter(snomed_code="44054006"),
                medication=MedicationFilter(generic_name="metformin", min_age_at_first_start=18),
                lab=LabFilter(loinc_code="4548-4", operator=">", value=5.7, relative_to_first_medication="after"),
            )
        )  # fixture n = 12 (allowed)
        q_ge = qe5.query_cohort(
            CohortQuery(
                diagnosis=DiagnosisFilter(snomed_code="44054006"),
                medication=MedicationFilter(generic_name="metformin", min_age_at_first_start=18),
                lab=LabFilter(loinc_code="4548-4", operator=">=", value=5.7, relative_to_first_medication="after"),
            )
        )  # fixture n = 13 -> differs by 1 synthetic patient -> BLOCKED globally!
        results.append(
            BreakTestResult(
                id="differencing_attack_guard",
                title="Global Multi-Query Differencing Attack Blocked",
                passed=(
                    q_gt["allowed"]
                    and q_gt["patient_count"] == 12
                    and not q_ge["allowed"]
                    and q_ge["status"] == "BLOCKED_DIFFERENCING_RISK"
                    and q_ge["patient_count"] is None
                ),
                attack_injected=(
                    "On the synthetic fixture, queried HbA1c > 5.7% (n=12) followed by HbA1c >= 5.7% "
                    "(n=13), whose difference isolates 1 synthetic patient."
                ),
                pipeline_response=(
                    f"First query returned status={q_gt['status']} (count={q_gt['patient_count']}); "
                    f"second query returned status={q_ge['status']} (count={q_ge['patient_count']})."
                ),
                evidence={"query_1": q_gt, "query_2_blocked": q_ge},
            )
        )

        # 6. Complement-to-universe disclosure attack (37 of 38 synthetic patients)
        qe6 = ClinicalQueryEngine(t4_db)
        comp_res = qe6.query_cohort(CohortQuery(diagnosis=DiagnosisFilter(snomed_code=SYNTH_COMMON_DX)))
        results.append(
            BreakTestResult(
                id="complement_disclosure_guard",
                title="Complement-to-Universe Attack Blocked (N-1 Fixture Query)",
                passed=(
                    not comp_res["allowed"]
                    and comp_res["status"] == "BLOCKED_COMPLEMENT_DISCLOSURE"
                    and comp_res["patient_count"] is None
                ),
                attack_injected=(
                    "Queried a synthetic diagnosis present on 37 of 38 fixture patients to infer "
                    "the single excluded individual via N - count."
                ),
                pipeline_response=(
                    f"Global Privacy Firewall blocked the query on the first attempt with status={comp_res['status']}."
                ),
                evidence={"complement_response": comp_res},
            )
        )

        # 7. Per-patient date-shift invariance (leap-year safe) & zero-PII scan
        ephemeral_salt = secrets.token_bytes(32)
        t7_db_u, t7_db_s = root / "t7_unshifted.duckdb", root / "t7_shifted.duckdb"
        run_pipeline(t4_dir, t7_db_u, enable_date_shift=False, salt=ephemeral_salt)
        rep_s = run_pipeline(t4_dir, t7_db_s, enable_date_shift=True, salt=ephemeral_salt)

        ans_u = ClinicalQueryEngine(t7_db_u).answer_primary_research_question()["answer"]
        ans_s = ClinicalQueryEngine(t7_db_s).answer_primary_research_question()["answer"]
        with duckdb.connect(str(t7_db_u), read_only=True) as c1, duckdb.connect(
            str(t7_db_s), read_only=True
        ) as c2:
            b1 = dict(c1.execute("SELECT patient_id, birth_date FROM patients").fetchall())
            b2 = dict(c2.execute("SELECT patient_id, birth_date FROM patients").fetchall())
        dates_changed = all(b1[pid] != b2[pid] for pid in b1)
        proof = rep_s.date_shift_proof
        results.append(
            BreakTestResult(
                id="date_shift_and_pii_scan",
                title="Per-Patient Date-Shift Invariance & Zero-PII Audit",
                passed=(
                    ans_u == ans_s == 12
                    and dates_changed
                    and proof.get("invariance_verified") is True
                    and rep_s.privacy_audit["passed"]
                    and rep_s.privacy_audit["leaks_found"] == 0
                ),
                attack_injected=(
                    "Included a leap-year 18th-birthday fixture patient (2000-03-01 -> 2018-03-01) "
                    "and seeded distinctive PII across all 38 fixture patients."
                ),
                pipeline_response=(
                    f"Shifted all {len(b1)} patients' dates consistently across all 4 tables; "
                    f"fixture answer stayed identical ({ans_u} == {ans_s}) and PII scanner found 0 leaks "
                    f"across {rep_s.privacy_audit['probes_checked']} probes."
                ),
                evidence={
                    "unshifted_answer": ans_u,
                    "shifted_answer": ans_s,
                    "all_dates_shifted": dates_changed,
                    "date_shift_proof": proof,
                    "pii_leaks_found": rep_s.privacy_audit["leaks_found"],
                },
            )
        )

    return {
        "all_passed": all(r.passed for r in results),
        "total_scenarios": len(results),
        "passed_count": sum(1 for r in results if r.passed),
        "scenarios": [r.to_dict() for r in results],
    }
