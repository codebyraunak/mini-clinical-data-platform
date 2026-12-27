"""Privacy-preserving aggregate-only clinical query engine with persisted global Query Privacy Firewall.

Enforces:
1. Aggregate-only counts over diagnosis, medication, and lab filters (extra fields forbidden).
2. Small-cell suppression: refuses any cohort count below k=10 (including 0).
3. One shared global query history persisted beside DuckDB (cross-platform file locking for
   Linux/macOS/Windows; survives server restarts & separate CLI calls; never silently evicts):
   - Pre-registers the primary headline research cohort so earlier queries cannot block it.
   - Complement-to-universe disclosure guard: blocks queries leaving 1..(k-1) patients out of N.
   - Pairwise differencing & 3-query triangulation guard: blocks sequential queries whose set
     difference isolates 1..(k-1) patients across all clients.
4. Non-PII persisted query audit log recording allowed and blocked attempts for the Privacy Center.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

import duckdb
from pydantic import BaseModel, ConfigDict, Field, model_validator

from clinical_platform import __version__
from clinical_platform.config import (
    ADULT_MIN_AGE_YEARS,
    HBA1C_LOINC_CODE,
    HBA1C_THRESHOLD_PCT,
    METFORMIN_GENERIC,
    SMALL_CELL_THRESHOLD,
    T2D_SNOMED_CODE,
)

ComparisonOp = Literal[">", ">=", "<", "<=", "="]
RelativeTiming = Literal["any", "after", "on_or_after", "before"]
DecisionStatus = Literal[
    "OK",
    "SUPPRESSED_SMALL_CELL",
    "BLOCKED_COMPLEMENT_DISCLOSURE",
    "BLOCKED_DIFFERENCING_RISK",
    "BLOCKED_HISTORY_CAPACITY",
    "BLOCKED_STATE_ERROR",
]

_ALLOWED_SQL_OPS: dict[str, str] = {
    ">": ">",
    ">=": ">=",
    "<": "<",
    "<=": "<=",
    "=": "=",
}


@contextlib.contextmanager
def cross_platform_file_lock(lock_path: Path, timeout_seconds: float = 10.0) -> Iterator[None]:
    """Acquire an exclusive inter-process file lock on POSIX (fcntl) or Windows (msvcrt)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock_fh:
        if fcntl is not None:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        elif msvcrt is not None:  # pragma: no cover - Windows
            # Ensure at least 1 byte exists for byte-range locking
            lock_fh.seek(0, os.SEEK_END)
            if lock_fh.tell() == 0:
                lock_fh.write(b"\0")
                lock_fh.flush()
            deadline = time.monotonic() + timeout_seconds
            acquired = False
            while True:
                try:
                    lock_fh.seek(0)
                    msvcrt.locking(lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out acquiring file lock: {lock_path}")
                    time.sleep(0.01)
            try:
                yield
            finally:
                if acquired:
                    lock_fh.seek(0)
                    msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:  # pragma: no cover - exotic platform fallback
            yield


def _escape_like_pattern(term: str) -> str:
    """Escape SQL LIKE wildcard characters so user text matches literally."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class DiagnosisFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snomed_code: str | None = Field(default=None, max_length=64, description="Exact SNOMED CT code, e.g. '44054006'")
    description_contains: str | None = Field(
        default=None, max_length=120, description="Case-insensitive substring match on condition description"
    )

    @model_validator(mode="after")
    def _at_least_one(self) -> "DiagnosisFilter":
        if not (self.snomed_code and self.snomed_code.strip()) and not (
            self.description_contains and self.description_contains.strip()
        ):
            raise ValueError("DiagnosisFilter requires snomed_code or description_contains")
        return self


class MedicationFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    generic_name: str | None = Field(
        default=None, max_length=120, description="Normalized generic active ingredient, e.g. 'metformin'"
    )
    rxnorm_code: str | None = Field(default=None, max_length=64, description="Exact RxNorm code, e.g. '860975'")
    min_age_at_first_start: int | None = Field(default=None, ge=0, le=130)
    max_age_at_first_start: int | None = Field(default=None, ge=0, le=130)

    @model_validator(mode="after")
    def _validate(self) -> "MedicationFilter":
        if not (self.generic_name and self.generic_name.strip()) and not (
            self.rxnorm_code and self.rxnorm_code.strip()
        ):
            raise ValueError("MedicationFilter requires generic_name or rxnorm_code")
        if (
            self.min_age_at_first_start is not None
            and self.max_age_at_first_start is not None
            and self.max_age_at_first_start < self.min_age_at_first_start
        ):
            raise ValueError("max_age_at_first_start cannot be less than min_age_at_first_start")
        return self


class LabFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    loinc_code: str = Field(..., min_length=1, max_length=64, description="LOINC observation code, e.g. '4548-4'")
    operator: ComparisonOp = Field(default=">", description="Comparison operator against canonical value")
    value: float = Field(..., description="Threshold value in canonical lab units")
    relative_to_first_medication: RelativeTiming = Field(
        default="any",
        description="Timing relative to earliest medication start date ('after' means strictly later calendar day)",
    )


class CohortQuery(BaseModel):
    """Structured aggregate cohort count request (diagnosis, medication, and lab filters only)."""

    model_config = ConfigDict(extra="forbid")

    diagnosis: DiagnosisFilter | None = None
    medication: MedicationFilter | None = None
    lab: LabFilter | None = None

    @model_validator(mode="after")
    def _validate_cross_filters(self) -> "CohortQuery":
        if (
            self.lab is not None
            and self.lab.relative_to_first_medication != "any"
            and self.medication is None
        ):
            raise ValueError(
                "lab.relative_to_first_medication requires a medication filter to establish the reference date"
            )
        return self

    def human_summary(self) -> str:
        """Render a concise, non-PII human-readable summary of clinical filters."""
        parts: list[str] = []
        if self.diagnosis is not None:
            dx_bits = []
            if self.diagnosis.snomed_code:
                dx_bits.append(f"SNOMED {self.diagnosis.snomed_code.strip()}")
            if self.diagnosis.description_contains:
                dx_bits.append(f"dx~'{self.diagnosis.description_contains.strip()}'")
            parts.append("Diagnosis(" + ", ".join(dx_bits) + ")")
        if self.medication is not None:
            med_bits = []
            if self.medication.generic_name:
                med_bits.append(self.medication.generic_name.strip().lower())
            if self.medication.rxnorm_code:
                med_bits.append(f"RxNorm {self.medication.rxnorm_code.strip()}")
            if self.medication.min_age_at_first_start is not None:
                med_bits.append(f"age>={self.medication.min_age_at_first_start}")
            if self.medication.max_age_at_first_start is not None:
                med_bits.append(f"age<={self.medication.max_age_at_first_start}")
            parts.append("Medication(" + ", ".join(med_bits) + ")")
        if self.lab is not None:
            timing = f", {self.lab.relative_to_first_medication} 1st med" if self.lab.relative_to_first_medication != "any" else ""
            parts.append(f"Lab({self.lab.loinc_code.strip()} {self.lab.operator} {self.lab.value}{timing})")
        return " AND ".join(parts) if parts else "All admitted patients"


class CohortCompareRequest(BaseModel):
    """Compare two clinical cohorts side-by-side through the same global privacy firewall."""

    model_config = ConfigDict(extra="forbid")

    label_a: str = Field(default="Cohort A", min_length=1, max_length=80)
    cohort_a: CohortQuery
    label_b: str = Field(default="Cohort B", min_length=1, max_length=80)
    cohort_b: CohortQuery


@dataclass(frozen=True)
class QueryDecision:
    """Privacy-checked aggregate count outcome."""

    allowed: bool
    status: DecisionStatus
    patient_count: int | None
    threshold: int
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "status": self.status,
            "patient_count": self.patient_count,
            "privacy_threshold": self.threshold,
            "message": self.message,
        }


class QueryPrivacyFirewall:
    """Global privacy guard persisted beside DuckDB and shared across restarts and CLI calls.

    Stores only opaque integer-index hex bitmasks, never patient IDs, PII, or filter text.
    Never silently evicts previously disclosed cohorts: fails closed on capacity or corruption.
    """

    def __init__(
        self,
        *,
        threshold: int = SMALL_CELL_THRESHOLD,
        universe_size: int = 0,
        max_history: int = 2048,
        state_path: Path | None = None,
        build_id: str = "",
    ) -> None:
        self.threshold = threshold
        self.universe_size = universe_size
        self.max_history = max_history
        self.state_path = state_path
        self.lock_path = state_path.with_suffix(".lock") if state_path is not None else None
        self.build_id = build_id
        self._lock = threading.Lock()
        self._history: list[int] = []
        self._pinned_count: int = 0
        self._state_corrupted: bool = False
        with self._locked_state():
            self._load_from_disk_unlocked()

    @contextlib.contextmanager
    def _locked_state(self) -> Iterator[None]:
        with self._lock:
            if self.lock_path is None:
                yield
                return
            with cross_platform_file_lock(self.lock_path):
                yield

    def _load_from_disk_unlocked(self) -> None:
        self._state_corrupted = False
        if self.state_path is None or not self.state_path.is_file():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("history_hex", []), list):
                self._state_corrupted = True
                return
            if data.get("build_id", "") != self.build_id:
                self._history = []
                self._pinned_count = 0
                return
            raw_hex = data.get("history_hex", [])
            parsed: list[int] = []
            for h in raw_hex:
                if not isinstance(h, str):
                    self._state_corrupted = True
                    return
                parsed.append(int(h, 16))
            self._history = parsed
            pinned = int(data.get("pinned_count", 0))
            self._pinned_count = max(0, min(pinned, len(self._history)))
        except (OSError, ValueError, TypeError):
            self._state_corrupted = True

    def _save_to_disk_unlocked(self) -> None:
        if self.state_path is None:
            return
        payload = {
            "version": 1,
            "build_id": self.build_id,
            "pinned_count": self._pinned_count,
            "history_hex": [format(m, "x") for m in self._history],
        }
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".qh_", suffix=".tmp", dir=str(self.state_path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.state_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    @property
    def recorded_query_count(self) -> int:
        with self._locked_state():
            self._load_from_disk_unlocked()
            return len(self._history)

    def seed_pinned(self, member_mask: int) -> bool:
        """Pre-register a canonical cohort (e.g. headline research question) in global history."""
        count = member_mask.bit_count()
        if count < self.threshold:
            return False
        if self.universe_size >= self.threshold and 0 < (self.universe_size - count) < self.threshold:
            return False

        with self._locked_state():
            self._load_from_disk_unlocked()
            if self._state_corrupted:
                return False
            if member_mask in self._history:
                idx = self._history.index(member_mask)
                if idx < self._pinned_count:
                    return True
                self._history.pop(idx)
            if len(self._history) >= self.max_history:
                return False
            self._history.insert(0, member_mask)
            self._pinned_count = min(self._pinned_count + 1, self.max_history)
            self._save_to_disk_unlocked()
            return True

    def check_and_record(self, member_mask: int) -> QueryDecision:
        count = member_mask.bit_count()

        # 1. Small-cell suppression floor (including 0 to prevent presence/absence probing)
        if count < self.threshold:
            return QueryDecision(
                allowed=False,
                status="SUPPRESSED_SMALL_CELL",
                patient_count=None,
                threshold=self.threshold,
                message=(
                    f"Query refused: cohort count is below the privacy threshold (k={self.threshold}). "
                    "Counts under 10 (including 0) are suppressed to prevent singling out individuals."
                ),
            )

        # 2. Complement-to-universe guard (blocks queries excluding 1..(k-1) from total population N)
        if self.universe_size >= self.threshold:
            excluded = self.universe_size - count
            if 0 < excluded < self.threshold:
                return QueryDecision(
                    allowed=False,
                    status="BLOCKED_COMPLEMENT_DISCLOSURE",
                    patient_count=None,
                    threshold=self.threshold,
                    message=(
                        f"Query refused: excluding fewer than {self.threshold} patients from the total "
                        "population would reveal excluded individuals by subtraction."
                    ),
                )

        # 3. Persisted global pairwise differencing & 3-query triangulation guard (fail-closed)
        with self._locked_state():
            self._load_from_disk_unlocked()
            if self._state_corrupted:
                return QueryDecision(
                    allowed=False,
                    status="BLOCKED_STATE_ERROR",
                    patient_count=None,
                    threshold=self.threshold,
                    message=(
                        "Query refused: persisted privacy history file could not be verified. "
                        "Failing closed until the database is rebuilt."
                    ),
                )

            for prev in self._history:
                if prev == member_mask:
                    return QueryDecision(
                        allowed=True,
                        status="OK",
                        patient_count=count,
                        threshold=self.threshold,
                        message="Aggregate cohort count meets privacy threshold.",
                    )

            for prev in self._history:
                sym_diff = (prev ^ member_mask).bit_count()
                added = (member_mask & ~prev).bit_count()
                removed = (prev & ~member_mask).bit_count()
                if (
                    (0 < sym_diff < self.threshold)
                    or (added == 0 and 0 < removed < self.threshold)
                    or (removed == 0 and 0 < added < self.threshold)
                ):
                    return QueryDecision(
                        allowed=False,
                        status="BLOCKED_DIFFERENCING_RISK",
                        patient_count=None,
                        threshold=self.threshold,
                        message=(
                            "Query refused: comparing this result with a previously answered query "
                            f"would isolate fewer than {self.threshold} patients."
                        ),
                    )

            recent = self._history[: self._pinned_count] + self._history[self._pinned_count :][-24:]
            for i in range(len(recent)):
                s_a = recent[i]
                for j in range(i + 1, len(recent)):
                    s_b = recent[j]
                    union_ab = s_a | s_b
                    if (
                        ((union_ab & ~member_mask) == 0 and 0 < (member_mask & ~union_ab).bit_count() < self.threshold)
                        or ((member_mask & ~union_ab) == 0 and 0 < (union_ab & ~member_mask).bit_count() < self.threshold)
                    ):
                        return QueryDecision(
                            allowed=False,
                            status="BLOCKED_DIFFERENCING_RISK",
                            patient_count=None,
                            threshold=self.threshold,
                            message=(
                                "Query refused: combining this result with previously answered queries "
                                f"would triangulate fewer than {self.threshold} patients."
                            ),
                        )
                    for base, target in ((s_a, s_b), (s_b, s_a)):
                        union_bm = base | member_mask
                        if (
                            ((union_bm & ~target) == 0 and 0 < (target & ~union_bm).bit_count() < self.threshold)
                            or ((target & ~union_bm) == 0 and 0 < (union_bm & ~target).bit_count() < self.threshold)
                        ):
                            return QueryDecision(
                                allowed=False,
                                status="BLOCKED_DIFFERENCING_RISK",
                                patient_count=None,
                                threshold=self.threshold,
                                message=(
                                    "Query refused: combining this result with previously answered queries "
                                    f"would triangulate fewer than {self.threshold} patients."
                                ),
                            )

            if len(self._history) >= self.max_history:
                return QueryDecision(
                    allowed=False,
                    status="BLOCKED_HISTORY_CAPACITY",
                    patient_count=None,
                    threshold=self.threshold,
                    message=(
                        f"Query refused: global privacy history reached its safe ceiling ({self.max_history} unique cohorts). "
                        "Older disclosures are never silently evicted."
                    ),
                )

            self._history.append(member_mask)
            self._save_to_disk_unlocked()

        return QueryDecision(
            allowed=True,
            status="OK",
            patient_count=count,
            threshold=self.threshold,
            message="Aggregate cohort count meets privacy threshold.",
        )


class QueryAuditLog:
    """Persisted non-PII JSONL audit log of aggregate query outcomes (including blocked attempts)."""

    def __init__(self, log_path: Path | None, *, build_id: str = "", max_entries: int = 500) -> None:
        self.log_path = log_path
        self.lock_path = log_path.with_suffix(".lock") if log_path is not None else None
        self.build_id = build_id
        self.max_entries = max_entries
        self._lock = threading.Lock()

    def record(
        self,
        *,
        source: str,
        filter_summary: str,
        decision: QueryDecision,
    ) -> None:
        if self.log_path is None or self.lock_path is None:
            return
        entry = {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "build_id": self.build_id,
            "source": source,
            "allowed": decision.allowed,
            "status": decision.status,
            "filter_summary": filter_summary[:240],
            "disclosed_count": decision.patient_count if decision.allowed else None,
        }
        with self._lock:
            with cross_platform_file_lock(self.lock_path):
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.log_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(entry) + "\n")

    def summarize(self, limit: int = 40) -> dict[str, Any]:
        if self.log_path is None or self.lock_path is None or not self.log_path.is_file():
            return {
                "total_queries": 0,
                "allowed_count": 0,
                "blocked_count": 0,
                "blocked_by_status": {},
                "recent_events": [],
            }
        entries: list[dict[str, Any]] = []
        with self._lock:
            with cross_platform_file_lock(self.lock_path):
                try:
                    for line in self.log_path.read_text(encoding="utf-8").splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        obj = json.loads(line)
                        if isinstance(obj, dict) and obj.get("build_id", "") == self.build_id:
                            entries.append(obj)
                except (OSError, json.JSONDecodeError):
                    entries = []

        allowed_count = sum(1 for e in entries if e.get("allowed"))
        blocked_entries = [e for e in entries if not e.get("allowed")]
        blocked_by_status: dict[str, int] = {}
        for e in blocked_entries:
            st = str(e.get("status", "UNKNOWN"))
            blocked_by_status[st] = blocked_by_status.get(st, 0) + 1

        recent = [
            {
                "timestamp_utc": e.get("timestamp_utc"),
                "source": e.get("source"),
                "allowed": bool(e.get("allowed")),
                "status": e.get("status"),
                "filter_summary": e.get("filter_summary"),
                "disclosed_count": e.get("disclosed_count"),
            }
            for e in reversed(entries[-limit:])
        ]
        return {
            "total_queries": len(entries),
            "allowed_count": allowed_count,
            "blocked_count": len(blocked_entries),
            "blocked_by_status": blocked_by_status,
            "recent_events": recent,
        }


class ClinicalQueryEngine:
    """Read-only aggregate query service backed by the cleaned DuckDB clinical database."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        small_cell_threshold: int = SMALL_CELL_THRESHOLD,
        history_path: str | Path | None = None,
        max_history: int = 2048,
    ) -> None:
        self.db_path = Path(db_path).resolve()
        if not self.db_path.is_file():
            raise FileNotFoundError(f"Clinical database not found: {self.db_path}")
        self.threshold = small_cell_threshold
        self._patient_index = self._load_opaque_patient_index()
        meta = self.get_metadata()
        self.build_id = meta.get("build_id", "")
        resolved_history = (
            Path(history_path).resolve()
            if history_path is not None
            else self.db_path.parent / f"{self.db_path.name}.query_history.json"
        )
        self.privacy_firewall = QueryPrivacyFirewall(
            threshold=small_cell_threshold,
            universe_size=len(self._patient_index),
            max_history=max_history,
            state_path=resolved_history,
            build_id=self.build_id,
        )
        self.audit_log = QueryAuditLog(
            self.db_path.parent / f"{self.db_path.name}.query_audit.jsonl",
            build_id=self.build_id,
        )
        self._seed_headline_cohort()

    @property
    def universe_size(self) -> int:
        return len(self._patient_index)

    @staticmethod
    def _headline_query() -> CohortQuery:
        return CohortQuery(
            diagnosis=DiagnosisFilter(snomed_code=T2D_SNOMED_CODE),
            medication=MedicationFilter(
                generic_name=METFORMIN_GENERIC,
                min_age_at_first_start=ADULT_MIN_AGE_YEARS,
            ),
            lab=LabFilter(
                loinc_code=HBA1C_LOINC_CODE,
                operator=">",
                value=HBA1C_THRESHOLD_PCT,
                relative_to_first_medication="after",
            ),
        )

    def _seed_headline_cohort(self) -> None:
        """Pre-register the headline research cohort so earlier queries cannot block it."""
        headline_mask = self._matching_patient_mask(self._headline_query())
        self.privacy_firewall.seed_pinned(headline_mask)

    def _connect(self) -> duckdb.DuckDBPyConnection:
        return duckdb.connect(str(self.db_path), read_only=True)

    def _load_opaque_patient_index(self) -> dict[str, int]:
        """Map pseudonymous patient_ids to compact in-memory integers for fast set differencing."""
        with self._connect() as con:
            rows = con.execute("SELECT patient_id FROM patients ORDER BY patient_id").fetchall()
        return {pid: i for i, (pid,) in enumerate(rows)}

    def _matching_patient_mask(self, query: CohortQuery) -> int:
        """Execute a strictly parameterized SQL query returning an opaque integer membership bitmask."""
        ctes: list[str] = []
        joins: list[str] = []
        params: list[Any] = []

        if query.diagnosis is not None:
            dx = query.diagnosis
            dx_conds: list[str] = []
            if dx.snomed_code and dx.snomed_code.strip():
                dx_conds.append("snomed_code = ?")
                params.append(dx.snomed_code.strip())
            if dx.description_contains and dx.description_contains.strip():
                dx_conds.append("LOWER(description) LIKE LOWER(?) ESCAPE '\\'")
                params.append(f"%{_escape_like_pattern(dx.description_contains.strip())}%")
            ctes.append(
                f"dx_cohort AS (SELECT DISTINCT patient_id FROM conditions WHERE {' AND '.join(dx_conds)})"
            )
            joins.append("INNER JOIN dx_cohort dx ON dx.patient_id = p.patient_id")

        if query.medication is not None:
            med = query.medication
            med_conds: list[str] = []
            if med.generic_name and med.generic_name.strip():
                token = med.generic_name.strip().lower()
                med_conds.append("(generic_name = ? OR instr(ingredient_tokens, ?) > 0)")
                params.append(token)
                params.append(f"|{token}|")
            if med.rxnorm_code and med.rxnorm_code.strip():
                med_conds.append("rxnorm_code = ?")
                params.append(med.rxnorm_code.strip())

            having_conds: list[str] = []
            if med.min_age_at_first_start is not None:
                having_conds.append("ARG_MIN(age_at_start_years, start_date) >= ?")
                params.append(med.min_age_at_first_start)
            if med.max_age_at_first_start is not None:
                having_conds.append("ARG_MIN(age_at_start_years, start_date) <= ?")
                params.append(med.max_age_at_first_start)

            having_sql = f" HAVING {' AND '.join(having_conds)}" if having_conds else ""
            ctes.append(
                f"""med_cohort AS (
                    SELECT
                        patient_id,
                        MIN(start_date) AS first_start_date,
                        ARG_MIN(age_at_start_years, start_date) AS age_at_first_start
                    FROM medications
                    WHERE {' AND '.join(med_conds)}
                    GROUP BY patient_id
                    {having_sql}
                )"""
            )
            joins.append("INNER JOIN med_cohort mc ON mc.patient_id = p.patient_id")

        if query.lab is not None:
            lab = query.lab
            sql_op = _ALLOWED_SQL_OPS[lab.operator]
            if lab.relative_to_first_medication == "any":
                ctes.append(
                    f"""lab_cohort AS (
                        SELECT DISTINCT patient_id
                        FROM observations
                        WHERE loinc_code = ?
                          AND numeric_value IS NOT NULL
                          AND numeric_value {sql_op} ?
                    )"""
                )
            else:
                timing_sql = {
                    "after": "o.obs_date > mc.first_start_date",
                    "on_or_after": "o.obs_date >= mc.first_start_date",
                    "before": "o.obs_date < mc.first_start_date",
                }[lab.relative_to_first_medication]
                ctes.append(
                    f"""lab_cohort AS (
                        SELECT DISTINCT o.patient_id
                        FROM observations o
                        INNER JOIN med_cohort mc ON mc.patient_id = o.patient_id
                        WHERE o.loinc_code = ?
                          AND o.numeric_value IS NOT NULL
                          AND o.numeric_value {sql_op} ?
                          AND {timing_sql}
                    )"""
                )
            params.append(lab.loinc_code.strip())
            params.append(lab.value)
            joins.append("INNER JOIN lab_cohort lc ON lc.patient_id = p.patient_id")

        with_sql = f"WITH {', '.join(ctes)} " if ctes else ""
        join_sql = " ".join(joins)
        sql = f"{with_sql}SELECT DISTINCT p.patient_id FROM patients p {join_sql}"

        with self._connect() as con:
            rows = con.execute(sql, params).fetchall()

        mask = 0
        for (pid,) in rows:
            idx = self._patient_index.get(pid)
            if idx is not None:
                mask |= 1 << idx
        return mask

    def query_cohort(
        self,
        query: CohortQuery,
        *,
        source: str = "cohort_query",
        record_audit: bool = True,
    ) -> dict[str, Any]:
        """Run a privacy-checked aggregate cohort count against the persisted global history."""
        member_mask = self._matching_patient_mask(query)
        decision = self.privacy_firewall.check_and_record(member_mask)
        summary = query.human_summary()
        if record_audit:
            self.audit_log.record(source=source, filter_summary=summary, decision=decision)
        result = decision.to_dict()
        result["filters"] = query.model_dump(exclude_none=True)
        result["explainable_summary"] = summary
        return result

    def answer_primary_research_question(self) -> dict[str, Any]:
        """Answer the headline clinical research question with a privacy-checked cohort funnel."""
        stages = [
            ("total_patients", "All admitted patients in clean dataset", CohortQuery()),
            (
                "type2_diabetes",
                f"Diagnosed with Type 2 diabetes (SNOMED {T2D_SNOMED_CODE}, any date)",
                CohortQuery(diagnosis=DiagnosisFilter(snomed_code=T2D_SNOMED_CODE)),
            ),
            (
                "t2d_and_metformin",
                f"Type 2 diabetes + any {METFORMIN_GENERIC} prescription",
                CohortQuery(
                    diagnosis=DiagnosisFilter(snomed_code=T2D_SNOMED_CODE),
                    medication=MedicationFilter(generic_name=METFORMIN_GENERIC),
                ),
            ),
            (
                "t2d_metformin_age_18_plus",
                f"Aged >= {ADULT_MIN_AGE_YEARS} at earliest {METFORMIN_GENERIC} START date",
                CohortQuery(
                    diagnosis=DiagnosisFilter(snomed_code=T2D_SNOMED_CODE),
                    medication=MedicationFilter(
                        generic_name=METFORMIN_GENERIC,
                        min_age_at_first_start=ADULT_MIN_AGE_YEARS,
                    ),
                ),
            ),
            (
                "final_cohort",
                f"At least one HbA1c (LOINC {HBA1C_LOINC_CODE}) > {HBA1C_THRESHOLD_PCT}% on a strictly later day",
                self._headline_query(),
            ),
        ]

        final_stage_id, final_label, final_query = stages[-1]
        final_result = self.query_cohort(final_query, source="research_question", record_audit=False)

        funnel: list[dict[str, Any]] = []
        for stage_id, label, q in stages[:-1]:
            res = self.query_cohort(q, source="research_question", record_audit=False)
            funnel.append(
                {
                    "stage": stage_id,
                    "label": label,
                    "allowed": res["allowed"],
                    "status": res["status"],
                    "patient_count": res["patient_count"],
                }
            )
        funnel.append(
            {
                "stage": final_stage_id,
                "label": final_label,
                "allowed": final_result["allowed"],
                "status": final_result["status"],
                "patient_count": final_result["patient_count"],
            }
        )

        meta = self.get_metadata()
        date_shift_proof = json.loads(meta["date_shift_proof_json"]) if "date_shift_proof_json" in meta else None
        return {
            "question": (
                "How many patients aged 18 or over when they started metformin, with type 2 diabetes, "
                "had at least one HbA1c above 5.7% after their first metformin date?"
            ),
            "answer": final_result["patient_count"],
            "allowed": final_result["allowed"],
            "status": final_result["status"],
            "privacy_threshold": self.threshold,
            "date_shift_enabled": meta.get("date_shift_enabled") == "true",
            "date_shift_proof": date_shift_proof,
            "funnel": funnel,
        }

    def get_bonuses_summary(self) -> dict[str, Any]:
        """Return structured proof & status for both optional tie-breaker bonus features."""
        meta = self.get_metadata()
        date_shift_proof = json.loads(meta.get("date_shift_proof_json", "{}"))
        return {
            "bonus_1_date_shifting": {
                "title": "Consistent Per-Patient Date Shifting with Verified Invariance Proof",
                "proof": date_shift_proof,
                "design_note": (
                    "Each patient receives a deterministic HMAC-derived non-zero day offset in [-180, +180] "
                    "applied uniformly across all four tables. Exact integer age_at_event_years is computed "
                    "from unshifted dates prior to shifting, and all day intervals and age checksums are "
                    "verified against DuckDB."
                ),
            },
            "bonus_2_privacy_firewall": {
                "title": "Persisted Global Clinical Query Privacy Firewall",
                "origin": (
                    "Motivated by real cohort-discovery systems (i2b2 / TriNetX) and Requirement 4: "
                    "a standalone k>=10 check can be bypassed by subtracting two overlapping clinical queries "
                    "or querying a complement close to the population total. Persisting one global server-side "
                    "history beside DuckDB prevents header rotation, server restarts, and separate CLI runs "
                    "from resetting the guard, while pre-registering the headline cohort protects it from "
                    "being blocked by earlier ad-hoc queries."
                ),
                "guardrails": [
                    f"Small-cell suppression floor (k >= {self.threshold}, including 0)",
                    f"Complement-to-universe disclosure guard (blocks queries excluding 1..{self.threshold - 1} of N)",
                    f"Persisted global pairwise differencing & 3-query triangulation guard (blocks differences < {self.threshold})",
                    "No silent history eviction (fails closed on capacity or state corruption)",
                    "Headline research cohort pre-registered so earlier queries cannot block it",
                    "Clinical-only query surface with extra='forbid' (no demographic/PII fields accepted)",
                ],
                "global_queries_recorded": self.privacy_firewall.recorded_query_count,
                "history_capacity": self.privacy_firewall.max_history,
                "history_persisted": self.privacy_firewall.state_path is not None,
            },
        }

    def get_metadata(self) -> dict[str, str]:
        with self._connect() as con:
            rows = con.execute("SELECT key, value FROM pipeline_metadata").fetchall()
        return {k: v for k, v in rows}

    def get_audit_summary(self) -> dict[str, Any]:
        """Return full non-identifying ETL audit report."""
        with self._connect() as con:
            meta = dict(con.execute("SELECT key, value FROM pipeline_metadata").fetchall())
            norm_rows = con.execute(
                """
                SELECT table_name, rule_name, action, rows_affected, description
                FROM normalization_audit
                ORDER BY table_name, rows_affected DESC, rule_name
                """
            ).fetchall()
            q_summary = con.execute(
                """
                SELECT source_table, disposition, rule_code, reason, COUNT(*) AS row_count
                FROM quarantine_log
                GROUP BY source_table, disposition, rule_code, reason
                ORDER BY row_count DESC, source_table, rule_code
                """
            ).fetchall()
            q_samples = con.execute(
                """
                SELECT source_table, source_row_num, row_fingerprint, disposition, rule_code, reason, non_pii_context
                FROM quarantine_log
                LIMIT 25
                """
            ).fetchall()
            warnings = con.execute(
                "SELECT warning_code, table_name, detail FROM data_quality_warnings"
            ).fetchall()

        return {
            "schema_version": meta.get("schema_version", __version__),
            "date_shift_enabled": meta.get("date_shift_enabled") == "true",
            "small_cell_threshold": int(meta.get("small_cell_threshold", str(self.threshold))),
            "elapsed_seconds": float(meta.get("elapsed_seconds", "0")),
            "tables": json.loads(meta.get("table_summaries_json", "{}")),
            "privacy_audit": json.loads(meta.get("privacy_audit_json", "{}")),
            "date_shift_proof": json.loads(meta.get("date_shift_proof_json", "{}")),
            "data_quality_score": json.loads(meta.get("data_quality_score_json", "{}")),
            "normalization_rules": [
                {
                    "table_name": r[0],
                    "rule_name": r[1],
                    "action": r[2],
                    "rows_affected": int(r[3]),
                    "description": r[4],
                }
                for r in norm_rows
            ],
            "quarantine_summary": [
                {
                    "source_table": r[0],
                    "disposition": r[1],
                    "rule_code": r[2],
                    "reason": r[3],
                    "row_count": int(r[4]),
                }
                for r in q_summary
            ],
            "quarantine_samples_non_pii": [
                {
                    "source_table": r[0],
                    "source_row_num": int(r[1]),
                    "row_fingerprint": r[2],
                    "disposition": r[3],
                    "rule_code": r[4],
                    "reason": r[5],
                    "non_pii_context": r[6],
                }
                for r in q_samples
            ],
            "data_quality_warnings": [
                {"warning_code": w[0], "table_name": w[1], "detail": w[2]} for w in warnings
            ],
        }

    def get_catalog(self, limit: int = 25) -> dict[str, Any]:
        """Return safe aggregate-only lookup catalog (strictly items with >= k distinct patients and complement safe)."""
        n_total = self.universe_size
        with self._connect() as con:
            diagnoses = con.execute(
                """
                SELECT snomed_code, ANY_VALUE(description) AS description, COUNT(DISTINCT patient_id) AS n
                FROM conditions
                GROUP BY snomed_code
                HAVING COUNT(DISTINCT patient_id) >= ?
                   AND (? - COUNT(DISTINCT patient_id) = 0 OR ? - COUNT(DISTINCT patient_id) >= ?)
                ORDER BY n DESC
                LIMIT ?
                """,
                [self.threshold, n_total, n_total, self.threshold, limit],
            ).fetchall()
            medications = con.execute(
                """
                SELECT generic_name, COUNT(DISTINCT patient_id) AS n
                FROM medications
                GROUP BY generic_name
                HAVING COUNT(DISTINCT patient_id) >= ?
                   AND (? - COUNT(DISTINCT patient_id) = 0 OR ? - COUNT(DISTINCT patient_id) >= ?)
                ORDER BY n DESC
                LIMIT ?
                """,
                [self.threshold, n_total, n_total, self.threshold, limit],
            ).fetchall()
            labs = con.execute(
                """
                SELECT loinc_code, ANY_VALUE(description) AS description,
                       ANY_VALUE(canonical_unit) AS canonical_unit,
                       COUNT(DISTINCT patient_id) AS n
                FROM observations
                WHERE value_type = 'numeric' AND canonical_unit IS NOT NULL
                GROUP BY loinc_code
                HAVING COUNT(DISTINCT patient_id) >= ?
                   AND (? - COUNT(DISTINCT patient_id) = 0 OR ? - COUNT(DISTINCT patient_id) >= ?)
                ORDER BY n DESC
                LIMIT ?
                """,
                [self.threshold, n_total, n_total, self.threshold, limit],
            ).fetchall()

        return {
            "privacy_threshold": self.threshold,
            "diagnoses": [
                {"snomed_code": r[0], "description": r[1], "patient_count": int(r[2])}
                for r in diagnoses
            ],
            "medications": [
                {"generic_name": r[0], "patient_count": int(r[1])} for r in medications
            ],
            "labs": [
                {
                    "loinc_code": r[0],
                    "description": r[1],
                    "canonical_unit": r[2],
                    "patient_count": int(r[3]),
                }
                for r in labs
            ],
        }
