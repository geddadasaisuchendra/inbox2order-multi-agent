"""FastAPI application entry point for the Order & Warehouse Automation System."""

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
import httpx
import uvicorn

from agents.worker import AgentWorkerRunner
from app.config import get_settings
from app.database import init_db
from app.routers.gmail_auth import router as gmail_auth_router
from app.routers.orders import router as orders_router

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI):
    """Initialize DB schema and optionally launch multi-agent workers inside lifespan."""
    await init_db()

    settings = get_settings()
    worker_runner: AgentWorkerRunner | None = None
    in_process_client: httpx.AsyncClient | None = None

    if settings.start_workers_in_app:
        in_process_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=fastapi_app),
            base_url="http://app",
            timeout=30.0,
        )
        worker_runner = AgentWorkerRunner(
            settings=settings, http_client=in_process_client
        )
        await worker_runner.start()

    try:
        yield
    finally:
        if worker_runner is not None:
            await worker_runner.stop()
        if in_process_client is not None:
            await in_process_client.aclose()


app = FastAPI(
    title="Order & Warehouse Automation API",
    description=(
        "Concurrency-safe FastAPI service backing the event-driven multi-agent "
        "invoice-to-order and warehouse fulfillment pipeline."
    ),
    version="1.0.0",
    lifespan=lifespan,
)


@app.middleware("http")
async def _no_cache_dashboard(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/dashboard"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response

app.include_router(orders_router)
app.include_router(gmail_auth_router)

STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/dashboard", StaticFiles(directory=str(STATIC_DIR), html=True), name="dashboard")


@app.get("/", include_in_schema=False)
async def root_redirect() -> RedirectResponse:
    """Redirect root to the Operations & Business Order Logs Dashboard."""
    return RedirectResponse(url="/dashboard/")


@app.get("/health", tags=["Health"])
async def health_check() -> dict[str, str]:
    """Simple liveness probe."""
    return {"status": "ok"}


if __name__ == "__main__":
    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=True)
