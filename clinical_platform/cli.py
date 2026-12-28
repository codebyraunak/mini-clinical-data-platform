"""One-command CLI for running the clinical ETL pipeline, cohort queries, bonus proofs, break tests, and local API server."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import uvicorn

from clinical_platform.api import create_app
from clinical_platform.break_tests import run_break_tests
from clinical_platform.config import SMALL_CELL_THRESHOLD
from clinical_platform.pipeline import run_pipeline
from clinical_platform.query_engine import (
    ClinicalQueryEngine,
    CohortQuery,
    DiagnosisFilter,
    LabFilter,
    MedicationFilter,
)


def _print_banner(title: str) -> None:
    print(f"\n{'=' * 72}\n  {title}\n{'=' * 72}")


def _cmd_run(args: argparse.Namespace) -> int:
    report = run_pipeline(
        data_dir=args.data_dir,
        output_db=args.out_db,
        enable_date_shift=not args.no_date_shift,
    )
    engine = ClinicalQueryEngine(args.out_db)
    research = engine.answer_primary_research_question()
    break_report = run_break_tests() if args.with_break_tests else None

    if args.json:
        payload: dict[str, Any] = {
            "pipeline": report.to_dict(),
            "research_question": research,
        }
        if break_report is not None:
            payload["break_tests"] = break_report
        print(json.dumps(payload, indent=2))
    else:
        _print_banner("Pipeline run complete")
        print(f"Data Folder : {report.data_dir}")
        print(f"DuckDB Store: {report.output_db}")
        print(f"Elapsed     : {report.elapsed_seconds:.2f}s | Date Shifting: {report.date_shift_enabled}")

        def _format_rule_counts(counts: dict[str, int], tag: str, k_floor: int) -> list[str]:
            small = [name for name, cnt in counts.items() if 0 < cnt < k_floor]
            suppressed = set(small)
            hidden_sum = sum(counts[name] for name in small)
            if small and 0 < hidden_sum < k_floor:
                for cnt, name in sorted(
                    ((c, n) for n, c in counts.items() if n not in suppressed and c > 0)
                ):
                    suppressed.add(name)
                    hidden_sum += cnt
                    if hidden_sum >= k_floor:
                        break
            return [
                f"{name}={'suppressed' if name in suppressed else cnt} ({tag})"
                for name, cnt in sorted(counts.items())
            ]

        print("\n[1] Ingestion, Quarantine & Flag Summary")
        print(f"  {'Table':<14} {'Read':>10} {'Admitted':>10} {'Quarantined':>12} {'Flagged':>9}  Rule Counts")
        k_floor = SMALL_CELL_THRESHOLD
        for tbl_name in ("patients", "conditions", "medications", "observations"):
            s = report.tables[tbl_name]
            parts = _format_rule_counts(s.quarantine_by_rule, "quarantined", k_floor)
            parts += _format_rule_counts(s.flagged_by_rule, "flagged", k_floor)
            r_str = ", ".join(parts) or "none"
            print(
                f"  {tbl_name:<14} {s.rows_read:>10,} {s.rows_admitted:>10,} "
                f"{s.rows_quarantined:>12,} {s.rows_flagged:>9,}  {r_str}"
            )

        print("\n[2] Privacy, PII Audit, Data Quality & Date-Shift Invariance")
        pa = report.privacy_audit
        ds = report.date_shift_proof
        dq = report.data_quality_score
        print(
            f"  PII Leak Scan  : {'PASSED' if pa['passed'] else 'FAILED'} "
            f"({pa['probes_checked']} probes, schema={'OK' if pa.get('schema_check_passed') else 'FAIL'}, "
            f"regex={'OK' if pa.get('regex_pattern_scan_passed') else 'FAIL'}, "
            f"{pa['tables_scanned']} tables, {pa['leaks_found']} leaks)"
        )
        print(f"  Stripped PII   : {', '.join(pa['stripped_pii_columns'])}")
        print(f"  Pseudonymized  : {', '.join(pa['pseudonymized_id_columns'])} (HMAC-SHA256, source={pa.get('salt_source')}, salt not stored)")
        if dq:
            print(f"  Quality Score  : {dq.get('overall_score')}/100 (Grade {dq.get('grade')})")
        print(
            f"  Date Shifting  : {'ENABLED' if ds.get('enabled') else 'DISABLED'} "
            f"({ds.get('patients_shifted_nonzero', 0):,}/{ds.get('patients_total', 0):,} patients shifted; "
            f"range [{ds.get('min_shift_days', 0)}d, +{ds.get('max_shift_days', 0)}d], "
            f"mean |Δ|={ds.get('mean_abs_shift_days', 0)}d)"
        )
        print(
            f"  Invariance     : {'VERIFIED' if ds.get('invariance_verified') else 'FAILED'} "
            f"(unshifted={ds.get('unshifted_headline_answer')} == shifted={ds.get('shifted_headline_answer')}; "
            f"intervals={'OK' if ds.get('intra_patient_intervals_preserved') else 'FAIL'}, "
            f"ages={'OK' if ds.get('leap_year_age_preserved') else 'FAIL'})"
        )
        print(
            f"  Privacy Gate   : Persisted global history, small-cell k>={pa['small_cell_threshold']}, "
            "complement & differencing guards"
        )

        if report.data_quality_warnings:
            print("\n[3] Data Quality Warnings")
            for w in report.data_quality_warnings:
                print(f"  - [{w['warning_code']}] {w['detail']}")

        print("\n[4] Primary Research Question")
        print(f"  Q: {research['question']}")
        for step in research["funnel"]:
            val = step["patient_count"] if step["allowed"] else f"SUPPRESSED ({step['status']})"
            print(f"    • {step['label']:<72} -> {val}")
        print(f"\n  >>> ANSWER: {research['answer']} patients")

        if break_report is not None:
            print("\n[5] Synthetic Bad-Input & Privacy Self-Tests")
            for sc in break_report["scenarios"]:
                mark = "PASS" if sc["passed"] else "FAIL"
                print(f"  [{mark}] {sc['title']}")
                print(f"         {sc['pipeline_response']}")

    if args.serve:
        if not _validate_bind_host(args.host, getattr(args, "allow_non_local", False)):
            return 2
        print(f"\nStarting local Query API & Console on http://{args.host}:{args.port} ...")
        uvicorn.run(create_app(args.out_db), host=args.host, port=args.port)

    return 0


def _cmd_query(args: argparse.Namespace) -> int:
    engine = ClinicalQueryEngine(args.db)
    if args.research_question:
        print(json.dumps(engine.answer_primary_research_question(), indent=2))
        return 0

    dx = (
        DiagnosisFilter(snomed_code=args.snomed, description_contains=args.condition)
        if (args.snomed or args.condition)
        else None
    )
    med = (
        MedicationFilter(
            generic_name=args.drug,
            rxnorm_code=args.rxnorm,
            min_age_at_first_start=args.min_age,
            max_age_at_first_start=args.max_age,
        )
        if (args.drug or args.rxnorm)
        else None
    )
    lab = (
        LabFilter(
            loinc_code=args.loinc,
            operator=args.lab_op,
            value=args.lab_value,
            relative_to_first_medication=args.lab_timing,
        )
        if (args.loinc and args.lab_value is not None)
        else None
    )
    res = engine.query_cohort(CohortQuery(diagnosis=dx, medication=med, lab=lab), source="cli")
    print(json.dumps(res, indent=2))
    return 0 if res["allowed"] else 2


def _cmd_bonuses(args: argparse.Namespace) -> int:
    engine = ClinicalQueryEngine(args.db)
    print(json.dumps(engine.get_bonuses_summary(), indent=2))
    return 0


def _cmd_break_tests(args: argparse.Namespace) -> int:
    report = run_break_tests()
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        _print_banner("Bad-input and privacy self-tests (7 synthetic scenarios)")
        for sc in report["scenarios"]:
            mark = "PASS" if sc["passed"] else "FAIL"
            print(f"[{mark}] {sc['title']}")
            print(f"  Injected : {sc['attack_injected']}")
            print(f"  Response : {sc['pipeline_response']}\n")
        print(f"Result: {report['passed_count']}/{report['total_scenarios']} scenarios passed.")
    return 0 if report["all_passed"] else 1


_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})


def _validate_bind_host(host: str, allow_non_local: bool) -> bool:
    if host.strip().lower() in _LOOPBACK_HOSTS or allow_non_local:
        return True
    print(
        f"Error: refusing to bind unauthenticated API server to non-loopback host '{host}'. "
        "Use 127.0.0.1 (default) or pass --allow-non-local if behind an authenticated reverse proxy.",
        file=sys.stderr,
    )
    return False


def _cmd_serve(args: argparse.Namespace) -> int:
    if not _validate_bind_host(args.host, getattr(args, "allow_non_local", False)):
        return 2
    db = Path(args.db)
    if not db.is_file():
        print(f"Error: database not found at {db}. Run `python -m clinical_platform run --data-dir <folder>` first.", file=sys.stderr)
        return 1
    uvicorn.run(create_app(db), host=args.host, port=args.port)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m clinical_platform",
        description="Mini Clinical Data Platform: ETL, de-identification, aggregate Query API, and adversarial tests.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Run full ETL, de-identification, invariance proof, and headline query.")
    p_run.add_argument("--data-dir", required=True, help="Folder containing the 4 clinical CSV files")
    p_run.add_argument("--out-db", default="clinical.duckdb", help="Output DuckDB path (default: clinical.duckdb)")
    p_run.add_argument("--no-date-shift", action="store_true", help="Disable per-patient date shifting")
    p_run.add_argument("--with-break-tests", action="store_true", help="Also run all 7 synthetic bad-input tests")
    p_run.add_argument("--serve", action="store_true", help="Start local Query API & Console after pipeline finishes")
    p_run.add_argument("--host", default="127.0.0.1", help="Bind host for --serve (loopback only unless --allow-non-local)")
    p_run.add_argument("--allow-non-local", action="store_true", help="Explicitly allow binding outside loopback")
    p_run.add_argument("--port", type=int, default=8000, help="Bind port for --serve (default: 8000)")
    p_run.add_argument("--json", action="store_true", help="Emit machine-readable JSON report")
    p_run.set_defaults(func=_cmd_run)

    p_query = sub.add_parser("query", help="Run an aggregate-only clinical cohort count (diagnosis, drug, or lab).")
    p_query.add_argument("--db", default="clinical.duckdb", help="Path to cleaned DuckDB database")
    p_query.add_argument("--research-question", action="store_true", help="Run the headline research question")
    p_query.add_argument("--snomed", help="Diagnosis SNOMED code (e.g. 44054006)")
    p_query.add_argument("--condition", help="Diagnosis description substring")
    p_query.add_argument("--drug", help="Normalized generic drug name (e.g. metformin)")
    p_query.add_argument("--rxnorm", help="Medication RxNorm code")
    p_query.add_argument("--min-age", type=int, help="Min age at earliest start of medication")
    p_query.add_argument("--max-age", type=int, help="Max age at earliest start of medication")
    p_query.add_argument("--loinc", help="Lab LOINC code (e.g. 4548-4)")
    p_query.add_argument("--lab-op", default=">", choices=[">", ">=", "<", "<=", "="])
    p_query.add_argument("--lab-value", type=float, help="Lab numeric threshold in canonical units")
    p_query.add_argument("--lab-timing", default="any", choices=["any", "after", "on_or_after", "before"])
    p_query.set_defaults(func=_cmd_query)

    p_bon = sub.add_parser("bonuses", help="Inspect Date-Shift Invariance Proof and Global Privacy Firewall status.")
    p_bon.add_argument("--db", default="clinical.duckdb", help="Path to cleaned DuckDB database")
    p_bon.set_defaults(func=_cmd_bonuses)

    p_bt = sub.add_parser("break-tests", help="Run all 7 synthetic adversarial / bad-input tests.")
    p_bt.add_argument("--json", action="store_true", help="Emit JSON test evidence")
    p_bt.set_defaults(func=_cmd_break_tests)

    p_srv = sub.add_parser("serve", help="Start the local FastAPI Query API and Console on 127.0.0.1.")
    p_srv.add_argument("--db", default="clinical.duckdb", help="Path to cleaned DuckDB database")
    p_srv.add_argument("--host", default="127.0.0.1", help="Bind host (loopback only unless --allow-non-local)")
    p_srv.add_argument("--allow-non-local", action="store_true", help="Explicitly allow binding outside loopback")
    p_srv.add_argument("--port", type=int, default=8000)
    p_srv.set_defaults(func=_cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
