"""Optional Sentry export. No DSN means the API runs without a collector."""

from __future__ import annotations

import logging
import os

logger = logging.getLogger("ofertix.observability")
_started = False


def init_sentry() -> bool:
    global _started
    if _started:
        return True
    dsn = os.getenv("SENTRY_DSN", "").strip()
    if not dsn:
        logger.warning("SENTRY_DSN is not set. Unhandled errors stay in local logs only.")
        return False
    try:
        import sentry_sdk
    except ImportError:
        logger.error("SENTRY_DSN is set but sentry-sdk is not installed")
        return False
    sentry_sdk.init(
        dsn=dsn,
        environment=os.getenv("APP_ENV", "development"),
        release=os.getenv("API_VERSION", "7.2.0-elite"),
        send_default_pii=False,
        traces_sample_rate=float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0") or 0),
    )
    _started = True
    logger.info("Sentry error tracking enabled")
    return True


def capture_exception(exc: BaseException) -> None:
    if not _started:
        return
    try:
        import sentry_sdk

        sentry_sdk.capture_exception(exc)
    except Exception:
        logger.debug("Sentry capture failed", exc_info=True)
