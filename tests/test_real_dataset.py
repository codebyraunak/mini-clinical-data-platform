"""Integration test against the real MITRE Coherent CSV dataset (skips cleanly if not present)."""

import secrets
from pathlib import Path

import pytest

from clinical_platform.pipeline import run_pipeline
from clinical_platform.query_engine import ClinicalQueryEngine

REAL_DATA_DIR = Path("/home/antigravity/data/coherent-clinical-data-csv")


@pytest.mark.skipif(not REAL_DATA_DIR.is_dir(), reason="Real Coherent CSV dataset not present locally")
def test_real_dataset_date_shift_invariance_and_exact_answer(tmp_path: Path) -> None:
    db_unshifted = tmp_path / "real_unshifted.duckdb"
    db_shifted = tmp_path / "real_shifted.duckdb"
    ephemeral_salt = secrets.token_bytes(32)

    rep_u = run_pipeline(REAL_DATA_DIR, db_unshifted, enable_date_shift=False, salt=ephemeral_salt)
    rep_s = run_pipeline(REAL_DATA_DIR, db_shifted, enable_date_shift=True, salt=ephemeral_salt)

    assert rep_u.privacy_audit["passed"] is True
    assert rep_s.privacy_audit["passed"] is True
    assert rep_s.privacy_audit["schema_check_passed"] is True
    assert rep_s.privacy_audit["regex_pattern_scan_passed"] is True
    assert rep_s.privacy_audit["leaks_found"] == 0
    assert rep_s.date_shift_proof["enabled"] is True
    assert rep_s.date_shift_proof["invariance_verified"] is True
    assert rep_s.date_shift_proof["birth_date_shift_verified"] is True
    assert rep_s.date_shift_proof["death_and_stop_dates_verified"] is True
    assert rep_s.date_shift_proof["intra_patient_intervals_preserved"] is True
    assert rep_s.date_shift_proof["leap_year_age_preserved"] is True
    assert rep_s.date_shift_proof["verification_method"] == "multiset_md5_56bit_row_digests"
    assert rep_s.date_shift_proof["patients_shifted_nonzero"] == 3539
    assert rep_s.date_shift_proof["unshifted_headline_answer"] == 66
    assert rep_s.date_shift_proof["shifted_headline_answer"] == 66
    assert rep_s.data_quality_score["overall_score"] >= 95.0
    assert rep_s.data_quality_score["grade"] == "A"
    assert rep_s.tables["medications"].rows_admitted == 371210
    assert rep_s.tables["medications"].rows_quarantined == 0
    assert rep_s.tables["medications"].rows_flagged >= 70
    assert rep_s.tables["medications"].flagged_by_rule.get("STOP_BEFORE_START") == 70
    assert rep_s.tables["observations"].quarantine_by_rule.get("EXACT_DUPLICATE") == 1249
    assert rep_s.tables["observations"].rows_quarantined == 1249

    ans_u = ClinicalQueryEngine(db_unshifted).answer_primary_research_question()
    ans_s = ClinicalQueryEngine(db_shifted).answer_primary_research_question()

    assert ans_u["answer"] == 66
    assert ans_s["answer"] == 66
    assert ans_u["answer"] == ans_s["answer"]
