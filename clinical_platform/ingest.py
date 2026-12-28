"""CSV schema validation, row streaming, deduplication, and zero-PII quarantine/flag logging."""

from __future__ import annotations

import contextlib
import csv
import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from clinical_platform.config import REQUIRED_FILES
from clinical_platform.privacy import PrivacyEngine


@dataclass
class TableSummary:
    """Per-table ingestion, quarantine (rejected), flag (kept-with-repair), and missing-field counts."""

    table: str
    rows_read: int = 0
    rows_admitted: int = 0
    rows_quarantined: int = 0
    rows_flagged: int = 0
    quarantine_by_rule: dict[str, int] = field(default_factory=dict)
    flagged_by_rule: dict[str, int] = field(default_factory=dict)
    missing_by_column: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "table": self.table,
            "rows_read": self.rows_read,
            "rows_admitted": self.rows_admitted,
            "rows_quarantined": self.rows_quarantined,
            "rows_flagged": self.rows_flagged,
            "quarantine_by_rule": self.quarantine_by_rule,
            "flagged_by_rule": self.flagged_by_rule,
            "missing_by_column": self.missing_by_column,
        }


def validate_data_dir(data_dir: Path) -> None:
    """Verify that data_dir contains all four required CSV files, unique non-blank headers, and required columns."""
    if not data_dir.exists() or not data_dir.is_dir():
        raise FileNotFoundError(f"Data directory does not exist: {data_dir}")

    for filename, required_cols in REQUIRED_FILES.items():
        path = data_dir / filename
        if not path.is_file():
            raise FileNotFoundError(f"Missing required CSV file: {path}")
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            header = next(csv.reader(handle), None)
            if not header:
                raise ValueError(f"CSV file is empty: {path}")
            seen_cols: set[str] = set()
            duplicates: list[str] = []
            for raw_col in header:
                col_name = raw_col.strip()
                if not col_name:
                    raise ValueError(f"{filename} contains a blank column header")
                if col_name in seen_cols:
                    duplicates.append(col_name)
                seen_cols.add(col_name)
            if duplicates:
                raise ValueError(f"{filename} contains duplicate column headers: {sorted(set(duplicates))}")
            missing = [col for col in required_cols if col not in seen_cols]
            if missing:
                raise ValueError(f"{filename} is missing required columns: {missing}")


def row_digest(row: list[str]) -> bytes:
    """Compute a 128-bit digest of a whitespace-trimmed CSV row for low-memory exact deduplication."""
    return hashlib.blake2b("\x1f".join(cell.strip() for cell in row).encode("utf-8"), digest_size=16).digest()


class QuarantineSink:
    """Logs rejected rows (REJECTED) and repaired/kept rows (FLAGGED_KEPT) with zero PII."""

    def __init__(self, path: Path, privacy: PrivacyEngine, summaries: dict[str, TableSummary]) -> None:
        self._path = path
        self._privacy = privacy
        self._summaries = summaries
        self._file = None
        self._writer = None

    def __enter__(self) -> "QuarantineSink":
        self._file = self._path.open("w", encoding="utf-8", newline="")
        self._writer = csv.writer(self._file)
        self._writer.writerow(
            [
                "source_table",
                "source_row_num",
                "row_fingerprint",
                "disposition",
                "rule_code",
                "reason",
                "non_pii_context",
            ]
        )
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._file is not None:
            self._file.close()

    def record(
        self,
        table: str,
        row_num: int,
        raw_row: list[str],
        rule_code: str,
        reason: str,
        context: str = "",
    ) -> None:
        """Record a rejected/removed row (not admitted to the clean clinical table)."""
        assert self._writer is not None
        summary = self._summaries[table]
        summary.rows_quarantined += 1
        summary.quarantine_by_rule[rule_code] = summary.quarantine_by_rule.get(rule_code, 0) + 1
        fingerprint = self._privacy.row_fingerprint(table, row_num, tuple(raw_row))
        self._writer.writerow([table, row_num, fingerprint, "REJECTED", rule_code, reason, context])

    def flag(
        self,
        table: str,
        row_num: int,
        raw_row: list[str],
        rule_code: str,
        reason: str,
        context: str = "",
    ) -> None:
        """Log a non-destructive repair flag for a row kept with a valid primary field."""
        assert self._writer is not None
        summary = self._summaries[table]
        summary.rows_flagged += 1
        summary.flagged_by_rule[rule_code] = summary.flagged_by_rule.get(rule_code, 0) + 1
        fingerprint = self._privacy.row_fingerprint(table, row_num, tuple(raw_row))
        self._writer.writerow([table, row_num, fingerprint, "FLAGGED_KEPT", rule_code, reason, context])


@contextlib.contextmanager
def iter_deduplicated_rows(
    csv_path: Path,
    table_name: str,
    summaries: dict[str, TableSummary],
    quarantine: QuarantineSink,
) -> Iterator[tuple[dict[str, int], Iterator[tuple[int, list[str]]]]]:
    """Context manager yielding (col_index, row_iterator) with guaranteed file-handle cleanup."""
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        header = [c.strip() for c in next(reader)]
        col_index = {name: i for i, name in enumerate(header)}
        expected_len = len(header)

        def _gen() -> Iterator[tuple[int, list[str]]]:
            seen: set[bytes] = set()
            for row_num, row in enumerate(reader, start=2):
                summaries[table_name].rows_read += 1
                if len(row) != expected_len:
                    quarantine.record(
                        table_name,
                        row_num,
                        row,
                        "MALFORMED_ROW",
                        f"Expected {expected_len} columns, got {len(row)}",
                    )
                    continue
                digest = row_digest(row)
                if digest in seen:
                    quarantine.record(
                        table_name,
                        row_num,
                        row,
                        "EXACT_DUPLICATE",
                        f"Exact duplicate {table_name[:-1]} row removed",
                    )
                    continue
                seen.add(digest)
                yield row_num, row

        yield col_index, _gen()
