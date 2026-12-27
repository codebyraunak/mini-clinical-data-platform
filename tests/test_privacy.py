"""Unit tests for HMAC pseudonymization and consistent per-patient date shifting."""

import secrets
from datetime import date

from clinical_platform.privacy import PrivacyEngine


def test_pseudonymization_is_deterministic_within_run_and_salted() -> None:
    salt_a = secrets.token_bytes(32)
    salt_b = secrets.token_bytes(32)
    p1 = PrivacyEngine(salt=salt_a, enable_date_shift=True)
    p2 = PrivacyEngine(salt=salt_a, enable_date_shift=True)
    p3 = PrivacyEngine(salt=salt_b, enable_date_shift=True)

    tok1 = p1.pseudonymize("patient", "raw-uuid-123")
    tok2 = p2.pseudonymize("patient", "raw-uuid-123")
    tok3 = p3.pseudonymize("patient", "raw-uuid-123")

    assert tok1 is not None and tok1.startswith("PAT_")
    assert tok1 == tok2
    assert tok1 != tok3
    assert "raw-uuid-123" not in tok1


def test_date_shift_is_nonzero_and_consistent_per_patient() -> None:
    engine = PrivacyEngine(salt=secrets.token_bytes(32), enable_date_shift=True, max_shift_days=180)
    shifts = [engine.date_shift_days(f"patient-{i}") for i in range(200)]

    assert all(-180 <= s <= 180 and s != 0 for s in shifts)
    assert engine.date_shift_days("patient-42") == engine.date_shift_days("patient-42")
    assert len(set(shifts)) > 20

    d1, d2 = date(2019, 1, 10), date(2019, 1, 11)
    delta = engine.date_shift_days("patient-42")
    assert engine.shift_date(d2, delta) > engine.shift_date(d1, delta)
