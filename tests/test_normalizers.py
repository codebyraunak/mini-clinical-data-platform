"""Unit tests for date, generic drug, and clinical lab unit normalizers."""

from datetime import date

import pytest

from clinical_platform.normalizers.dates import exact_age_years, parse_calendar_date
from clinical_platform.normalizers.drugs import normalize_drug_name
from clinical_platform.normalizers.units import normalize_observation_unit


class TestDateNormalizer:
    def test_parses_date_only_and_utc_timestamp_preserving_literal_calendar_date(self) -> None:
        r1 = parse_calendar_date("1957-04-07")
        assert r1.value == date(1957, 4, 7)
        assert r1.error_code is None
        assert not r1.was_timestamp

        # Late-night UTC timestamp stays on its literal written calendar date
        r2 = parse_calendar_date("2012-05-06T23:59:59Z")
        assert r2.value == date(2012, 5, 6)
        assert r2.error_code is None
        assert r2.was_timestamp

    @pytest.mark.parametrize(
        "bad_date,expected_code",
        [
            ("2020-02-30", "INVALID_CALENDAR_DATE"),
            ("1900-02-29", "INVALID_CALENDAR_DATE"),
            ("2023-02-29", "INVALID_CALENDAR_DATE"),
            ("2021-13-01", "INVALID_CALENDAR_DATE"),
            ("not-a-date", "MALFORMED_DATE"),
            ("2020-05-01T25:00:00Z", "INVALID_TIMESTAMP"),
            ("2020-05-01T10:00:00+25:00", "INVALID_TIMESTAMP"),
            ("2020-05-01T10:00:00-14:30", "INVALID_TIMESTAMP"),
            ("2020-05-01T10:00:00+05:99", "INVALID_TIMESTAMP"),
            ("1799-01-01", "IMPLAUSIBLE_DATE"),
            ("2099-01-01", "IMPLAUSIBLE_DATE"),
        ],
    )
    def test_rejects_invalid_and_implausible_dates(self, bad_date: str, expected_code: str) -> None:
        res = parse_calendar_date(bad_date, required=True)
        assert res.value is None
        assert res.error_code == expected_code

    def test_accepts_valid_leap_years_and_timezone_offsets(self) -> None:
        assert parse_calendar_date("2000-02-29").value == date(2000, 2, 29)
        assert parse_calendar_date("2024-02-29").value == date(2024, 2, 29)
        assert parse_calendar_date("2020-05-01T23:30:00-05:00").value == date(2020, 5, 1)

    def test_exact_age_years_handles_exact_birthday_and_leap_year(self) -> None:
        assert exact_age_years(date(2000, 3, 1), date(2018, 2, 28)) == 17
        assert exact_age_years(date(2000, 3, 1), date(2018, 3, 1)) == 18
        assert exact_age_years(date(2000, 2, 29), date(2018, 2, 28)) == 17
        assert exact_age_years(date(2000, 2, 29), date(2018, 3, 1)) == 18


class TestDrugNormalizer:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "metformin"),
            ("amLODIPine 2.5 MG Oral Tablet", "amlodipine"),
            ("Amlodipine 5 MG Oral Tablet", "amlodipine"),
            ("NDA020503 200 ACTUAT Albuterol 0.09 MG/ACTUAT Metered Dose Inhaler", "albuterol"),
            ("3 ML Amiodarone hydrocholoride 50 MG/ML Prefilled Syringe", "amiodarone"),
            ("Carbamazepine[Tegretol]", "carbamazepine"),
            ("Pulmozyme (Dornase Alfa)", "dornase alfa"),
            ("Jolivette 28 Day Pack", "norethindrone"),
            ("Yaz 28 Day Pack", "drospirenone / ethinyl estradiol"),
            ("1 ML heparin sodium  porcine 5000 UNT/ML Injection", "heparin"),
            ("ferrous sulfate 325 MG Oral Tablet", "ferrous sulfate"),
            ("Sodium Chloride 9 MG/ML Injectable Solution", "sodium chloride"),
            ("Acetaminophen 325 MG / oxyCODONE Hydrochloride 5 MG Oral Tablet", "acetaminophen / oxycodone"),
            ("Acetaminophen 325 MG / Oxycodone Hydrochloride 5 MG Oral Tablet", "acetaminophen / oxycodone"),
            (
                "insulin human  isophane 70 UNT/ML / Regular Insulin  Human 30 UNT/ML Injectable Suspension [Humulin]",
                "insulin human isophane / insulin regular human",
            ),
        ],
    )
    def test_normalizes_varied_rxnorm_and_brand_strings(self, raw: str, expected: str) -> None:
        res = normalize_drug_name(raw)
        assert res.generic_name == expected


class TestUnitNormalizer:
    def test_hba1c_exact_and_ifcc_conversion(self) -> None:
        r_pct = normalize_observation_unit("4548-4", "6.2", "%", "numeric")
        assert r_pct.action == "exact"
        assert r_pct.numeric_value == 6.2
        assert r_pct.canonical_unit == "%"

        # 48 mmol/mol IFCC == ~6.54% NGSP
        r_ifcc = normalize_observation_unit("4548-4", "48", "mmol/mol", "numeric")
        assert r_ifcc.action == "converted"
        assert r_ifcc.canonical_unit == "%"
        assert r_ifcc.numeric_value == pytest.approx(6.54, abs=0.02)

    def test_hba1c_rejects_wrong_unit_and_impossible_values(self) -> None:
        bad_unit = normalize_observation_unit("4548-4", "120", "mg/dL", "numeric")
        assert bad_unit.action == "rejected"
        assert bad_unit.error_code == "INCOMPATIBLE_LAB_UNIT"

        bad_val = normalize_observation_unit("4548-4", "-3.0", "%", "numeric")
        assert bad_val.action == "rejected"
        assert bad_val.error_code == "IMPLAUSIBLE_LAB_VALUE"
        assert bad_val.reason is not None and "-3.0" not in bad_val.reason

        bad_type = normalize_observation_unit("4548-4", "6.1", "%", "weird_type")
        assert bad_type.action == "rejected"
        assert bad_type.error_code == "INVALID_OBS_TYPE"

    def test_sanitizes_unexpected_raw_unit_text_in_error_reason(self) -> None:
        from clinical_platform.normalizers.units import sanitize_code_label, sanitize_unit_label

        res = normalize_observation_unit("4548-4", "6.5", "999-00-1234", "numeric")
        assert res.action == "rejected"
        assert res.reason is not None and "999-00-1234" not in res.reason and "<redacted>" in res.reason

        name_unit = normalize_observation_unit("4548-4", "6.5", "John Smith", "numeric")
        assert name_unit.action == "rejected"
        assert name_unit.reason is not None and "John Smith" not in name_unit.reason and "<redacted>" in name_unit.reason

        assert sanitize_unit_label("John Smith") == "<redacted>"
        assert sanitize_unit_label("mg/dL") == "mg/dL"
        assert sanitize_code_label("999-00-1234") == "<redacted>"
        assert sanitize_code_label("4548-4") == "4548-4"

        non_num = normalize_observation_unit("4548-4", "JohnDoeSecret", "%", "numeric")
        assert non_num.action == "rejected"
        assert non_num.reason is not None and "JohnDoeSecret" not in non_num.reason

    def test_multi_unit_coherent_labs_canonicalized(self) -> None:
        egfr = normalize_observation_unit("33914-3", "72.5", "mL/min", "numeric")
        assert egfr.action == "alias"
        assert egfr.canonical_unit == "mL/min/{1.73_m2}"
        assert egfr.numeric_value == 72.5

        alt = normalize_observation_unit("1742-6", "40.0", "[iU]/L", "numeric")
        assert alt.action == "alias"
        assert alt.canonical_unit == "U/L"

        glob = normalize_observation_unit("10834-0", "3.0", "g/dL", "numeric")
        assert glob.action == "converted"
        assert glob.canonical_unit == "g/L"
        assert glob.numeric_value == 30.0

        # Low positive HDL value is admitted (lower plausibility bound is 0.0)
        hdl = normalize_observation_unit("2085-9", "0.5", "mg/dL", "numeric")
        assert hdl.action == "exact"
        assert hdl.numeric_value == 0.5
