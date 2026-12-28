"""FastAPI server exposing aggregate-only clinical query, analytics, audit, and export endpoints."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from clinical_platform import __version__
from clinical_platform.analytics import (
    build_safe_aggregate_export,
    compare_cohorts,
    get_data_quality_center,
    get_overview,
    get_privacy_center,
    get_research_insights,
)
from clinical_platform.break_tests import run_break_tests
from clinical_platform.query_engine import ClinicalQueryEngine, CohortCompareRequest, CohortQuery

STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(db_path: str | Path | None = None) -> FastAPI:
    """Create a FastAPI app bound to a cleaned clinical DuckDB database."""
    resolved_db = Path(
        db_path or os.environ.get("CLINICAL_DB_PATH", "clinical.duckdb")
    ).resolve()
    engine = ClinicalQueryEngine(resolved_db)
    break_tests_lock = threading.Lock()

    app = FastAPI(
        title="Mini Clinical Data Platform API",
        version=__version__,
        description=(
            "Aggregate-only clinical research API. Supports diagnosis, medication, and lab "
            "filters only (extra fields forbidden); enforces k=10 small-cell suppression, "
            "complement blocking, and a persisted global differencing/triangulation guard."
        ),
    )
    app.state.query_engine = engine
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def add_security_headers(request: Request, call_next) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if request.url.path.startswith("/api/") or request.url.path == "/health":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(Exception)
    async def sanitized_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        # Never expose internal file paths, SQL, or tracebacks to API callers
        return JSONResponse(
            status_code=500,
            content={
                "status": "INTERNAL_ERROR",
                "message": "An internal error occurred while processing the request.",
            },
        )

    @app.get("/", include_in_schema=False)
    def serve_ui() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/health")
    def health() -> dict[str, Any]:
        meta = engine.get_metadata()
        return {
            "status": "ok",
            "version": __version__,
            "database": resolved_db.name,
            "date_shift_enabled": meta.get("date_shift_enabled") == "true",
            "small_cell_threshold": engine.threshold,
            "global_queries_recorded": engine.privacy_firewall.recorded_query_count,
            "history_persisted": engine.privacy_firewall.state_path is not None,
        }

    @app.get("/api/v1/overview")
    def overview() -> dict[str, Any]:
        return get_overview(engine)

    @app.get("/api/v1/research-question")
    def research_question() -> dict[str, Any]:
        return engine.answer_primary_research_question()

    @app.get("/api/v1/bonuses/summary")
    def bonuses_summary() -> dict[str, Any]:
        return engine.get_bonuses_summary()

    @app.post("/api/v1/query/cohort")
    def query_cohort(payload: CohortQuery) -> JSONResponse:
        result = engine.query_cohort(payload, source="api_cohort", record_audit=True)
        status_code = 200 if result["allowed"] else 403
        return JSONResponse(status_code=status_code, content=result)

    @app.post("/api/v1/query/compare")
    def query_compare(payload: CohortCompareRequest) -> dict[str, Any]:
        return compare_cohorts(engine, payload)

    @app.get("/api/v1/privacy/center")
    def privacy_center(limit: int = Query(default=40, ge=5, le=200)) -> dict[str, Any]:
        return get_privacy_center(engine, audit_limit=limit)

    @app.get("/api/v1/quality/center")
    def quality_center() -> dict[str, Any]:
        return get_data_quality_center(engine)

    @app.get("/api/v1/insights")
    def research_insights(
        lab_loinc: str = Query(default="4548-4", min_length=1, max_length=64),
        top_n: int = Query(default=12, ge=5, le=30),
    ) -> dict[str, Any]:
        return get_research_insights(engine, lab_loinc=lab_loinc, top_n=top_n)

    @app.get("/api/v1/export/aggregate")
    def export_aggregate(format: Literal["json", "csv"] = Query(default="json")) -> Response:
        content, media_type, filename = build_safe_aggregate_export(engine, export_format=format)
        return Response(
            content=content,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/v1/audit/summary")
    def audit_summary() -> dict[str, Any]:
        return engine.get_audit_summary()

    @app.get("/api/v1/catalog")
    def catalog(limit: int = Query(default=25, ge=5, le=100)) -> dict[str, Any]:
        return engine.get_catalog(limit=limit)

    @app.post("/api/v1/break-tests/run")
    def execute_break_tests() -> dict[str, Any]:
        with break_tests_lock:
            return run_break_tests()

    return app
