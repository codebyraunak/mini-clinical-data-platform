"""FastAPI server exposing aggregate-only clinical query endpoints and minimal Research Console."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from clinical_platform.break_tests import run_break_tests
from clinical_platform.query_engine import ClinicalQueryEngine, CohortQuery

STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(db_path: str | Path | None = None) -> FastAPI:
    """Create a FastAPI app bound to a cleaned clinical DuckDB database."""
    resolved_db = Path(
        db_path or os.environ.get("CLINICAL_DB_PATH", "clinical.duckdb")
    ).resolve()
    engine = ClinicalQueryEngine(resolved_db)

    app = FastAPI(
        title="Mini Clinical Data Platform API",
        version="1.3.0",
        description=(
            "Privacy-preserving aggregate-only clinical cohort query API. "
            "Supports diagnosis, medication, and lab filters only; enforces small-cell "
            "suppression (k=10), complement disclosure blocking, and one persisted global "
            "differencing/triangulation guard shared across restarts and CLI calls."
        ),
    )
    app.state.query_engine = engine
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    def serve_ui() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/health")
    def health() -> dict[str, Any]:
        meta = engine.get_metadata()
        return {
            "status": "ok",
            "database": resolved_db.name,
            "date_shift_enabled": meta.get("date_shift_enabled") == "true",
            "small_cell_threshold": engine.threshold,
            "global_queries_recorded": engine.privacy_firewall.recorded_query_count,
            "history_persisted": engine.privacy_firewall.state_path is not None,
        }

    @app.get("/api/v1/research-question")
    def research_question() -> dict[str, Any]:
        return engine.answer_primary_research_question()

    @app.get("/api/v1/bonuses/summary")
    def bonuses_summary() -> dict[str, Any]:
        return engine.get_bonuses_summary()

    @app.post("/api/v1/query/cohort")
    def query_cohort(payload: CohortQuery) -> JSONResponse:
        result = engine.query_cohort(payload)
        status_code = 200 if result["allowed"] else 403
        return JSONResponse(status_code=status_code, content=result)

    @app.get("/api/v1/audit/summary")
    def audit_summary() -> dict[str, Any]:
        return engine.get_audit_summary()

    @app.get("/api/v1/catalog")
    def catalog(limit: int = Query(default=25, ge=5, le=100)) -> dict[str, Any]:
        return engine.get_catalog(limit=limit)

    @app.post("/api/v1/break-tests/run")
    def execute_break_tests() -> dict[str, Any]:
        return run_break_tests()

    return app
