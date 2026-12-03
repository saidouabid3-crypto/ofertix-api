from __future__ import annotations

import logging
import os

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from services.product_sync_worker import run_product_sync_batch

logger = logging.getLogger("ofertix.scheduler")


def _hours(env_name: str, default: float) -> float:
    raw = os.getenv(env_name, "")
    if not raw.strip():
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning("Invalid %s=%r; using %s", env_name, raw, default)
        return default
    if value <= 0:
        logger.warning("%s must be greater than 0; using %s", env_name, default)
        return default
    return value


def _alert_scheduler_enabled() -> bool:
    return os.getenv("ENABLE_PRICE_ALERT_SCHEDULER", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


class SchedulerService:
    def __init__(self) -> None:
        self._scheduler: AsyncIOScheduler | None = None

    def start(self) -> None:
        if self._scheduler is not None:
            return

        self._scheduler = AsyncIOScheduler(timezone="UTC")
        sync_hours = _hours("PRODUCT_SYNC_INTERVAL_HOURS", 12)

        self._scheduler.add_job(
            run_product_sync_batch,
            trigger=IntervalTrigger(hours=sync_hours),
            id="product_sync_worker",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        logger.info("Scheduler: product sync every %s hours", sync_hours)

        if _alert_scheduler_enabled():
            from services.price_alert_checker_service import (
                price_alert_checker_service,
            )

            alert_hours = _hours("PRICE_ALERT_CHECK_INTERVAL_HOURS", 4)
            self._scheduler.add_job(
                price_alert_checker_service.run,
                trigger=IntervalTrigger(hours=alert_hours),
                id="price_alert_checker",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
            )
            logger.info(
                "Scheduler: price alert checker every %s hours", alert_hours
            )
        else:
            logger.info(
                "Scheduler: price alert checker disabled "
                "(set ENABLE_PRICE_ALERT_SCHEDULER=true to enable)"
            )

        self._scheduler.start()
        logger.info("Scheduler started")

    def shutdown(self) -> None:
        if self._scheduler is not None:
            self._scheduler.shutdown(wait=False)
            self._scheduler = None
            logger.info("Scheduler stopped")


scheduler_service = SchedulerService()
