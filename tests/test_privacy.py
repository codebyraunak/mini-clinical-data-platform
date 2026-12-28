"""Unit tests for HMAC pseudonymization, salt validation, date shifting, and PII leak detection."""

import secrets
from datetime import date

import duckdb
import pytest

from clinical_platform.privacy import PrivacyEngine, scan_database_for_pii


def test_pseudonymization_is_deterministic_within_run_and_salted() -> None:
    salt_a = secrets.token_bytes(32)
    salt_b = secrets.token_bytes(32)
    p1 = PrivacyEngine(salt=salt_a, enable_date_shift=True)
    p2 = PrivacyEngine(salt=salt_a, enable_date_shift=True)
    p3 = PrivacyEngine(salt=salt_b, enable_date_shift=True)

    tok1 = p1.pseudonymize("patient", "raw-uuid-123")
    tok2 = p2.pseudonymize("patient", "raw-uuid-123")
    tok3 = p3.pseudonymize("patient", "raw-uuid-123")

    assert tok1 is not None and tok1.startswith("PAT_") and len(tok1) == 28
    assert tok1 == tok2
    assert tok1 != tok3
    assert "raw-uuid-123" not in tok1


def test_weak_salts_rejected_and_env_salt_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="at least 16 bytes"):
        PrivacyEngine(salt=b"too-short")

    monkeypatch.setenv("CLINICAL_PSEUDO_SALT", "   short   ")
    with pytest.raises(ValueError, match="CLINICAL_PSEUDO_SALT"):
        PrivacyEngine()

    strong_env = secrets.token_hex(16)
    monkeypatch.setenv("CLINICAL_PSEUDO_SALT", strong_env)
    eng = PrivacyEngine()
    assert eng.salt_source == "env:CLINICAL_PSEUDO_SALT"


def test_date_shift_is_nonzero_and_consistent_per_patient() -> None:
    engine = PrivacyEngine(salt=secrets.token_bytes(32), enable_date_shift=True, max_shift_days=180)
    shifts = [engine.date_shift_days(f"patient-{i}") for i in range(200)]

    assert all(-180 <= s <= 180 and s != 0 for s in shifts)
    assert engine.date_shift_days("patient-42") == engine.date_shift_days("patient-42")
    assert len(set(shifts)) > 20

    d1, d2 = date(2019, 1, 10), date(2019, 1, 11)
    delta = engine.date_shift_days("patient-42")
    assert engine.shift_date(d2, delta) > engine.shift_date(d1, delta)


def test_pii_scanner_actively_detects_prohibited_columns_ssns_uuids_and_probes() -> None:
    """Negative test proving scan_database_for_pii catches real leaks rather than hardcoding pass."""
    con = duckdb.connect(":memory:")
    try:
        con.execute("CREATE TABLE patients (patient_id VARCHAR, SSN VARCHAR)")
        con.execute("INSERT INTO patients VALUES ('PAT_abc', '999-11-2222')")
        con.execute("CREATE TABLE observations (patient_id VARCHAR, text_value VARCHAR)")
        con.execute(
            "INSERT INTO observations VALUES ('PAT_abc', "
            "'Leaked UUID 550e8400-e29b-41d4-a716-446655440000, lowercased aliceprobe, and user@hospital.org')"
        )
        res = scan_database_for_pii(
            con,
            {"first_name": {"AliceProbe"}, "ssn": {"999-11-2222"}},
        )
    finally:
        con.close()

    assert res["passed"] is False
    assert res["schema_check_passed"] is False
    assert res["regex_pattern_scan_passed"] is False
    assert res["leaks_found"] >= 5
    assert any(c["column"] == "SSN" for c in res["prohibited_columns_found"])
    assert any(d["pii_category"] == "first_name" for d in res["leak_details"])
    patterns = {h["pattern"] for h in res["regex_pattern_hits"]}
    assert "raw_ssn_pattern" in patterns
    assert "raw_uuid_pattern" in patterns
    assert "raw_email_pattern" in patterns
