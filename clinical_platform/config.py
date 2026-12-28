"""Configuration, expected schemas, and privacy/clinical constants."""

from __future__ import annotations

from datetime import date, timedelta

# Privacy thresholds
SMALL_CELL_THRESHOLD: int = 10
DATE_SHIFT_MAX_DAYS: int = 180  # Per-patient symmetric shift in [-180, +180] excluding 0

# Plausible calendar date window for synthetic & clinical historical records
MIN_PLAUSIBLE_DATE: date = date(1850, 1, 1)
MAX_PLAUSIBLE_DATE: date = date.today() + timedelta(days=365)

# Required CSV filenames and their required columns
REQUIRED_FILES: dict[str, tuple[str, ...]] = {
    "patients.csv": (
        "Id",
        "BIRTHDATE",
        "DEATHDATE",
    ),
    "conditions.csv": (
        "START",
        "STOP",
        "PATIENT",
        "ENCOUNTER",
        "CODE",
        "DESCRIPTION",
    ),
    "medications.csv": (
        "START",
        "STOP",
        "PATIENT",
        "PAYER",
        "ENCOUNTER",
        "CODE",
        "DESCRIPTION",
    ),
    "observations.csv": (
        "DATE",
        "PATIENT",
        "ENCOUNTER",
        "CODE",
        "DESCRIPTION",
        "VALUE",
        "UNITS",
        "TYPE",
    ),
}

# Direct & quasi-identifying columns stripped during privacy de-identification
# (including race, ethnicity, state, and marital status to minimize re-identification surface)
STRIPPED_PII_COLUMNS: tuple[str, ...] = (
    "SSN",
    "DRIVERS",
    "PASSPORT",
    "PREFIX",
    "FIRST",
    "LAST",
    "SUFFIX",
    "MAIDEN",
    "MARITAL",
    "RACE",
    "ETHNICITY",
    "BIRTHPLACE",
    "ADDRESS",
    "CITY",
    "STATE",
    "COUNTY",
    "ZIP",
    "LAT",
    "LON",
)

# Linkage identifier columns replaced with salted HMAC-SHA256 pseudonyms
PSEUDONYMIZED_ID_COLUMNS: tuple[str, ...] = (
    "Id",
    "PATIENT",
    "ENCOUNTER",
    "PAYER",
)

# Codes legally expected on or after death date (death certificates & annual QOL summaries)
POST_MORTEM_ALLOWED_OBS_CODES: frozenset[str] = frozenset(
    {
        "69453-9",  # Cause of Death [US Standard Certificate of Death]
        "QALY",
        "DALY",
        "QOLS",
    }
)

# Clinical reference codes for the primary research question
T2D_SNOMED_CODE: str = "44054006"
HBA1C_LOINC_CODE: str = "4548-4"
METFORMIN_GENERIC: str = "metformin"
HBA1C_THRESHOLD_PCT: float = 5.7
ADULT_MIN_AGE_YEARS: int = 18
