"""FastAPI app. Render runs `uvicorn main:app --host 0.0.0.0 --port $PORT`."""
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from api import apply, dashboard, experiences, goals, history, ops, plan
from core import config, db
from core.errors import GuardrailRejection, OutOfRange, RateLimited, StalePlan


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    # Required: psycopg_pool cannot join its threads at interpreter shutdown.
    db.close_pool()


app = FastAPI(
    title="Spreeblick forward planning",
    description="Operational planning over bookingkit's domain model.",
    version="0.2.0",
    lifespan=lifespan,
)

# Fails closed: ALLOWED_ORIGINS unset means no browser origin allowed.
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.ALLOWED_ORIGINS,
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Content-Type"],
)


# Explicit errors rather than empty results, for every router at once.
@app.exception_handler(OutOfRange)
def _out_of_range(_: Request, exc: OutOfRange) -> JSONResponse:
    return JSONResponse(status_code=400, content={"error": exc.code, "detail": str(exc)})


@app.exception_handler(GuardrailRejection)
def _guardrail(_: Request, exc: GuardrailRejection) -> JSONResponse:
    return JSONResponse(status_code=422, content={
        "error": exc.code, "rejected_by": exc.rejected_by, "explanation": exc.explanation,
    })


@app.exception_handler(RateLimited)
def _rate_limited(_: Request, exc: RateLimited) -> JSONResponse:
    return JSONResponse(status_code=429, headers={"Retry-After": str(exc.retry_after)},
                        content={"error": exc.code, "detail": str(exc),
                                 "limit": exc.limit, "retry_after_seconds": exc.retry_after})


@app.exception_handler(StalePlan)
def _stale(_: Request, exc: StalePlan) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": exc.code, "detail": str(exc)})


app.include_router(dashboard.router)
app.include_router(history.router)
app.include_router(goals.router)
app.include_router(experiences.router)
app.include_router(plan.router)
app.include_router(apply.router)
app.include_router(ops.router)


@app.get("/health")
def health() -> dict:
    """Liveness probe."""
    try:
        db.query_one("select 1 as ok")
        reachable = True
    except Exception:  # noqa: BLE001 -- health must not raise
        reachable = False
    return {"status": "ok", "database": "up" if reachable else "down",
            "commit": os.getenv("RENDER_GIT_COMMIT")}


@app.get("/")
def root() -> dict:
    return {"service": "spreeblick", "docs": "/docs", "health": "/health"}
