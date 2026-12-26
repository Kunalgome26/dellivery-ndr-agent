from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.cases import router as cases_router
from app.api.mock_tms import router as mock_tms_router
from app.api.ops import router as ops_router
from app.config import get_settings
from app.db import init_db

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


def create_app() -> FastAPI:
    cfg = get_settings()
    app = FastAPI(
        title="Dellivery NDR Rescue Agent",
        description=(
            "Multilingual WhatsApp-style NDR rescue agent with PII masking, "
            "idempotent TMS write-backs, and an Ops Console API."
        ),
        version="0.1.0",
        lifespan=lifespan,
    )

    app.include_router(mock_tms_router)
    app.include_router(cases_router)
    app.include_router(ops_router)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    def root():
        index_file = STATIC_DIR / "index.html"
        if index_file.exists():
            return FileResponse(index_file)
        return {
            "service": "Dellivery NDR Rescue Agent",
            "docs": "/docs",
            "health": "/health",
        }

    @app.get("/health", tags=["System"])
    def health() -> dict:
        current = get_settings()
        return {
            "status": "ok",
            "env": current.app_env,
            "llm_mode": current.llm_mode,
        }

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=True)
