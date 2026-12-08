from __future__ import annotations

from datetime import datetime
from typing import Any, Optional
from uuid import uuid4

from core.firebase import get_collection


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    text = str(value).strip()
    return text or None


class CouponRepository:
    COLLECTION = 'coupons'

    def __init__(self):
        self.collection = get_collection(self.COLLECTION)

    def create(self, data: dict) -> dict:
        now = datetime.utcnow().isoformat()
        coupon_id = f'coupon_{uuid4().hex[:12]}'
        coupon = {
            'id': coupon_id,
            **data,
            'status': 'pending',
            'verified_works': 0,
            'verified_failed': 0,
            'trust_score': 50,
            'hot_votes': 0,
            'cold_votes': 0,
            'hot_score': 50,
            'created_at': now,
            'updated_at': now,
        }
        self.collection.document(coupon_id).set(coupon)
        return coupon

    def list(self, country: Optional[str] = None, store: Optional[str] = None, limit: int = 50) -> list[dict]:
        limit = max(1, min(limit, 100))
        from services.listing_snapshot import COUPON_FIELDS, coupon_page

        client = getattr(self.collection, '_client', None)
        snapshot = coupon_page(client)
        if snapshot is not None:
            return self._filter_coupons(snapshot, country, store, limit)

        from services.ttl_cache import cached, owner_id

        # Cap the cold read. Active Impact docs can be large; the steady path
        # is the one-document snapshot rebuilt after import.
        read_cap = min(max(limit, 20), 40)
        query = self.collection.where('status', '==', 'active').limit(read_cap)
        select = getattr(query, 'select', None)
        if callable(select):
            try:
                query = select(list(COUPON_FIELDS))
            except Exception:
                pass
        docs = cached(f'coupons_active:{owner_id(self.collection)}', lambda: list(query.stream()))
        items = []
        for doc in docs:
            data = doc.to_dict() or {}
            data['id'] = data.get('id') or doc.id
            items.append(data)
        return self._filter_coupons(items, country, store, limit)

    def _filter_coupons(self, rows: list[dict], country: Optional[str], store: Optional[str], limit: int) -> list[dict]:
        items = []
        for data in rows:
            data = dict(data)
            if country and str(data.get('country', '')).upper() != country.upper():
                continue
            if store and store.lower() not in str(data.get('store', '')).lower():
                continue
            items.append(self._normalize(data))
        items.sort(key=lambda x: (_as_int(x.get('trust_score'), 50), _as_int(x.get('hot_score'), 50), str(x.get('created_at') or '')), reverse=True)
        return items[:limit]

    def verify(self, coupon_id: str, works: bool) -> Optional[dict]:
        ref = self.collection.document(coupon_id)
        snap = ref.get()
        if not snap.exists:
            return None
        data = snap.to_dict() or {}
        good = int(data.get('verified_works', 0)) + (1 if works else 0)
        bad = int(data.get('verified_failed', 0)) + (0 if works else 1)
        total = good + bad
        trust_score = 50 if total == 0 else max(0, min(100, round((good / total) * 100)))
        data.update({
            'verified_works': good,
            'verified_failed': bad,
            'trust_score': trust_score,
            'updated_at': datetime.utcnow().isoformat(),
        })
        ref.set(data, merge=True)
        data['id'] = data.get('id') or coupon_id
        return self._normalize(data)

    def _normalize(self, data: dict) -> dict:
        from importers.impact_prices import unescape_user_text

        data['title'] = unescape_user_text(str(data.get('title') or '').strip())
        data['store'] = unescape_user_text(str(data.get('store') or '').strip())
        code = _as_text(data.get('code'))
        # A deal with only a tracking link is still a deal. Do not invent a code.
        data['code'] = code
        data['description'] = unescape_user_text(str(data.get('description') or ''))
        from services.coupon_labels import normalize_discount_label

        data['discount_label'] = normalize_discount_label(
            unescape_user_text(data.get('discount_label')),
            data.get('source'),
        )
        data['source_url'] = _as_text(data.get('source_url'))
        data['expires_at'] = _as_text(data.get('expires_at'))
        data['created_at'] = _as_text(data.get('created_at')) or _as_text(data.get('updated_at'))
        data['updated_at'] = _as_text(data.get('updated_at')) or data['created_at']
        data['verified_works'] = _as_int(data.get('verified_works', 0))
        data['verified_failed'] = _as_int(data.get('verified_failed', 0))
        data['trust_score'] = _as_int(data.get('trust_score', 50), 50)
        data['hot_votes'] = _as_int(data.get('hot_votes', 0))
        data['cold_votes'] = _as_int(data.get('cold_votes', 0))
        data['hot_score'] = _as_int(data.get('hot_score', 50), 50)
        return data


coupon_repository = CouponRepository()
