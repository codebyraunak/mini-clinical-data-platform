"""Table-level clinical normalization, temporal/referential validation, and staging."""

from __future__ import annotations

import csv
import hashlib
import math
import random
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from clinical_platform.config import (
    HBA1C_LOINC_CODE,
    HBA1C_THRESHOLD_PCT,
    METFORMIN_GENERIC,
    POST_MORTEM_ALLOWED_OBS_CODES,
    STRIPPED_PII_COLUMNS,
    T2D_SNOMED_CODE,
)
from clinical_platform.ingest import QuarantineSink, TableSummary, iter_deduplicated_rows
from clinical_platform.normalizers.dates import exact_age_years, parse_calendar_date
from clinical_platform.normalizers.drugs import normalize_drug_name
from clinical_platform.normalizers.units import (
    normalize_observation_unit,
    sanitize_code_label,
    sanitize_unit_label,
)
from clinical_platform.privacy import PrivacyEngine

# raw_patient_id -> (pseudo_id, raw_birth_date, raw_death_date, delta_days)
PatientRegistry = dict[str, tuple[str, date, date | None, int]]
NormCounter = Counter[tuple[str, str, str, str]]

_EPOCH = date(1970, 1, 1)


def _md5_56(payload: str) -> int:
    """Compute a 56-bit deterministic hash integer matching DuckDB md5() prefix."""
    return int(hashlib.md5(payload.encode("utf-8")).hexdigest()[:14], 16)


@dataclass
class RawCohortTrackers:
    """Ephemeral unshifted trackers held in memory solely to verify date-shift invariants.

    Uses order-independent, duplicate-safe multiset MD5 56-bit sums across 100% of rows
    so opposite-sign (+N/-N) errors cannot cancel out.
    """

    t2d_patients: set[str] = field(default_factory=set)
    first_metformin: dict[str, tuple[date, int]] = field(default_factory=dict)
    hba1c_gt57_dates: dict[str, set[date]] = field(default_factory=lambda: defaultdict(set))
    patient_shift_digest: int = 0
    cond_interval_digest: int = 0
    cond_age_digest: int = 0
    med_interval_digest: int = 0
    med_age_digest: int = 0
    obs_interval_digest: int = 0
    obs_age_digest: int = 0


def _safe_float(raw: str | None) -> float | None:
    if raw is None or not raw.strip():
        return None
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def _safe_int(raw: str | None) -> int | None:
    if raw is None or not raw.strip():
        return None
    try:
        val = float(raw.strip())
        if not math.isfinite(val):
            return None
        return int(val)
    except (ValueError, OverflowError):
        return None


def _record_missing(summary: TableSummary, col_name: str, raw_val: str | None) -> None:
    if raw_val is None or not raw_val.strip():
        summary.missing_by_column[col_name] = summary.missing_by_column.get(col_name, 0) + 1


def _collect_id_probe(probes: dict[str, set[str]], key: str, raw_val: str, limit: int = 100) -> None:
    bucket = probes.get(key)
    if bucket is not None and len(bucket) < limit:
        cleaned = raw_val.strip()
        if cleaned:
            bucket.add(cleaned)


def normalize_patients(
    src_csv: Path,
    out_csv: Path,
    privacy: PrivacyEngine,
    summaries: dict[str, TableSummary],
    quarantine: QuarantineSink,
    norm_counts: NormCounter,
    pii_probes: dict[str, set[str]],
    trackers: RawCohortTrackers,
) -> PatientRegistry:
    """Clean, validate, de-identify, and date-shift patients.csv."""
    registry: PatientRegistry = {}
    summary = summaries["patients"]

    # Deterministic reservoir sample (up to 250 patients across the full file) for text PII probes,
    # while 100% of raw patient IDs are recorded in raw_patient_id_all for exact-match scanning.
    rng = random.Random(42)
    reservoir_size = 250
    reservoir: list[dict[str, str]] = []
    seen_for_sample = 0

    with iter_deduplicated_rows(src_csv, "patients", summaries, quarantine) as (col, rows):
        stripped_present = [c for c in STRIPPED_PII_COLUMNS if c in col]

        idx_id = col["Id"]
        idx_birth = col["BIRTHDATE"]
        idx_death = col["DEATHDATE"]
        idx_gender = col.get("GENDER")
        idx_exp = col.get("HEALTHCARE_EXPENSES")
        idx_cov = col.get("HEALTHCARE_COVERAGE")
        probe_col_map = [
            (key, col.get(col_name))
            for key, col_name in (
                ("raw_patient_id", "Id"),
                ("ssn", "SSN"),
                ("drivers", "DRIVERS"),
                ("passport", "PASSPORT"),
                ("first_name", "FIRST"),
                ("last_name", "LAST"),
                ("address", "ADDRESS"),
            )
        ]

        with out_csv.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                [
                    "patient_id",
                    "birth_date",
                    "death_date",
                    "gender",
                    "healthcare_expenses",
                    "healthcare_coverage",
                ]
            )

            for row_num, row in rows:
                raw_pid = row[idx_id].strip()
                if raw_pid:
                    pii_probes.setdefault("raw_patient_id_all", set()).add(raw_pid)

                # Uniform reservoir sampling across the entire patients.csv file
                seen_for_sample += 1
                sample_item = {
                    key: row[idx].strip()
                    for key, idx in probe_col_map
                    if idx is not None and row[idx].strip()
                }
                if len(reservoir) < reservoir_size:
                    reservoir.append(sample_item)
                else:
                    slot = rng.randrange(seen_for_sample)
                    if slot < reservoir_size:
                        reservoir[slot] = sample_item

                if not raw_pid:
                    quarantine.record("patients", row_num, row, "MISSING_PATIENT_ID", "Patient Id is blank")
                    continue
                if raw_pid in registry:
                    quarantine.record(
                        "patients", row_num, row, "DUPLICATE_PATIENT_ID", "Multiple rows share the same patient Id"
                    )
                    continue

                birth_res = parse_calendar_date(row[idx_birth], required=True)
                if birth_res.error_code or birth_res.value is None:
                    quarantine.record(
                        "patients",
                        row_num,
                        row,
                        birth_res.error_code or "INVALID_BIRTHDATE",
                        f"BIRTHDATE invalid: {birth_res.reason}",
                        context="field=BIRTHDATE",
                    )
                    continue

                death_res = parse_calendar_date(row[idx_death], required=False)
                if death_res.error_code:
                    quarantine.record(
                        "patients",
                        row_num,
                        row,
                        death_res.error_code,
                        f"DEATHDATE invalid: {death_res.reason}",
                        context="field=DEATHDATE",
                    )
                    continue

                if death_res.value is not None and death_res.value < birth_res.value:
                    quarantine.record(
                        "patients",
                        row_num,
                        row,
                        "DEATH_BEFORE_BIRTH",
                        "DEATHDATE precedes BIRTHDATE",
                        context="field=DEATHDATE",
                    )
                    continue

                _record_missing(summary, "DEATHDATE", row[idx_death])
                if idx_gender is not None:
                    _record_missing(summary, "GENDER", row[idx_gender])
                if idx_exp is not None:
                    _record_missing(summary, "HEALTHCARE_EXPENSES", row[idx_exp])
                if idx_cov is not None:
                    _record_missing(summary, "HEALTHCARE_COVERAGE", row[idx_cov])

                if death_res.value is None:
                    norm_counts[
                        (
                            "patients",
                            "blank_deathdate_to_null",
                            "standardized_null",
                            "Blank DEATHDATE standardized to NULL (living patient)",
                        )
                    ] += 1

                pseudo_pid = privacy.pseudonymize("patient", raw_pid)
                assert pseudo_pid is not None
                delta = privacy.date_shift_days(raw_pid)
                registry[raw_pid] = (pseudo_pid, birth_res.value, death_res.value, delta)

                shifted_birth = privacy.shift_date(birth_res.value, delta)
                shifted_death = privacy.shift_date(death_res.value, delta)
                assert shifted_birth is not None

                shifted_birth_epoch = (shifted_birth - _EPOCH).days
                death_span = (
                    str((death_res.value - birth_res.value).days)
                    if death_res.value is not None
                    else "NONE"
                )
                trackers.patient_shift_digest += _md5_56(
                    f"{pseudo_pid}|{shifted_birth_epoch}|{death_span}"
                )

                gender = row[idx_gender].strip().upper() if idx_gender is not None else ""
                exp_val = _safe_float(row[idx_exp]) if idx_exp is not None else None
                cov_val = _safe_float(row[idx_cov]) if idx_cov is not None else None

                writer.writerow(
                    [
                        pseudo_pid,
                        shifted_birth.isoformat(),
                        shifted_death.isoformat() if shifted_death else "",
                        gender,
                        "" if exp_val is None else exp_val,
                        "" if cov_val is None else cov_val,
                    ]
                )
                summary.rows_admitted += 1

    for item in reservoir:
        for key, val in item.items():
            pii_probes.setdefault(key, set()).add(val)

    admitted = summary.rows_admitted
    if admitted > 0:
        norm_counts[
            (
                "patients",
                "pii_columns_stripped",
                "privacy_redacted",
                f"Stripped {len(stripped_present)} direct/quasi-identifying columns ({', '.join(stripped_present)})",
            )
        ] = admitted
        norm_counts[
            (
                "patients",
                "patient_id_pseudonymized",
                "privacy_pseudonymized",
                "Replaced patient Id with salted HMAC-SHA256 pseudonym (PAT_*)",
            )
        ] = admitted
        if privacy.enable_date_shift:
            norm_counts[
                (
                    "patients",
                    "per_patient_date_shift",
                    "privacy_date_shifted",
                    "Applied consistent non-zero per-patient day offset in [-180, +180]",
                )
            ] = admitted

    return registry


def normalize_conditions(
    src_csv: Path,
    out_csv: Path,
    registry: PatientRegistry,
    privacy: PrivacyEngine,
    summaries: dict[str, TableSummary],
    quarantine: QuarantineSink,
    norm_counts: NormCounter,
    trackers: RawCohortTrackers,
    pii_probes: dict[str, set[str]],
) -> None:
    """Clean, validate, pseudonymize, and date-shift conditions.csv."""
    summary = summaries["conditions"]
    with iter_deduplicated_rows(src_csv, "conditions", summaries, quarantine) as (col, rows):
        idx_start, idx_stop = col["START"], col["STOP"]
        idx_pat, idx_enc = col["PATIENT"], col["ENCOUNTER"]
        idx_code, idx_desc = col["CODE"], col["DESCRIPTION"]

        with out_csv.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                [
                    "patient_id", "encounter_id", "start_date", "stop_date",
                    "age_at_start_years", "snomed_code", "description", "quality_flag",
                ]
            )

            for row_num, row in rows:
                _collect_id_probe(pii_probes, "raw_encounter_id", row[idx_enc])
                raw_pid, code, desc = row[idx_pat].strip(), row[idx_code].strip(), row[idx_desc].strip()
                safe_code = sanitize_code_label(code)
                if not raw_pid or not code:
                    quarantine.record("conditions", row_num, row, "MISSING_REQUIRED_FIELD", "Condition missing PATIENT or CODE")
                    continue

                pat_info = registry.get(raw_pid)
                if pat_info is None:
                    quarantine.record(
                        "conditions", row_num, row, "ORPHAN_PATIENT", "Condition references unknown PATIENT", context=f"code={safe_code}"
                    )
                    continue
                pseudo_pid, birth_d, death_d, delta = pat_info

                start_res = parse_calendar_date(row[idx_start], required=True)
                if start_res.error_code or start_res.value is None:
                    quarantine.record(
                        "conditions", row_num, row, start_res.error_code or "INVALID_START_DATE", f"START invalid: {start_res.reason}", context=f"code={safe_code}"
                    )
                    continue

                stop_res = parse_calendar_date(row[idx_stop], required=False)
                if stop_res.error_code:
                    quarantine.record(
                        "conditions", row_num, row, stop_res.error_code, f"STOP invalid: {stop_res.reason}", context=f"code={safe_code}"
                    )
                    continue
                if start_res.value < birth_d:
                    quarantine.record("conditions", row_num, row, "EVENT_BEFORE_BIRTH", "Condition START precedes BIRTHDATE", context=f"code={safe_code}")
                    continue
                if death_d is not None and start_res.value > (death_d + timedelta(days=1)):
                    quarantine.record(
                        "conditions", row_num, row, "EVENT_AFTER_DEATH", "Condition START is more than 1 day after DEATHDATE", context=f"code={safe_code}"
                    )
                    continue

                _record_missing(summary, "STOP", row[idx_stop])
                _record_missing(summary, "ENCOUNTER", row[idx_enc])
                _record_missing(summary, "DESCRIPTION", row[idx_desc])

                effective_stop = stop_res.value
                quality_flag = ""
                if effective_stop is not None and effective_stop < start_res.value:
                    quarantine.flag(
                        "conditions",
                        row_num,
                        row,
                        "STOP_BEFORE_START",
                        "Condition STOP precedes valid START; kept row, nulled STOP, and flagged",
                        context=f"code={safe_code}",
                    )
                    norm_counts[
                        (
                            "conditions",
                            "stop_before_start_nulled_and_flagged",
                            "flagged_and_nulled",
                            "STOP preceded valid START; kept row, nulled STOP, and logged flag",
                        )
                    ] += 1
                    effective_stop = None
                    quality_flag = "STOP_BEFORE_START_NULLED"
                elif (
                    effective_stop is not None
                    and death_d is not None
                    and effective_stop > (death_d + timedelta(days=1))
                ):
                    quarantine.flag(
                        "conditions",
                        row_num,
                        row,
                        "STOP_AFTER_DEATH",
                        "Condition STOP is more than 1 day after DEATHDATE; kept valid START, nulled STOP, and flagged",
                        context=f"code={safe_code}",
                    )
                    norm_counts[
                        (
                            "conditions",
                            "stop_after_death_nulled_and_flagged",
                            "flagged_and_nulled",
                            "STOP exceeded DEATHDATE + 1 day; kept row, nulled STOP, and logged flag",
                        )
                    ] += 1
                    effective_stop = None
                    quality_flag = "STOP_AFTER_DEATH_NULLED"

                if start_res.was_timestamp:
                    norm_counts[("conditions", "timestamp_to_calendar_date", "normalized", "Normalized ISO timestamp to YYYY-MM-DD")] += 1
                if stop_res.value is None:
                    norm_counts[("conditions", "blank_stop_to_null", "standardized_null", "Blank STOP standardized to NULL (ongoing condition)")] += 1

                age_years = exact_age_years(birth_d, start_res.value)
                pseudo_enc = privacy.pseudonymize("encounter", row[idx_enc])
                shifted_start = privacy.shift_date(start_res.value, delta)
                shifted_stop = privacy.shift_date(effective_stop, delta)

                start_offset = (start_res.value - birth_d).days
                stop_span = (
                    str((effective_stop - start_res.value).days)
                    if effective_stop is not None
                    else "NONE"
                )
                trackers.cond_interval_digest += _md5_56(
                    f"{pseudo_pid}|{start_offset}|{stop_span}|{code}"
                )
                trackers.cond_age_digest += _md5_56(f"{pseudo_pid}|{age_years}|{code}")

                writer.writerow(
                    [
                        pseudo_pid,
                        pseudo_enc or "",
                        shifted_start.isoformat() if shifted_start else "",
                        shifted_stop.isoformat() if shifted_stop else "",
                        age_years,
                        code,
                        desc,
                        quality_flag,
                    ]
                )
                if code == T2D_SNOMED_CODE:
                    trackers.t2d_patients.add(raw_pid)
                summary.rows_admitted += 1


def normalize_medications(
    src_csv: Path,
    out_csv: Path,
    registry: PatientRegistry,
    privacy: PrivacyEngine,
    summaries: dict[str, TableSummary],
    quarantine: QuarantineSink,
    norm_counts: NormCounter,
    trackers: RawCohortTrackers,
    pii_probes: dict[str, set[str]],
) -> None:
    """Clean, validate, generic-normalize, pseudonymize, and date-shift medications.csv."""
    summary = summaries["medications"]
    with iter_deduplicated_rows(src_csv, "medications", summaries, quarantine) as (col, rows):
        idx_start, idx_stop = col["START"], col["STOP"]
        idx_pat, idx_payer, idx_enc = col["PATIENT"], col["PAYER"], col["ENCOUNTER"]
        idx_code, idx_desc = col["CODE"], col["DESCRIPTION"]
        idx_disp, idx_tcost = col.get("DISPENSES"), col.get("TOTALCOST")
        idx_rcode, idx_rdesc = col.get("REASONCODE"), col.get("REASONDESCRIPTION")

        with out_csv.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                [
                    "patient_id", "encounter_id", "payer_id", "start_date", "stop_date",
                    "age_at_start_years", "rxnorm_code", "generic_name", "ingredient_tokens",
                    "dispenses", "total_cost", "reason_code", "reason_description", "quality_flag",
                ]
            )

            for row_num, row in rows:
                _collect_id_probe(pii_probes, "raw_encounter_id", row[idx_enc])
                _collect_id_probe(pii_probes, "raw_payer_id", row[idx_payer])
                raw_pid, code, desc = row[idx_pat].strip(), row[idx_code].strip(), row[idx_desc].strip()
                safe_code = sanitize_code_label(code)
                if not raw_pid or not code or not desc:
                    quarantine.record("medications", row_num, row, "MISSING_REQUIRED_FIELD", "Medication missing PATIENT, CODE, or DESCRIPTION")
                    continue

                pat_info = registry.get(raw_pid)
                if pat_info is None:
                    quarantine.record(
                        "medications", row_num, row, "ORPHAN_PATIENT", "Medication references unknown PATIENT", context=f"code={safe_code}"
                    )
                    continue
                pseudo_pid, birth_d, death_d, delta = pat_info

                start_res = parse_calendar_date(row[idx_start], required=True)
                if start_res.error_code or start_res.value is None:
                    quarantine.record(
                        "medications", row_num, row, start_res.error_code or "INVALID_START_DATE", f"START invalid: {start_res.reason}", context=f"code={safe_code}"
                    )
                    continue

                stop_res = parse_calendar_date(row[idx_stop], required=False)
                if stop_res.error_code:
                    quarantine.record(
                        "medications", row_num, row, stop_res.error_code, f"STOP invalid: {stop_res.reason}", context=f"code={safe_code}"
                    )
                    continue
                if start_res.value < birth_d:
                    quarantine.record("medications", row_num, row, "EVENT_BEFORE_BIRTH", "Medication START precedes BIRTHDATE", context=f"code={safe_code}")
                    continue
                # Allow +1 day UTC-vs-local boundary tolerance for end-of-life prescriptions
                if death_d is not None and start_res.value > (death_d + timedelta(days=1)):
                    quarantine.record(
                        "medications", row_num, row, "EVENT_AFTER_DEATH", "Medication START is more than 1 day after DEATHDATE", context=f"code={safe_code}"
                    )
                    continue

                _record_missing(summary, "STOP", row[idx_stop])
                _record_missing(summary, "ENCOUNTER", row[idx_enc])
                _record_missing(summary, "PAYER", row[idx_payer])
                if idx_rcode is not None:
                    _record_missing(summary, "REASONCODE", row[idx_rcode])
                if idx_rdesc is not None:
                    _record_missing(summary, "REASONDESCRIPTION", row[idx_rdesc])
                if idx_disp is not None:
                    _record_missing(summary, "DISPENSES", row[idx_disp])
                if idx_tcost is not None:
                    _record_missing(summary, "TOTALCOST", row[idx_tcost])

                effective_stop = stop_res.value
                quality_flag = ""
                if effective_stop is not None and effective_stop < start_res.value:
                    quarantine.flag(
                        "medications",
                        row_num,
                        row,
                        "STOP_BEFORE_START",
                        "Medication STOP precedes valid START; kept row, nulled STOP, and flagged",
                        context=f"code={safe_code}",
                    )
                    norm_counts[
                        (
                            "medications",
                            "stop_before_start_nulled_and_flagged",
                            "flagged_and_nulled",
                            "STOP preceded valid START; kept row, nulled STOP, and logged flag",
                        )
                    ] += 1
                    effective_stop = None
                    quality_flag = "STOP_BEFORE_START_NULLED"
                elif (
                    effective_stop is not None
                    and death_d is not None
                    and effective_stop > (death_d + timedelta(days=1))
                ):
                    quarantine.flag(
                        "medications",
                        row_num,
                        row,
                        "STOP_AFTER_DEATH",
                        "Medication STOP is more than 1 day after DEATHDATE; kept valid START, nulled STOP, and flagged",
                        context=f"code={safe_code}",
                    )
                    norm_counts[
                        (
                            "medications",
                            "stop_after_death_nulled_and_flagged",
                            "flagged_and_nulled",
                            "STOP exceeded DEATHDATE + 1 day; kept row, nulled STOP, and logged flag",
                        )
                    ] += 1
                    effective_stop = None
                    quality_flag = "STOP_AFTER_DEATH_NULLED"

                if start_res.was_timestamp:
                    norm_counts[("medications", "start_timestamp_to_calendar_date", "normalized", "Normalized ISO UTC START timestamp to YYYY-MM-DD")] += 1
                if stop_res.value is None:
                    norm_counts[("medications", "blank_stop_to_null", "standardized_null", "Blank STOP standardized to NULL (ongoing prescription)")] += 1
                elif effective_stop is not None and stop_res.was_timestamp:
                    norm_counts[("medications", "stop_timestamp_to_calendar_date", "normalized", "Normalized ISO UTC STOP timestamp to YYYY-MM-DD")] += 1

                drug_res = normalize_drug_name(desc)
                if drug_res.was_normalized:
                    norm_counts[
                        ("medications", f"drug_{drug_res.rule_applied}", "normalized", "Normalized prescription description to lowercase generic active ingredient(s)")
                    ] += 1

                rcode = row[idx_rcode].strip() if idx_rcode is not None else ""
                rdesc = row[idx_rdesc].strip() if idx_rdesc is not None else ""
                if not rcode:
                    norm_counts[("medications", "blank_reason_to_null", "standardized_null", "Blank REASONCODE/REASONDESCRIPTION standardized to NULL")] += 1

                age_years = exact_age_years(birth_d, start_res.value)
                pseudo_enc = privacy.pseudonymize("encounter", row[idx_enc])
                pseudo_payer = privacy.pseudonymize("payer", row[idx_payer])
                shifted_start = privacy.shift_date(start_res.value, delta)
                shifted_stop = privacy.shift_date(effective_stop, delta)
                ing_tokens = "|" + "|".join(drug_res.ingredients) + "|"
                disp_val = _safe_int(row[idx_disp]) if idx_disp is not None else None
                tcost_val = _safe_float(row[idx_tcost]) if idx_tcost is not None else None

                start_offset = (start_res.value - birth_d).days
                stop_span = (
                    str((effective_stop - start_res.value).days)
                    if effective_stop is not None
                    else "NONE"
                )
                trackers.med_interval_digest += _md5_56(
                    f"{pseudo_pid}|{start_offset}|{stop_span}|{code}"
                )
                trackers.med_age_digest += _md5_56(f"{pseudo_pid}|{age_years}|{code}")

                writer.writerow(
                    [
                        pseudo_pid, pseudo_enc or "", pseudo_payer or "",
                        shifted_start.isoformat() if shifted_start else "",
                        shifted_stop.isoformat() if shifted_stop else "",
                        age_years, code, drug_res.generic_name, ing_tokens,
                        "" if disp_val is None else disp_val,
                        "" if tcost_val is None else tcost_val,
                        rcode, rdesc, quality_flag,
                    ]
                )
                if METFORMIN_GENERIC in drug_res.ingredients:
                    prev = trackers.first_metformin.get(raw_pid)
                    if prev is None or start_res.value < prev[0]:
                        trackers.first_metformin[raw_pid] = (start_res.value, age_years)
                summary.rows_admitted += 1


def normalize_observations(
    src_csv: Path,
    out_csv: Path,
    registry: PatientRegistry,
    privacy: PrivacyEngine,
    summaries: dict[str, TableSummary],
    quarantine: QuarantineSink,
    norm_counts: NormCounter,
    trackers: RawCohortTrackers,
    pii_probes: dict[str, set[str]],
) -> None:
    """Clean, validate, unit-normalize, pseudonymize, and date-shift observations.csv."""
    summary = summaries["observations"]
    learned_units: dict[str, str] = {}

    with iter_deduplicated_rows(src_csv, "observations", summaries, quarantine) as (col, rows):
        idx_date, idx_pat, idx_enc = col["DATE"], col["PATIENT"], col["ENCOUNTER"]
        idx_code, idx_desc = col["CODE"], col["DESCRIPTION"]
        idx_val, idx_unit, idx_type = col["VALUE"], col["UNITS"], col["TYPE"]

        with out_csv.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                [
                    "patient_id", "encounter_id", "obs_date", "age_at_obs_years",
                    "loinc_code", "description", "numeric_value", "text_value",
                    "canonical_unit", "value_type",
                ]
            )

            for row_num, row in rows:
                _collect_id_probe(pii_probes, "raw_encounter_id", row[idx_enc])
                raw_pid, code, desc = row[idx_pat].strip(), row[idx_code].strip(), row[idx_desc].strip()
                safe_code = sanitize_code_label(code)
                if not raw_pid or not code:
                    quarantine.record("observations", row_num, row, "MISSING_REQUIRED_FIELD", "Observation missing PATIENT or CODE")
                    continue

                pat_info = registry.get(raw_pid)
                if pat_info is None:
                    quarantine.record(
                        "observations", row_num, row, "ORPHAN_PATIENT", "Observation references unknown PATIENT", context=f"code={safe_code}"
                    )
                    continue
                pseudo_pid, birth_d, death_d, delta = pat_info

                dt_res = parse_calendar_date(row[idx_date], required=True)
                if dt_res.error_code or dt_res.value is None:
                    quarantine.record(
                        "observations", row_num, row, dt_res.error_code or "INVALID_OBS_DATE", f"DATE invalid: {dt_res.reason}", context=f"code={safe_code}"
                    )
                    continue
                if dt_res.value < birth_d:
                    quarantine.record("observations", row_num, row, "EVENT_BEFORE_BIRTH", "Observation DATE precedes BIRTHDATE", context=f"code={safe_code}")
                    continue
                if (
                    death_d is not None
                    and dt_res.value > (death_d + timedelta(days=1))
                    and code not in POST_MORTEM_ALLOWED_OBS_CODES
                ):
                    quarantine.record(
                        "observations", row_num, row, "EVENT_AFTER_DEATH", "Clinical observation DATE is more than 1 day after DEATHDATE", context=f"code={safe_code}"
                    )
                    continue

                unit_res = normalize_observation_unit(
                    code, row[idx_val], row[idx_unit], row[idx_type], learned_canonical_units=learned_units
                )
                if unit_res.action == "rejected":
                    quarantine.record(
                        "observations",
                        row_num,
                        row,
                        unit_res.error_code or "INVALID_OBSERVATION",
                        unit_res.reason or "Observation failed value/unit validation",
                        context=f"code={safe_code}, raw_unit={sanitize_unit_label(row[idx_unit])}",
                    )
                    continue

                _record_missing(summary, "ENCOUNTER", row[idx_enc])
                _record_missing(summary, "UNITS", row[idx_unit])
                _record_missing(summary, "TYPE", row[idx_type])

                if dt_res.was_timestamp:
                    norm_counts[("observations", "obs_timestamp_to_calendar_date", "normalized", "Normalized ISO UTC observation timestamp to YYYY-MM-DD")] += 1
                if unit_res.action == "alias":
                    norm_counts[("observations", f"unit_alias_{safe_code}", "unit_alias_normalized", f"Canonicalized UCUM unit alias to {unit_res.canonical_unit}")] += 1
                elif unit_res.action == "converted":
                    norm_counts[("observations", f"unit_convert_{safe_code}", "unit_converted", f"Converted lab measurement to canonical unit {unit_res.canonical_unit}")] += 1
                if not row[idx_enc].strip():
                    norm_counts[("observations", "blank_encounter_to_null", "standardized_null", "Blank ENCOUNTER standardized to NULL")] += 1
                if unit_res.action == "text_passthrough" and not row[idx_unit].strip():
                    norm_counts[("observations", "blank_unit_text_obs_to_null", "standardized_null", "Blank UNITS on text observation standardized to NULL")] += 1

                age_years = exact_age_years(birth_d, dt_res.value)
                pseudo_enc = privacy.pseudonymize("encounter", row[idx_enc])
                shifted_dt = privacy.shift_date(dt_res.value, delta)

                obs_offset = (dt_res.value - birth_d).days
                trackers.obs_interval_digest += _md5_56(f"{pseudo_pid}|{obs_offset}|{code}")
                trackers.obs_age_digest += _md5_56(f"{pseudo_pid}|{age_years}|{code}")

                writer.writerow(
                    [
                        pseudo_pid, pseudo_enc or "",
                        shifted_dt.isoformat() if shifted_dt else "",
                        age_years, code, desc,
                        "" if unit_res.numeric_value is None else unit_res.numeric_value,
                        unit_res.text_value or "",
                        unit_res.canonical_unit or "",
                        row[idx_type].strip().lower() or "numeric",
                    ]
                )
                if (
                    code == HBA1C_LOINC_CODE
                    and unit_res.numeric_value is not None
                    and unit_res.numeric_value > HBA1C_THRESHOLD_PCT
                ):
                    trackers.hba1c_gt57_dates[raw_pid].add(dt_res.value)
                summary.rows_admitted += 1
