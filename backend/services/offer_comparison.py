"""Conservative Spain launch gate for *verified* same-product checkout quotes.

Keep this separate from discovery: a similar title or an affiliate-feed price is
not proof that two sellers have the same item, or that the total is payable.
Callers must populate quotes from authorized, independently verified checkout data,
not turn catalog rows into quotes by supplying guessed defaults.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any


def canonical_gtin(value: Any) -> str | None:
    # Preserve leading zeros and reject merchant SKUs, Unicode digits, and placeholders.
    if not isinstance(value, str):
        return None
    digits = value.strip()
    if len(digits) not in (8, 12, 13, 14) or not digits.isascii() or not digits.isdecimal():
        return None
    if len(set(digits)) == 1:
        return None
    checksum = sum(int(d) * (3 if i % 2 == 0 else 1)
                   for i, d in enumerate(reversed(digits[:-1])))
    return digits.zfill(14) if (checksum + int(digits[-1])) % 10 == 0 else None


def _amount(value: Any, *, allow_zero: bool = False) -> Decimal | None:
    if isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or not 0 <= amount <= 1_000_000:
            return None
        cents = amount.quantize(Decimal("0.01"))
        return cents if cents == amount and (allow_zero or cents > 0) else None
    except (InvalidOperation, ValueError):
        return None


def compare_spain_quotes(
    gtin: Any,
    checkout_quotes: Iterable[dict[str, Any]],
    *,
    postal_code: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compare exact new items, verified in EUR in the last 24h for one ZIP.

    Returns only comparable quotes, one per stable merchant ID. One price is
    still useful, but no winner is labeled without two independent merchants.
    """
    now = now or datetime.now(timezone.utc)
    if now.utcoffset() is None:
        raise ValueError("now must carry an explicit timezone")
    key = canonical_gtin(gtin)
    if not key:
        return {"status": "identity_unverified", "offers": [], "bestOfferId": None, "bestOfferIds": []}
    if not (len(postal_code) == 5 and postal_code.isascii() and postal_code.isdecimal()):
        return {"status": "delivery_unverified", "offers": [], "bestOfferId": None, "bestOfferIds": []}

    best_by_seller: dict[str, dict[str, Any]] = {}
    for quote in checkout_quotes:
        if (
            canonical_gtin(quote.get("gtin")) != key
            or quote.get("country") != "ES"
            or quote.get("postalCode") != postal_code
            or quote.get("currency") != "EUR"
            or quote.get("condition") != "new"
            or quote.get("priceType") != "one_time"
            or quote.get("inStock") is not True
            or quote.get("taxIncluded") is not True
            or quote.get("source") not in {"merchant_checkout", "verified_merchant_quote"}
        ):
            continue
        seller = str(quote.get("merchantId") or "").strip().casefold()
        offer_id = str(quote.get("offerId") or "").strip()
        if not seller or not offer_id:
            continue
        subtotal = _amount(quote.get("price"))
        shipping = _amount(quote.get("shipping"), allow_zero=True)
        fees = _amount(quote.get("fees"), allow_zero=True)
        try:
            checked = datetime.fromisoformat(str(quote.get("verifiedAt")))
            if checked.utcoffset() is None or not timedelta(0) <= now - checked <= timedelta(hours=24):
                continue
        except ValueError:
            continue
        if subtotal is None or shipping is None or fees is None:
            continue
        total_cents = int((subtotal + shipping + fees) * 100)
        row = {
            "offerId": offer_id,
            "merchantId": seller,
            "totalCents": total_cents,
            "currency": "EUR",
            "verifiedAt": checked.astimezone(timezone.utc).isoformat(),
        }
        old = best_by_seller.get(seller)
        if old is None or (row["totalCents"], row["offerId"]) < (old["totalCents"], old["offerId"]):
            best_by_seller[seller] = row
    offers = sorted(best_by_seller.values(), key=lambda row: (row["totalCents"], row["merchantId"]))
    comparable = len(offers) >= 2
    best = [row["offerId"] for row in offers if row["totalCents"] == offers[0]["totalCents"]] if comparable else []
    return {
        "status": "comparable" if comparable else "single_offer" if offers else "no_verified_offers",
        "offers": offers,
        "bestOfferId": best[0] if len(best) == 1 else None,
        "bestOfferIds": best,
    }
