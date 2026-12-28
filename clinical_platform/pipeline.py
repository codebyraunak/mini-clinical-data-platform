"""Top-level clinical ETL orchestrator wiring ingest -> normalize -> privacy -> report."""

from __future__ import annotations

import os
import secrets
import tempfile
import time
from collections import Counter
from pathlib import Path

import duckdb

from clinical_platform.config import (
    PSEUDONYMIZED_ID_COLUMNS,
    SMALL_CELL_THRESHOLD,
    STRIPPED_PII_COLUMNS,
)
from clinical_platform.ingest import QuarantineSink, TableSummary, validate_data_dir
from clinical_platform.normalize import (
    NormCounter,
    RawCohortTrackers,
    normalize_conditions,
    normalize_medications,
    normalize_observations,
    normalize_patients,
)
from clinical_platform.privacy import PrivacyEngine, scan_database_for_pii
from clinical_platform.report import (
    PipelineReport,
    build_date_shift_proof,
    compute_data_quality_score,
    detect_data_quality_warnings,
    load_staged_tables,
    persist_metadata,
    persist_warnings,
)

__all__ = ["PipelineReport", "TableSummary", "run_pipeline"]


def run_pipeline(
    data_dir: str | Path,
    output_db: str | Path,
    *,
    enable_date_shift: bool = True,
    salt: bytes | None = None,
) -> PipelineReport:
    """Run full ingestion, normalization, de-identification, PII audit, and DuckDB load."""
    t0 = time.perf_counter()
    src_dir = Path(data_dir).resolve()
    db_path = Path(output_db).resolve()
    validate_data_dir(src_dir)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    privacy = PrivacyEngine(salt=salt, enable_date_shift=enable_date_shift)
    norm_counts: NormCounter = Counter()
    summaries: dict[str, TableSummary] = {
        name: TableSummary(table=name)
        for name in ("patients", "conditions", "medications", "observations")
    }
    pii_probes: dict[str, set[str]] = {
        "raw_patient_id_all": set(),
        "raw_patient_id": set(),
        "raw_encounter_id": set(),
        "raw_payer_id": set(),
        "ssn": set(),
        "drivers": set(),
        "passport": set(),
        "first_name": set(),
        "last_name": set(),
        "address": set(),
    }
    trackers = RawCohortTrackers()

    with tempfile.TemporaryDirectory(prefix="clinical_etl_") as tmp_str:
        tmp_dir = Path(tmp_str)
        staged = {
            "quarantine": tmp_dir / "quarantine.csv",
            "patients": tmp_dir / "patients_clean.csv",
            "conditions": tmp_dir / "conditions_clean.csv",
            "medications": tmp_dir / "medications_clean.csv",
            "observations": tmp_dir / "observations_clean.csv",
        }

        with QuarantineSink(staged["quarantine"], privacy, summaries) as quarantine:
            registry = normalize_patients(
                src_dir / "patients.csv",
                staged["patients"],
                privacy,
                summaries,
                quarantine,
                norm_counts,
                pii_probes,
                trackers,
            )
            normalize_conditions(
                src_dir / "conditions.csv",
                staged["conditions"],
                registry,
                privacy,
                summaries,
                quarantine,
                norm_counts,
                trackers,
                pii_probes,
            )
            normalize_medications(
                src_dir / "medications.csv",
                staged["medications"],
                registry,
                privacy,
                summaries,
                quarantine,
                norm_counts,
                trackers,
                pii_probes,
            )
            normalize_observations(
                src_dir / "observations.csv",
                staged["observations"],
                registry,
                privacy,
                summaries,
                quarantine,
                norm_counts,
                trackers,
                pii_probes,
            )

        for tbl_name, summary in summaries.items():
            for rule_code, count in sorted(summary.quarantine_by_rule.items()):
                norm_counts[
                    (tbl_name, f"quarantine_{rule_code.lower()}", "quarantined", f"Quarantined rows failing rule {rule_code}")
                ] = count

        tmp_db = db_path.parent / f".{db_path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
        con = duckdb.connect(str(tmp_db))
        try:
            load_staged_tables(con, staged, norm_counts)
            warnings_list = detect_data_quality_warnings(con)
            persist_warnings(con, warnings_list)

            pii_audit = scan_database_for_pii(con, pii_probes)
            pii_audit["stripped_pii_columns"] = list(STRIPPED_PII_COLUMNS)
            pii_audit["pseudonymized_id_columns"] = list(PSEUDONYMIZED_ID_COLUMNS)
            pii_audit["date_shift_enabled"] = enable_date_shift
            pii_audit["salt_source"] = privacy.salt_source
            pii_audit["salt_persisted_in_db"] = False
            pii_audit["small_cell_threshold"] = SMALL_CELL_THRESHOLD
            if not pii_audit["passed"]:
                raise RuntimeError(
                    "PII leak audit failed: "
                    f"leaks_found={pii_audit['leaks_found']}, "
                    f"probe_leaks={pii_audit['leak_details']}, "
                    f"prohibited_columns={pii_audit['prohibited_columns_found']}, "
                    f"regex_hits={pii_audit['regex_pattern_hits']}"
                )

            deltas = [info[3] for info in registry.values()]
            date_shift_proof = build_date_shift_proof(con, trackers, deltas, enable_date_shift)
            quality_score = compute_data_quality_score(summaries, pii_audit, warnings_list)
            elapsed = time.perf_counter() - t0

            persist_metadata(
                con,
                enable_date_shift=enable_date_shift,
                elapsed=elapsed,
                summaries=summaries,
                pii_audit=pii_audit,
                date_shift_proof=date_shift_proof,
                data_quality_score=quality_score,
            )
            meta_scan = scan_database_for_pii(con, pii_probes, tables=["pipeline_metadata"])
            if not meta_scan["passed"]:
                raise RuntimeError(
                    f"Metadata PII audit failed: leaks_found={meta_scan['leaks_found']}, "
                    f"regex_hits={meta_scan['regex_pattern_hits']}"
                )
        except Exception:
            con.close()
            tmp_db.unlink(missing_ok=True)
            tmp_db.with_name(tmp_db.name + ".wal").unlink(missing_ok=True)
            raise
        else:
            con.close()

        tmp_db.replace(db_path)
        for suffix in (".query_history.json", ".query_audit.jsonl"):
            stale = db_path.parent / f"{db_path.name}{suffix}"
            stale.unlink(missing_ok=True)

    norm_list = [
        {
            "table_name": tbl,
            "rule_name": rule,
            "action": action,
            "rows_affected": int(cnt),
            "description": desc,
        }
        for (tbl, rule, action, desc), cnt in sorted(
            norm_counts.items(), key=lambda kv: (kv[0][0], -kv[1], kv[0][1])
        )
    ]

    return PipelineReport(
        data_dir=str(src_dir),
        output_db=str(db_path),
        elapsed_seconds=elapsed,
        date_shift_enabled=enable_date_shift,
        tables=summaries,
        normalization_rules=norm_list,
        privacy_audit=pii_audit,
        data_quality_warnings=warnings_list,
        date_shift_proof=date_shift_proof,
        data_quality_score=quality_score,
    )
