"""Application factory and error rendering."""

from __future__ import annotations

from contextlib import asynccontextmanager

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .api import router
from .config import Settings
from .db import Database
from .errors import AppError
from .service import SettlementService, config_from_env

DESCRIPTION = """\
Federated calibration for vibration-based fault detection.

Each plant/station fine-tunes the weights on its own local vibration readings and
returns only a small parameter delta plus its sample count. The hub merges the
deltas weighted by sample count into the round's base weights and publishes a new
model version.

**Lifecycle of a round**

1. `POST /api/claim` - a station takes the round number and the base weights.
2. `POST /api/reports` - the station returns `round_no`, `sample_count`, `delta`.
   Only the *first* report per station per round is accepted. An identical
   retransmission returns the original receipt unchanged, forever.
3. `POST /api/settle` - allowed once at least two stations reported. Reports keep
   being accepted while the merge runs, and every report accepted before
   publication is included. Publishing the model and opening the next round happen
   atomically; the old round then rejects new reports. A failure keeps the live
   model and all reports, so retrying is safe.

`POST /api/settle` accepts demo-only controls (`simulate_failure`,
`aggregation_delay_seconds`) when the service runs with `CALIB_DEMO_CONTROLS=1`.
The interactive walkthrough lives at `/demo`.
"""


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings: Settings = app.state.settings
    db = Database(settings.db_path)
    db.initialize(settings)
    app.state.db = db
    app.state.service = SettlementService(db, **config_from_env())
    yield


def create_app(settings: Settings | None = None, service: SettlementService | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    app = FastAPI(
        title="Federated Vibration Calibration Hub",
        description=DESCRIPTION,
        version=__version__,
        lifespan=lifespan,
        # Swagger UI assets are vendored under /static so /docs works without
        # internet access inside the Compose network.
        docs_url=None,
        redoc_url=None,
    )
    app.state.settings = settings

    if service is not None:
        # Tests inject a fully initialized service and skip lifespan setup.
        @asynccontextmanager
        async def injected_lifespan(app: FastAPI):
            app.state.service = service
            app.state.db = service.db
            yield

        app.router.lifespan_context = injected_lifespan

    @app.exception_handler(AppError)
    async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.payload(),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {
                "loc": [str(part) for part in error.get("loc", ())],
                "msg": str(error.get("msg", "")),
                "type": str(error.get("type", "")),
            }
            for error in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={
                "detail": {
                    "code": "validation_error",
                    "message": "Request body failed validation.",
                    "context": {"errors": errors},
                }
            },
        )

    app.include_router(router)

    @app.get("/healthz", tags=["ops"], summary="Liveness probe")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    static_dir = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

    @app.get("/docs", include_in_schema=False)
    def swagger_ui() -> object:
        return get_swagger_ui_html(
            openapi_url=app.openapi_url,
            title=f"{app.title} - Swagger UI",
            swagger_js_url="/static/swagger/swagger-ui-bundle.js",
            swagger_css_url="/static/swagger/swagger-ui.css",
            swagger_favicon_url="/static/swagger/favicon-32x32.png",
            swagger_ui_parameters={"defaultModelsExpandDepth": 1, "docExpansion": "list"},
        )

    @app.get("/demo", include_in_schema=False)
    @app.get("/demo/", include_in_schema=False)
    def demo_page() -> object:
        return FileResponse(static_dir / "index.html")

    return app


# Uvicorn target: ``uvicorn app.main:app``.
app = create_app()
