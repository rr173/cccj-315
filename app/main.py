"""FastAPI application factory."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .db import Database
from .errors import ApiError
from .review import ReviewService
from .routes import router
from .service import SchedulingService

DEFAULT_DB_PATH = os.environ.get("RENDER_SCHED_DB", "render_sched.sqlite3")


def _serialisable_errors(exc: RequestValidationError) -> list[dict[str, Any]]:
    """Validation errors may carry exception objects in `ctx`; make them JSON."""
    errors: list[dict[str, Any]] = []
    for error in exc.errors():
        item: dict[str, Any] = {
            "type": error.get("type"),
            "loc": list(error.get("loc", ())),
            "msg": error.get("msg"),
        }
        if "input" in error:
            item["input"] = error["input"]
        errors.append(item)
    return errors


def create_app(db_path: str | Path | None = None) -> FastAPI:
    path = Path(db_path if db_path is not None else DEFAULT_DB_PATH)
    if str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db = Database(path)
        app.state.db = db
        app.state.db_path = str(path)
        review_service = ReviewService(db)
        app.state.review_service = review_service
        app.state.service = SchedulingService(db, review_service=review_service)
        try:
            yield
        finally:
            db.close()

    app = FastAPI(
        title="Animation Studio Render Scheduler",
        version=__version__,
        description=(
            "Frame-level render scheduling for an animation studio. "
            "No real renderer is executed; workers claim batches and report "
            "success or explicit failure receipts."
        ),
        lifespan=lifespan,
    )
    app.state.db_path = str(path)

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_dict())

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    "message": "request payload is invalid",
                    "details": {"errors": _serialisable_errors(exc)},
                }
            },
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": "http_error",
                    "message": str(exc.detail),
                }
            },
        )

    app.include_router(router, prefix="/api/v1")
    return app


def main() -> None:
    """Entry point: ``python -m app.main`` starts a development server."""
    import uvicorn

    uvicorn.run(
        create_app(),
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8000")),
    )


if __name__ == "__main__":  # pragma: no cover
    main()
