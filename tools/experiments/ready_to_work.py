"""Private ALVENOOK proof of concept. Not connected to a public endpoint.

Each Quote is a single seller basket, not the sum of cached per-item prices.
Only partner data with the exact contents, checkout total and destination
should be allowed to create quotes in a future pilot.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta

_REQUIRED = frozenset({"tool", "battery", "charger"})
_CURRENCY = {"es": "EUR", "us": "USD"}


@dataclass(frozen=True)
class Quote:
    id: str
    store: str
    model: str
    ecosystem: str
    market: str
    currency: str
    destination: str
    includes: frozenset[str]
    item_cents: int
    shipping_cents: int | None
    tax_extra_cents: int | None
    in_stock: bool
    checked_at: datetime
    url: str


@dataclass(frozen=True)
class Result:
    ranked: tuple[tuple[str, int], ...]
    excluded: dict[str, str]

    @property
    def cheapest(self) -> str | None:
        return self.ranked[0][0] if len(self.ranked) >= 2 and self.ranked[0][1] < self.ranked[1][1] else None


def compare(quotes: list[Quote], *, model: str, ecosystem: str, market: str,
            destination: str, owned: frozenset[str], now: datetime) -> Result:
    """Rank complete solutions to the *buyer's need*, not similarly named listings.

    'owned' represents only parts the buyer confirmed for this ecosystem.
    Unknown shipping/tax/stock and commercially stale quotes cannot win.
    """
    if market not in _CURRENCY or not model or not ecosystem or not destination or now.utcoffset() is None:
        raise ValueError("A supported market, delivery destination, verified model and dated check are required")
    if not owned <= {"battery", "charger"}:
        raise ValueError("Only confirmed compatible batteries and chargers may be marked as owned")
    ranked: list[tuple[str, int]] = []
    excluded: dict[str, str] = {}
    seen: set[str] = set()
    for q in quotes:
        if q.id in seen:
            raise ValueError("Duplicate quote ID")
        seen.add(q.id)
        costs = (q.item_cents, q.shipping_cents, q.tax_extra_cents)
        if (q.model, q.ecosystem) != (model, ecosystem):
            reason = "wrong_model_or_system"
        elif (q.market, q.currency, q.destination) != (market, _CURRENCY[market], destination):
            reason = "wrong_delivery_or_currency"
        elif q.checked_at.utcoffset() is None or not now - timedelta(hours=6) <= q.checked_at <= now:
            reason = "quote_expired_or_undated"
        elif q.in_stock is not True:
            reason = "stock_unconfirmed"
        elif not _REQUIRED <= q.includes | owned:
            reason = "missing_parts"
        elif any(type(c) is not int or c < 0 for c in costs) or q.item_cents <= 0:
            reason = "unknown_checkout_total"
        elif not q.store.strip() or not q.url.startswith("https://"):
            reason = "missing_merchant_evidence"
        else:
            assert q.shipping_cents is not None and q.tax_extra_cents is not None
            ranked.append((q.id, q.item_cents + q.shipping_cents + q.tax_extra_cents))
            continue
        excluded[q.id] = reason
    return Result(tuple(sorted(ranked, key=lambda x: (x[1], x[0]))), excluded)
