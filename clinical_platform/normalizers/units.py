"""Canonical clinical lab unit normalization, conversion, and plausibility checks.

Guarantees one canonical unit per LOINC lab test:
- Applies exact UCUM alias canonicalization (e.g. `[iU]/L` -> `U/L`, `mL/min` -> `mL/min/{1.73_m2}`).
- Applies validated clinical dimensional conversions (e.g. HbA1c IFCC `mmol/mol` -> NGSP `%`,
  Globulin `g/dL` -> `g/L`, Glucose `mmol/L` -> `mg/dL`, Height `in`/`m` -> `cm`, etc.).
- Rejects incompatible units or biologically impossible values with explicit quarantine reasons.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True, slots=True)
class LabUnitRule:
    """Canonical unit definition, converters, and plausible range for a LOINC code."""

    canonical_unit: str
    # Maps lowercased source unit -> (conversion_fn, action_kind)
    # action_kind is one of: "exact", "alias", "converted"
    converters: dict[str, tuple[Callable[[float], float], str]]
    min_plausible: float | None = None
    max_plausible: float | None = None


def _identity(v: float) -> float:
    return v


def _ifcc_to_ngsp_hba1c(mmol_mol: float) -> float:
    """Convert IFCC HbA1c (mmol/mol) to NGSP (%) via master equation."""
    return round((mmol_mol / 10.929) + 2.15, 2)


def _mul(factor: float) -> Callable[[float], float]:
    return lambda v: round(v * factor, 4)


def _f_to_c(f: float) -> float:
    return round((f - 32.0) * 5.0 / 9.0, 2)


# Explicit clinical LOINC unit registry (covers all multi-unit codes in the Coherent
# dataset plus key clinical biomarkers for unseen/adversarial folders)
LOINC_UNIT_RULES: dict[str, LabUnitRule] = {
    # Hemoglobin A1c/Hemoglobin.total in Blood
    "4548-4": LabUnitRule(
        canonical_unit="%",
        converters={
            "%": (_identity, "exact"),
            "percent": (_identity, "alias"),
            "mmol/mol": (_ifcc_to_ngsp_hba1c, "converted"),
        },
        min_plausible=0.5,
        max_plausible=30.0,
    ),
    # Estimated Glomerular Filtration Rate (multi-unit in Coherent dataset)
    "33914-3": LabUnitRule(
        canonical_unit="mL/min/{1.73_m2}",
        converters={
            "ml/min/{1.73_m2}": (_identity, "exact"),
            "ml/min/1.73m2": (_identity, "alias"),
            "ml/min": (_identity, "alias"),
        },
        min_plausible=0.0,
        max_plausible=300.0,
    ),
    # Globulin [Mass/volume] in Serum by calculation (multi-unit in Coherent dataset)
    "10834-0": LabUnitRule(
        canonical_unit="g/L",
        converters={
            "g/l": (_identity, "exact"),
            "g/dl": (_mul(10.0), "converted"),
            "mg/dl": (_mul(0.01), "converted"),
        },
        min_plausible=0.0,
        max_plausible=150.0,
    ),
    # Alkaline phosphatase (multi-unit in Coherent dataset)
    "6768-6": LabUnitRule(
        canonical_unit="U/L",
        converters={
            "u/l": (_identity, "exact"),
            "[iu]/l": (_identity, "alias"),
            "iu/l": (_identity, "alias"),
        },
        min_plausible=0.0,
        max_plausible=5000.0,
    ),
    # Alanine aminotransferase / ALT (multi-unit in Coherent dataset)
    "1742-6": LabUnitRule(
        canonical_unit="U/L",
        converters={
            "u/l": (_identity, "exact"),
            "[iu]/l": (_identity, "alias"),
            "iu/l": (_identity, "alias"),
        },
        min_plausible=0.0,
        max_plausible=10000.0,
    ),
    # Aspartate aminotransferase / AST (multi-unit in Coherent dataset)
    "1920-8": LabUnitRule(
        canonical_unit="U/L",
        converters={
            "u/l": (_identity, "exact"),
            "[iu]/l": (_identity, "alias"),
            "iu/l": (_identity, "alias"),
        },
        min_plausible=0.0,
        max_plausible=10000.0,
    ),
    # Glucose
    "2339-0": LabUnitRule(
        canonical_unit="mg/dL",
        converters={
            "mg/dl": (_identity, "exact"),
            "mmol/l": (_mul(18.0182), "converted"),
        },
        min_plausible=10.0,
        max_plausible=2000.0,
    ),
    "2345-7": LabUnitRule(
        canonical_unit="mg/dL",
        converters={
            "mg/dl": (_identity, "exact"),
            "mmol/l": (_mul(18.0182), "converted"),
        },
        min_plausible=10.0,
        max_plausible=2000.0,
    ),
    # Cholesterol / HDL / LDL / Triglycerides
    "2093-3": LabUnitRule(
        canonical_unit="mg/dL",
        converters={"mg/dl": (_identity, "exact"), "mmol/l": (_mul(38.67), "converted")},
        min_plausible=10.0,
        max_plausible=1500.0,
    ),
    "2085-9": LabUnitRule(
        canonical_unit="mg/dL",
        converters={"mg/dl": (_identity, "exact"), "mmol/l": (_mul(38.67), "converted")},
        min_plausible=0.0,
        max_plausible=300.0,
    ),
    "18262-6": LabUnitRule(
        canonical_unit="mg/dL",
        converters={"mg/dl": (_identity, "exact"), "mmol/l": (_mul(38.67), "converted")},
        min_plausible=0.0,
        max_plausible=1000.0,
    ),
    "2571-8": LabUnitRule(
        canonical_unit="mg/dL",
        converters={"mg/dl": (_identity, "exact"), "mmol/l": (_mul(88.57), "converted")},
        min_plausible=0.0,
        max_plausible=5000.0,
    ),
    # Anthropometrics & Vitals
    "8302-2": LabUnitRule(
        canonical_unit="cm",
        converters={
            "cm": (_identity, "exact"),
            "m": (_mul(100.0), "converted"),
            "in": (_mul(2.54), "converted"),
            "[in_i]": (_mul(2.54), "converted"),
        },
        min_plausible=20.0,
        max_plausible=280.0,
    ),
    "29463-7": LabUnitRule(
        canonical_unit="kg",
        converters={
            "kg": (_identity, "exact"),
            "g": (_mul(0.001), "converted"),
            "lb": (_mul(0.45359237), "converted"),
            "[lb_av]": (_mul(0.45359237), "converted"),
        },
        min_plausible=0.3,
        max_plausible=600.0,
    ),
    "8310-5": LabUnitRule(
        canonical_unit="Cel",
        converters={
            "cel": (_identity, "exact"),
            "c": (_identity, "alias"),
            "[degf]": (_f_to_c, "converted"),
            "f": (_f_to_c, "converted"),
        },
        min_plausible=25.0,
        max_plausible=45.0,
    ),
    "718-7": LabUnitRule(
        canonical_unit="g/dL",
        converters={"g/dl": (_identity, "exact"), "g/l": (_mul(0.1), "converted")},
        min_plausible=1.0,
        max_plausible=30.0,
    ),
}

# Global UCUM alias map applied to numeric LOINC codes without an explicit entry
GLOBAL_UNIT_ALIASES: dict[str, str] = {
    "[iu]/l": "U/L",
    "iu/l": "U/L",
    "degf": "[degF]",
}


_KNOWN_UNIT_TOKENS: frozenset[str] = frozenset(
    {
        "%", "percent", "cm", "m", "in", "kg", "g", "mg", "lb", "c", "f", "cel",
        "pg", "fl", "mmhg", "bpm", "years", "months", "days", "s", "ms", "score",
        "mmol/l", "mmol/mol", "mg/dl", "g/dl", "g/l", "u/l", "iu/l", "[iu]/l",
        "ml/min", "ml/min/1.73m2", "ml/min/{1.73_m2}", "[in_i]", "[lb_av]", "[degf]",
        "{score}", "mm[hg]", "/min", "kg/m2", "10*3/ul", "10*6/ul", "meq/l",
    }
)
# Only allow compact UCUM-like symbolic tokens with NO spaces (rejects names/addresses like "John Smith")
_STRICT_UCUM_SYMBOL_RE = re.compile(r"^[A-Za-z0-9{}\[\]_.\-*^]*[/%{}\[\]*^][A-Za-z0-9/%{}\[\]_.\-*^]{0,19}$")
_SAFE_CODE_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
_SSN_LIKE_RE = re.compile(r"\d{3}-\d{2}-\d{4}")
_UUID_LIKE_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def sanitize_unit_label(raw_unit: str | None) -> str:
    """Return a safe UCUM unit token for logs, redacting prose, names, SSNs, or unexpected text."""
    cleaned = (raw_unit or "").strip()
    if not cleaned:
        return "<blank>"
    if _SSN_LIKE_RE.search(cleaned) or _UUID_LIKE_RE.search(cleaned):
        return "<redacted>"
    if cleaned.lower() in _KNOWN_UNIT_TOKENS:
        return cleaned
    if len(cleaned) <= 20 and " " not in cleaned and _STRICT_UCUM_SYMBOL_RE.match(cleaned):
        return cleaned
    return "<redacted>"


def sanitize_code_label(raw_code: str | None) -> str:
    """Return a safe clinical code token (SNOMED/RxNorm/LOINC) for quarantine context, redacting PII-like text."""
    cleaned = (raw_code or "").strip()
    if not cleaned:
        return "<blank>"
    if _SSN_LIKE_RE.search(cleaned) or _UUID_LIKE_RE.search(cleaned):
        return "<redacted>"
    if _SAFE_CODE_RE.match(cleaned):
        return cleaned
    return "<redacted>"


@dataclass(frozen=True, slots=True)
class UnitNormalizationResult:
    """Result of validating and normalizing an observation value and unit."""

    numeric_value: float | None
    text_value: str | None
    canonical_unit: str | None
    action: str  # "exact", "alias", "converted", "text_passthrough", "rejected"
    error_code: str | None = None
    reason: str | None = None


def normalize_observation_unit(
    loinc_code: str,
    raw_value: str | None,
    raw_unit: str | None,
    obs_type: str | None,
    learned_canonical_units: dict[str, str] | None = None,
) -> UnitNormalizationResult:
    """Validate and normalize an observation's value and unit for its LOINC code."""
    val_str = (raw_value or "").strip()
    unit_str = (raw_unit or "").strip()
    kind = (obs_type or "").strip().lower()

    if not val_str:
        return UnitNormalizationResult(
            None, None, None, "rejected", "MISSING_OBS_VALUE", "Observation VALUE is blank"
        )

    if kind not in ("", "numeric", "text"):
        return UnitNormalizationResult(
            None,
            None,
            None,
            "rejected",
            "INVALID_OBS_TYPE",
            "Observation TYPE must be 'numeric' or 'text'",
        )

    if kind == "text":
        return UnitNormalizationResult(
            numeric_value=None,
            text_value=val_str,
            canonical_unit=unit_str or None,
            action="text_passthrough",
        )

    # Parse numeric value
    try:
        numeric_val = float(val_str)
    except ValueError:
        return UnitNormalizationResult(
            None,
            None,
            None,
            "rejected",
            "NON_NUMERIC_VALUE",
            "Observation marked numeric has non-numeric VALUE",
        )

    if not math.isfinite(numeric_val):
        return UnitNormalizationResult(
            None,
            None,
            None,
            "rejected",
            "NON_FINITE_VALUE",
            "Observation numeric value is NaN or infinite",
        )

    rule = LOINC_UNIT_RULES.get(loinc_code)
    unit_key = unit_str.lower()
    safe_unit = sanitize_unit_label(unit_str)
    safe_loinc = sanitize_code_label(loinc_code)

    if rule is not None:
        if not unit_str:
            return UnitNormalizationResult(
                None,
                None,
                None,
                "rejected",
                "MISSING_LAB_UNIT",
                f"Numeric lab {safe_loinc} is missing required unit (expected {rule.canonical_unit})",
            )
        converter_entry = rule.converters.get(unit_key)
        if converter_entry is None:
            return UnitNormalizationResult(
                None,
                None,
                None,
                "rejected",
                "INCOMPATIBLE_LAB_UNIT",
                f"Unit {safe_unit!r} is incompatible with LOINC {safe_loinc} (expected {rule.canonical_unit})",
            )
        convert_fn, action = converter_entry
        converted = convert_fn(numeric_val)

        if rule.min_plausible is not None and converted < rule.min_plausible:
            return UnitNormalizationResult(
                None,
                None,
                None,
                "rejected",
                "IMPLAUSIBLE_LAB_VALUE",
                f"Normalized value for LOINC {safe_loinc} is below plausible minimum ({rule.min_plausible} {rule.canonical_unit})",
            )
        if rule.max_plausible is not None and converted > rule.max_plausible:
            return UnitNormalizationResult(
                None,
                None,
                None,
                "rejected",
                "IMPLAUSIBLE_LAB_VALUE",
                f"Normalized value for LOINC {safe_loinc} exceeds plausible maximum ({rule.max_plausible} {rule.canonical_unit})",
            )

        return UnitNormalizationResult(
            numeric_value=converted,
            text_value=None,
            canonical_unit=rule.canonical_unit,
            action=action,
        )

    # Unregistered numeric LOINC code: normalize global UCUM aliases & enforce single-unit consistency
    normalized_unit = GLOBAL_UNIT_ALIASES.get(unit_key, unit_str) if unit_str else None
    action = "alias" if (unit_str and normalized_unit != unit_str) else "exact"

    if learned_canonical_units is not None and normalized_unit is not None:
        expected = learned_canonical_units.get(loinc_code)
        if expected is None:
            learned_canonical_units[loinc_code] = normalized_unit
        elif expected != normalized_unit:
            return UnitNormalizationResult(
                None,
                None,
                None,
                "rejected",
                "INCOMPATIBLE_LAB_UNIT",
                f"Unit {safe_unit!r} conflicts with canonical unit {sanitize_unit_label(expected)!r} for LOINC {loinc_code}",
            )

    return UnitNormalizationResult(
        numeric_value=numeric_val,
        text_value=None,
        canonical_unit=normalized_unit,
        action=action,
    )
