from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from core.firebase import db
from importers.impact_prices import (
    impact_campaign_price_quarantined,
    impact_offer_currency,
    impact_offer_exclusion_reason,
    unavailable_stock,
)
from services import onesignal_service
from services.push_notification_service import push_notification_service

logger = logging.getLogger("ofertix.price_alert_checker")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class PriceAlertCheckerService:
    """
    Checks Firestore price_alerts against the latest product prices.

    Design rules:
    - Only triggers when latestPrice <= targetPrice (real comparison).
    - Errors on individual alerts are caught and logged; the batch continues.
    - No fake successes. If price cannot be resolved, the alert is skipped.
    - Updates lastCheckedAt on every processed alert so callers can see
      activity without needing to trigger.
    """

    async def run(self) -> dict[str, int]:
        """
        Runs one full pass over all active, non-triggered price alerts.

        Returns a summary dict: {checked, triggered, skipped, errors}
        """
        checked = triggered = skipped = errors = 0
        push_sent = recorded = 0
        if db is None:
            logger.error("Price alert checker skipped; Firebase is not configured")
            return {
                "checked": 0,
                "triggered": 0,
                "skipped": 0,
                "errors": 1,
                "push": {"provider": "record_only", "sent": 0, "recorded": 0},
            }

        try:
            docs = await asyncio.to_thread(self._fetch_active_alerts)
        except Exception as exc:
            logger.error("Failed to fetch active alerts: %s", exc)
            return {
                "checked": 0,
                "triggered": 0,
                "skipped": 0,
                "errors": 1,
                "push": {"provider": self._push_provider(), "sent": 0, "recorded": 0},
            }

        logger.info("Price alert checker: %d active alert(s) to process", len(docs))

        for doc in docs:
            checked += 1
            try:
                outcome = await self._process_alert(doc)
                if outcome["status"] == "triggered":
                    triggered += 1
                    push_sent += int(outcome.get("push_sent") or 0)
                    recorded += int(outcome.get("recorded") or 0)
                elif outcome["status"] == "skipped":
                    skipped += 1
            except Exception as exc:
                errors += 1
                logger.warning("Alert %s failed unexpectedly: %s", doc.id, exc)
                self._safe_update(
                    doc,
                    {"lastError": str(exc)[:200], "lastCheckedAt": _now_iso()},
                )

        logger.info(
            "Price alert check done — checked=%d triggered=%d skipped=%d errors=%d",
            checked,
            triggered,
            skipped,
            errors,
        )
        return {
            "checked": checked,
            "triggered": triggered,
            "skipped": skipped,
            "errors": errors,
            "push": {
                "provider": self._push_provider(fcm_sent=push_sent > 0),
                "sent": push_sent,
                "recorded": recorded,
            },
        }

    @staticmethod
    def _push_provider(*, fcm_sent: bool = False) -> str:
        return "onesignal" if onesignal_service.is_configured() else ("fcm" if fcm_sent else "record_only")

    # ── Firestore helpers ──────────────────────────────────────────────────────

    def _fetch_active_alerts(self) -> list:
        return list(
            db.collection("price_alerts")
            .where("active", "==", True)
            .where("triggered", "==", False)
            .stream()
        )

    def _safe_update(self, doc: Any, payload: dict) -> None:
        try:
            doc.reference.update(payload)
        except Exception as exc:
            logger.debug("Could not update alert %s: %s", doc.id, exc)

    # ── Per-alert processing ───────────────────────────────────────────────────

    async def _process_alert(self, doc: Any) -> dict[str, Any]:
        """Returns status triggered, skipped, or no_change, plus delivery flags."""
        data: dict[str, Any] = doc.to_dict() or {}

        product_id = str(data.get("productId") or "").strip()
        target_price = self._to_float(data.get("targetPrice"))
        baseline_price = self._to_float(
            data.get("baselinePrice") or data.get("currentPrice") or data.get("newPrice")
        )
        stored_price = self._to_float(
            data.get("currentPrice") or data.get("newPrice") or data.get("baselinePrice")
        )
        currency = str(data.get("currency") or "EUR").strip()
        product_name = str(
            data.get("productName") or data.get("name") or product_id
        ).strip()
        user_id = str(data.get("userId") or "").strip()

        # A target price is optional. Without one, the alert fires on a drop
        # below the price captured when the alert was created.
        if not product_id or (target_price is None and baseline_price is None):
            await asyncio.to_thread(
                self._safe_update,
                doc,
                {
                    "lastError": "missing productId or price to compare",
                    "lastCheckedAt": _now_iso(),
                },
            )
            return {"status": "skipped"}

        # Resolve the latest price.
        market = str(data.get("countryCode") or data.get("country") or "").strip().lower()
        latest_price = await self._resolve_latest_price(product_id, stored_price, market, currency)

        if latest_price is None:
            await asyncio.to_thread(
                self._safe_update,
                doc,
                {
                    "lastError": "could not resolve product price",
                    "lastCheckedAt": _now_iso(),
                },
            )
            return {"status": "skipped"}

        base_update: dict[str, Any] = {
            "lastCheckedAt": _now_iso(),
            "latestPrice": latest_price,
        }

        should_trigger = False
        if target_price is not None and latest_price <= target_price:
            should_trigger = True
        elif target_price is None and baseline_price is not None and latest_price < baseline_price:
            should_trigger = True

        if should_trigger:
            # ── Condition met: trigger ─────────────────────────────────────
            base_update.update(
                {
                    "triggered": True,
                    "active": False,
                    "triggeredAt": _now_iso(),
                    "updatedAt": _now_iso(),
                }
            )
            await asyncio.to_thread(self._safe_update, doc, base_update)

            push_sent = False
            if onesignal_service.is_configured():
                push_sent = await onesignal_service.send_to_user(
                    user_id=user_id,
                    title="Price drop alert",
                    body=self._notification_body(
                        product_name, latest_price, currency, target_price
                    ),
                    data={
                        "type": "price_drop",
                        "productId": product_id,
                        "newPrice": f"{latest_price:.2f}",
                        "currency": currency,
                    },
                )
            else:
                # Keep the existing FCM path until OneSignal is configured.
                push_sent = (await push_notification_service.notify_price_drop(
                    recipient_uid=user_id,
                    product_id=product_id,
                    product_name=product_name,
                    old_price=stored_price or latest_price,
                    new_price=latest_price,
                    currency=currency,
                )) > 0

            recorded = await self._write_notification_record(
                user_id=user_id,
                data=data,
                latest_price=latest_price,
                currency=currency,
                target_price=target_price,
                push_sent=push_sent,
            )

            logger.info(
                "Alert %s triggered — product=%s latestPrice=%.2f target=%s %s",
                doc.id,
                product_id,
                latest_price,
                target_price,
                currency,
            )
            return {"status": "triggered", "push_sent": push_sent, "recorded": recorded}

        # ── Condition not met: update tracking fields only ─────────────────
        await asyncio.to_thread(self._safe_update, doc, base_update)
        return {"status": "no_change"}

    @staticmethod
    def _notification_body(
        product_name: str, latest_price: float, currency: str, target_price: float | None
    ) -> str:
        if target_price is not None:
            return (
                f"{product_name} dropped to {latest_price:.2f} {currency} "
                f"(your target: {target_price:.2f})"
            )
        return f"{product_name} dropped to {latest_price:.2f} {currency}"

    # ── Price resolution ───────────────────────────────────────────────────────

    async def _resolve_latest_price(
        self, product_id: str, fallback: float | None, market: str = "", currency: str = ""
    ) -> float | None:
        """
        Attempts to fetch the live price from the products collection.

        Strategy:
          1. Direct document lookup by product_id (fastest).
          2. Field query (products where id == product_id) if #1 misses.
          3. Falls back only for legacy non-Impact alerts.
        """
        if impact_campaign_price_quarantined(None, product_id):
            return None

        def offered(row: dict[str, Any]) -> tuple[bool, float | None]:
            if unavailable_stock(row.get("stockAvailability")):
                return False, None
            if str(row.get("source") or "").strip().lower() in {"impact_api", "impact"}:
                row = {**row, "id": product_id}
                source_currency = impact_offer_currency(row)
                if impact_offer_exclusion_reason(row, market) or (
                    currency and source_currency != currency.strip().upper()
                ):
                    return False, None
            return True, self._price_from_doc(row)

        # Strategy 1: document lookup.
        try:
            doc = await asyncio.to_thread(
                db.collection("products").document(product_id).get
            )
            if doc.exists:
                eligible, price = offered(doc.to_dict() or {})
                if not eligible:
                    return None
                if price is not None:
                    return price
        except Exception as exc:
            logger.debug("Direct product fetch failed for %s: %s", product_id, exc)

        # Strategy 2: field query.
        try:
            results = await asyncio.to_thread(
                lambda: list(
                    db.collection("products")
                    .where("id", "==", product_id)
                    .limit(1)
                    .stream()
                )
            )
            if results:
                eligible, price = offered(results[0].to_dict() or {})
                if not eligible:
                    return None
                if price is not None:
                    return price
        except Exception as exc:
            logger.debug("Product field query failed for %s: %s", product_id, exc)

        # A stale saved number is not an authoritative live Impact offer.
        return None if product_id.startswith("impact_") else fallback

    @staticmethod
    def _price_from_doc(data: dict[str, Any]) -> float | None:
        for key in ("newPrice", "price", "currentPrice", "sale_price"):
            value = PriceAlertCheckerService._to_float(data.get(key))
            if value is not None:
                return value
        return None

    # ── Notification record ────────────────────────────────────────────────────

    async def _write_notification_record(
        self,
        *,
        user_id: str,
        data: dict[str, Any],
        latest_price: float,
        currency: str,
        target_price: float | None = None,
        push_sent: bool = False,
    ) -> bool:
        """
        Writes a Firestore notifications record so Flutter can display it
        even when OneSignal or FCM delivery is not configured.
        """
        if not user_id or db is None:
            return False

        product_name = str(data.get("productName") or data.get("name") or "")
        product_id = str(data.get("productId") or "")
        provider = self._push_provider(fcm_sent=push_sent)

        record: dict[str, Any] = {
            "userId": user_id,
            "type": "price_drop",
            "title": f"Price drop: {product_name}" if product_name else "Price drop alert",
            "body": self._notification_body(product_name, latest_price, currency, target_price),
            "productId": product_id,
            "productName": product_name,
            "currentPrice": latest_price,
            "targetPrice": target_price,
            "currency": currency,
            "productImage": str(data.get("productImage") or data.get("image") or ""),
            "affiliateUrl": str(data.get("affiliateUrl") or ""),
            "source": "price_alert_checker",
            "pushProvider": provider,
            "pushSent": push_sent,
            "read": False,
            "createdAt": _now_iso(),
        }
        try:
            await asyncio.to_thread(db.collection("notifications").add, record)
            return True
        except Exception as exc:
            logger.debug(
                "Could not write notification record for user %s: %s", user_id, exc
            )
            return False

    @staticmethod
    def _to_float(value: Any) -> float | None:
        if value is None:
            return None
        try:
            f = float(value)
            return f if f > 0 else None
        except (TypeError, ValueError):
            return None


price_alert_checker_service = PriceAlertCheckerService()
