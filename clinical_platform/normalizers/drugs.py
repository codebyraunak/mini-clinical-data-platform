"""Deterministic generic drug name normalization for RxNorm / Synthea descriptions.

Converts noisy prescription strings (with dosages, Tall-Man lettering, brand names,
pack names, salt forms, and routes of administration) into canonical lowercase
generic active-ingredient names suitable for cohort queries.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

# Brand-only pack names or products whose RxNorm description omits generic names
BRAND_TO_GENERIC: dict[str, tuple[str, ...]] = {
    "jolivette": ("norethindrone",),
    "camila": ("norethindrone",),
    "errin": ("norethindrone",),
    "yaz": ("drospirenone", "ethinyl estradiol"),
    "levora": ("ethinyl estradiol", "levonorgestrel"),
    "seasonique": ("ethinyl estradiol", "levonorgestrel"),
    "trinessa": ("ethinyl estradiol", "norgestimate"),
    "ortho tri-cyclen": ("ethinyl estradiol", "norgestimate"),
    "natazia": ("dienogest", "estradiol valerate"),
    "norinyl": ("ethinyl estradiol", "norethindrone"),
    "estrostep fe": ("ethinyl estradiol", "norethindrone"),
    "mirena": ("levonorgestrel",),
    "kyleena": ("levonorgestrel",),
    "liletta": ("levonorgestrel",),
    "nuvaring": ("ethinyl estradiol", "etonogestrel"),
    "verzenio": ("abemaciclib",),
    "pulmozyme": ("dornase alfa",),
}

# Known spelling variants / typos observed in RxNorm / Synthea clinical exports
TYPO_CORRECTIONS: tuple[tuple[str, str], ...] = (
    ("hydrocholoride", "hydrochloride"),
    ("hyaluronidase-oysk", "hyaluronidase"),
    ("vitamin b 12", "vitamin b12"),
    ("regular insulin human", "insulin regular human"),
)

# Multi-word inorganic/elemental salts where the anion/cation IS the drug identity
PRESERVE_COMPOUND_NAMES: frozenset[str] = frozenset(
    {
        "ferrous sulfate",
        "calcium carbonate",
        "sodium chloride",
        "potassium chloride",
        "magnesium sulfate",
        "lithium carbonate",
        "sodium bicarbonate",
    }
)

# Leading release-duration / pack-quantity / NDA prefixes before active ingredient
_LEADING_PREFIX_RE = re.compile(
    r"^(?:"
    r"abuse-deterrent\s+|"
    r"nda\d+\s+|"
    r"\d+(?:\.\d+)?\s*(?:hr|h|ml|mg|mcg|unt|actuat|day)\s+|"
    r"\d+hr\s+"
    r")+",
    re.IGNORECASE,
)

# Bracketed brand names e.g. [Humulin], [Tegretol]
_BRACKET_BRAND_RE = re.compile(r"\[[^\]]*\]")

# Strength / concentration expressions that terminate the ingredient name
_STRENGTH_RE = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:/\s*\d+(?:\.\d+)?)?\s*"
    r"(?:mg/ml|mg/actuat|mg/hr|unt/ml|mcg/hr|mcg/ml|mg|mcg|g|ml|l|unt|iu|meq|%|actuat)\b.*$",
    re.IGNORECASE,
)

# Trailing dosage forms when no strength token precedes them (e.g. "24hr nicotine transdermal patch")
_DOSE_FORM_RE = re.compile(
    r"\b(?:"
    r"extended release|delayed release|sustained release|controlled release|"
    r"oral tablet|oral capsule|oral solution|oral suspension|chewable tablet|"
    r"injectable solution|injectable suspension|injection|prefilled syringe|"
    r"metered dose inhaler|dry powder inhaler|inhalant solution|inhalation solution|"
    r"mucosal spray|nasal spray|topical cream|topical ointment|transdermal patch|"
    r"transdermal system|drug implant|intrauterine system|vaginal ring|auto-injector|"
    r"pen injector|day pack|tablet|capsule|patch|cream|solution|suspension"
    r")\b.*$",
    re.IGNORECASE,
)

# Trailing pharmaceutical salt/counterion/formulation modifiers to strip
_SALT_MODIFIERS: tuple[str, ...] = (
    "hydrochloride",
    "hydrobromide",
    "bitartrate",
    "monohydrate",
    "dihydrate",
    "propionate",
    "succinate",
    "maleate",
    "fumarate",
    "tartrate",
    "mesylate",
    "besylate",
    "acetate",
    "sulfate",
    "bromide",
    "citrate",
    "phosphate",
    "sodium",
    "potassium",
    "macrocrystals",
    "modified",
    "porcine",
)

_SALT_RE = re.compile(
    r"(?:\s+(?:" + "|".join(_SALT_MODIFIERS) + r"))+$",
    re.IGNORECASE,
)

# Split multi-ingredient strings on " / " or "/" ONLY between letters (never inside MG/ML)
_MULTI_INGREDIENT_SPLIT_RE = re.compile(r"\s+/\s+|(?<=[a-zA-Z])/(?=[a-zA-Z])")


@dataclass(frozen=True, slots=True)
class DrugNormalizationResult:
    """Normalized generic representation of a medication description."""

    generic_name: str
    ingredients: tuple[str, ...]
    was_normalized: bool
    rule_applied: str


def _clean_single_segment(segment: str) -> str:
    text = re.sub(r"\s+", " ", segment).strip().lower()
    for wrong, right in TYPO_CORRECTIONS:
        text = text.replace(wrong, right)

    # Strip leading quantities / release qualifiers (may repeat e.g. "NDA020503 200 ACTUAT ...")
    text = _LEADING_PREFIX_RE.sub("", text).strip()

    # Strip strength and everything after it
    text = _STRENGTH_RE.sub("", text).strip()

    # Strip trailing dose forms if still present
    text = _DOSE_FORM_RE.sub("", text).strip()

    # Collapse spaces and strip stray punctuation
    text = re.sub(r"[,;:]+$", "", text).strip()
    text = re.sub(r"\s+", " ", text)

    # Keep essential inorganic/elemental compounds intact
    if text in PRESERVE_COMPOUND_NAMES:
        return text

    # Strip pharmaceutical salt suffixes iteratively (e.g. "heparin sodium porcine" -> "heparin")
    stripped = _SALT_RE.sub("", text).strip()
    if stripped and len(stripped) >= 3:
        text = stripped

    # Re-apply typo/canonical cleanup after stripping
    for wrong, right in TYPO_CORRECTIONS:
        text = text.replace(wrong, right)

    return text.strip()


@lru_cache(maxsize=4096)
def normalize_drug_name(raw_description: str | None) -> DrugNormalizationResult:
    """Normalize a raw medication description to canonical generic ingredient(s)."""
    if not raw_description or not raw_description.strip():
        return DrugNormalizationResult("", (), False, "empty")

    raw_clean = re.sub(r"\s+", " ", raw_description).strip()
    lower = raw_clean.lower()

    # 1. Check brand-only product table first (matches prefix like "Jolivette 28 Day Pack")
    for brand, generics in BRAND_TO_GENERIC.items():
        if lower == brand or lower.startswith(brand + " ") or lower.startswith(brand + "("):
            sorted_ing = tuple(sorted(set(generics)))
            canonical = " / ".join(sorted_ing)
            return DrugNormalizationResult(
                generic_name=canonical,
                ingredients=sorted_ing,
                was_normalized=(canonical != raw_clean),
                rule_applied="brand_to_generic_map",
            )

    # 2. Remove bracketed brand tags e.g. "[Humulin]", "[Tegretol]"
    without_brands = _BRACKET_BRAND_RE.sub("", raw_clean).strip()

    # 3. Split multi-ingredient prescriptions without breaking unit slashes like MG/ML
    # First protect unit slashes like "MG/ML", "UNT/ML", "MG/ACTUAT", "MG/HR"
    protected = re.sub(
        r"\b(mg|mcg|g|unt|iu|meq)/(ml|actuat|hr|l)\b",
        r"\1_PER_\2",
        without_brands,
        flags=re.IGNORECASE,
    )
    parts = [p.strip() for p in _MULTI_INGREDIENT_SPLIT_RE.split(protected) if p.strip()]

    ingredients: list[str] = []
    for part in parts:
        restored = part.replace("_PER_", "/")
        cleaned = _clean_single_segment(restored)
        if cleaned:
            ingredients.append(cleaned)

    if not ingredients:
        fallback = lower
        return DrugNormalizationResult(fallback, (fallback,), fallback != raw_clean, "lowercase_fallback")

    unique_sorted = tuple(sorted(set(ingredients)))
    canonical = " / ".join(unique_sorted)
    return DrugNormalizationResult(
        generic_name=canonical,
        ingredients=unique_sorted,
        was_normalized=(canonical != raw_clean),
        rule_applied="rxnorm_generic_strip",
    )
