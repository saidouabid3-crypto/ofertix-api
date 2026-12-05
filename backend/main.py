from __future__ import annotations

import asyncio

import importlib
import importlib.util
import logging
import os
from contextlib import asynccontextmanager
from typing import Iterable

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from core.api_envelope import ApiEnvelopeMiddleware, error_payload, success_payload
from core.ai_rate_limit import ai_quota_exceeded_response
from core.firebase import FirestoreNotConfigured, db as firestore_db
from core.observability import capture_exception, init_sentry
from core.middleware import LocaleMiddleware
from core.redis_client import redis_client
from services.scheduler_service import scheduler_service

load_dotenv()
init_sentry()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# httpx logs request URLs at INFO, including query strings. The Gemini key
# must never appear there. uvicorn --log-level debug would otherwise emit them.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

logger = logging.getLogger("ofertix")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logger.info("Ofertix API starting")
    if "*" in origins:
        logger.warning(
            "CORS allows every origin. Set CORS_ALLOW_ORIGINS to an explicit list before exposing a browser client."
        )
    if not os.getenv("REDIS_URL", "").strip():
        logger.error(
            "REDIS_URL is not set. AI limits and public rate limits stay in this process and reset on restart."
        )
    if not os.getenv("SENTRY_DSN", "").strip():
        logger.warning("SENTRY_DSN is not set. Production errors are not shipped to an error tracker.")
    redis_client.connect()
    if os.getenv("ENABLE_PRODUCT_SYNC_WORKER", "true").strip().lower() in {"1", "true", "yes", "on"}:
        try:
            scheduler_service.start()
        except Exception:
            logger.exception("Scheduler failed to start; API will keep serving without background jobs")
    try:
        from services.listing_snapshot import warm_in_background

        # Loads the stored page into memory. It does not scan, and /health
        # does not wait for it.
        warm_in_background(firestore_db)
    except Exception:
        logger.exception("Catalog warmup failed to start")
    yield
    scheduler_service.shutdown()
    redis_client.close()
    logger.info("Ofertix API stopping")


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


_docs_enabled = _env_flag("ENABLE_API_DOCS", True)

app = FastAPI(
    title=os.getenv("API_TITLE", "Ofertix API"),
    version=os.getenv("API_VERSION", "7.2.0-elite"),
    lifespan=lifespan,
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)


def _cors_origins() -> list[str]:
    raw = os.getenv("CORS_ALLOW_ORIGINS", "*")
    origins = [origin.strip() for origin in raw.split(",") if origin.strip()]
    return origins or ["*"]


def _cors_allow_credentials(origins: list[str]) -> bool:
    raw = os.getenv("CORS_ALLOW_CREDENTIALS")
    if raw is not None:
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    return "*" not in origins


origins = _cors_origins()

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=_cors_allow_credentials(origins),
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(LocaleMiddleware)
app.add_middleware(ApiEnvelopeMiddleware)


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    if exc.status_code == 402:
        return ai_quota_exceeded_response(exc)
    detail = exc.detail
    message = detail if isinstance(detail, str) else str(detail)
    return JSONResponse(status_code=exc.status_code, content=error_payload(message, data=detail if isinstance(detail, dict) else None))


async def _firestore_quota_response(request: Request, exc: Exception) -> JSONResponse:
    logger.warning("Firestore quota/availability error at %s: %s", request.url.path, type(exc).__name__)
    return JSONResponse(
        status_code=503,
        content=error_payload(
            "Ofertix data service is temporarily busy. Please try again later.",
            data={
                "code": "FIRESTORE_QUOTA_EXCEEDED",
                "detail": "Firestore quota exceeded",
                "path": str(request.url.path),
                "retryable": True,
            },
        ),
    )


try:
    from google.api_core.exceptions import (
        DeadlineExceeded as _FirestoreDeadlineExceeded,
        ResourceExhausted as _FirestoreResourceExhausted,
        ServiceUnavailable as _FirestoreServiceUnavailable,
    )
    app.add_exception_handler(_FirestoreResourceExhausted, _firestore_quota_response)
    app.add_exception_handler(_FirestoreDeadlineExceeded, _firestore_quota_response)
    app.add_exception_handler(_FirestoreServiceUnavailable, _firestore_quota_response)
except ImportError:
    pass  # google-cloud-firestore not installed; safe to skip


@app.exception_handler(FirestoreNotConfigured)
async def firestore_not_configured_handler(request: Request, exc: FirestoreNotConfigured):
    logger.error("Firestore is not configured for %s", request.url.path)
    return JSONResponse(
        status_code=503,
        content=error_payload(
            "Ofertix data service is not configured.",
            data={"code": "FIREBASE_NOT_CONFIGURED", "path": request.url.path, "retryable": False},
        ),
    )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled error at %s: %s", request.url.path, exc)
    capture_exception(exc)
    try:
        from datetime import datetime, timezone

        from core.firebase import db

        db.collection("system_errors").add(
            {
                "path": request.url.path,
                "message": str(exc),
                "createdAt": datetime.now(timezone.utc).isoformat(),
            }
        )
    except Exception:
        pass
    return JSONResponse(
        status_code=500,
        content=error_payload(
            "The Ofertix API is temporarily unavailable.",
            data={"detail": "Internal server error", "path": request.url.path},
        ),
    )


@app.get("/health")
async def health() -> dict[str, object]:
    from services.firestore_health import firestore_status

    firestore = await asyncio.to_thread(firestore_status, firestore_db)
    if firestore.get("ok"):
        overall = "ok"
    elif firestore.get("status") in {"quota_exceeded", "not_configured"}:
        overall = "degraded"
    else:
        overall = "error"
    # Always HTTP 200 so Render does not restart a healthy process while the
    # Firestore quota is out; clients and monitors read `status`/`degraded`.
    return success_payload(
        {
            "status": overall,
            "service": "ofertix-api",
            "version": os.getenv("API_VERSION", "7.2.0-elite"),
            "redis": "memory" if redis_client.is_memory_fallback else "connected",
            "firebase": "configured" if firestore_db is not None else "not_configured",
            "firestore": firestore,
            "sentry": "enabled" if os.getenv("SENTRY_DSN", "").strip() else "disabled",
            "degraded": overall != "ok",
        }
    )


@app.get("/health/ready")
async def ready() -> dict[str, object]:
    redis_ok = not redis_client.is_memory_fallback
    firebase_ok = firestore_db is not None
    return success_payload(
        {
            "status": "ready" if firebase_ok else "degraded",
            "firebase": "configured" if firebase_ok else "not_configured",
            "redis": "connected" if redis_ok else "memory",
            "sentry": "enabled" if os.getenv("SENTRY_DSN", "").strip() else "disabled",
        }
    )


ROUTER_MODULES: tuple[str, ...] = (
    "routes.products",
    "routes.events",
    "routes.scan",
    "routes.ai_search",
    "routes.home_feed",
    "routes.i18n",
    "routes.market",
    "routes.marketplace",
    "routes.ads",
    "routes.ai_brain",
    "routes.community",
    "routes.coupons",
    "routes.geo_alerts",
    "routes.messages",
    "routes.mystery_box",
    "routes.profiles",
    "routes.smart_reels",
    "routes.user_deals",
    "routes.admin",
    "routes.admin_ads",
    "routes.intelligence",
    "routes.setup",
    "routes.ai_deal_brain",
    "routes.local_engine",
    "routes.jobs",
    "routes.visual_search",
    "routes.price_alerts",
    "routes.account",
    "routes.premium",
    "routes.saved_items",
    "routes.devices",
    "routes.cashback",
    "routes.review",
    "routes.blocks",
    "routes.legal",
)


def include_project_routers(app: FastAPI, module_paths: Iterable[str]) -> None:
    strict = os.getenv("STRICT_ROUTE_IMPORTS", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }

    for module_path in module_paths:
        if importlib.util.find_spec(module_path) is None:
            message = f"Router module not found and skipped: {module_path}"
            if strict:
                raise ModuleNotFoundError(message)
            logger.warning(message)
            continue

        try:
            module = importlib.import_module(module_path)
            router = getattr(module, "router")
            app.include_router(router)
            logger.info("Included router: %s", module_path)
        except Exception as exc:
            message = f"Failed to include router {module_path}: {exc}"
            if strict:
                raise
            logger.exception(message)


include_project_routers(app, ROUTER_MODULES)
