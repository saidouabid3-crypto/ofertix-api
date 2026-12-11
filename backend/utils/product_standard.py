from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any

from core.elite_categories import ELITE_CATEGORIES, classify_elite_category
from core.image_validator import filter_valid_images_sync
from utils.price_period import price_period_fields
from services.product_trust_service import impact_reference_confidence, is_impact_catalog_reference

KITCHEN_POSITIVE = {
    'kitchen', 'cookware', 'pan', 'pot', 'knife', 'spoon', 'fork', 'plate', 'cup', 'mug',
    'sink', 'faucet', 'cabinet', 'drawer', 'organizer', 'blender', 'mixer', 'air fryer',
    'oven', 'dish', 'cutting board', 'colander', 'kettle', 'toaster', 'utensil', 'storage jar',
}
KITCHEN_NEGATIVE = {
    'shoe', 'sneaker', 'ring', 'jewelry', 'earring', 'necklace', 'bracelet', 'watch', 'smartwatch',
    'phone', 'iphone', 'samsung', 'dress', 'pants', 'jeans', 'bag', 'makeup', 'wig', 'toy', 'car',
}
SUPPORTED_COUNTRIES = ['es', 'ma', 'dz', 'fr', 'pt', 'it', 'de', 'uk', 'us', 'ca', 'eg', 'sa', 'ae', 'mx']


def _text(value: Any, default: str = '') -> str:
    if value is None:
        return default
    return str(value).strip() or default


def _number(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    raw = str(value).replace('€', '').replace('$', '').replace('EUR', '').replace('USD', '').strip()
    if ',' in raw and '.' in raw:
        raw = raw.replace('.', '').replace(',', '.')
    elif ',' in raw:
        raw = raw.replace(',', '.')
    try:
        return float(raw)
    except Exception:
        return default


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(round(_number(value, default)))
    except Exception:
        return default


def _bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in {'true', '1', 'yes', 'si', 'sí'}
    return default


def _list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]
    if isinstance(value, str) and value.strip():
        return [x.strip() for x in re.split(r'[,|;]', value) if x.strip()]
    return []


def _short_name(title: str) -> str:
    title = re.sub(r'\s+', ' ', title).strip()
    title = re.sub(r'(?i)\b(wholesale|dropshipping|free shipping|hot sale|new arrival|best price)\b', '', title)
    parts = re.split(r'[,|\-–—]', title)
    name = parts[0].strip() if parts else title
    if len(name) < 10 and len(title) > len(name):
        name = title[:85].rsplit(' ', 1)[0]
    if len(name) > 70:
        name = name[:70].rsplit(' ', 1)[0]
    return name or title[:70]


def score_product(item: dict[str, Any]) -> tuple[float, float, float, str]:
    price = _number(item.get('newPrice') or item.get('price'))
    old = _number(item.get('oldPrice'))
    discount = _int(item.get('discount'))
    if discount <= 0 and old > price > 0:
        discount = int(round(((old - price) / old) * 100))
    rating = _number(item.get('rating'))
    reviews = _int(item.get('reviewCount') or item.get('reviews'))
    sold = _int(item.get('soldCount') or item.get('sold') or item.get('orders'))
    has_image = bool(_text(item.get('mainImage') or item.get('image')) or _list(item.get('images')))
    deal = 45 + min(discount, 60) * 0.45 + max(rating - 3, 0) * 8 + min(reviews, 2000) / 120 + min(sold, 5000) / 350
    trust = (55 if has_image else 25) + max(rating - 3, 0) * 12 + min(reviews, 1500) / 60
    quality = 50 + (15 if price > 0 else 0) + (20 if has_image else 0)
    deal, trust, quality = [round(max(0, min(99, x)), 2) for x in (deal, trust, quality)]
    if trust < 45 or quality < 45:
        verdict = 'risky'
    elif deal >= 82 and trust >= 65:
        verdict = 'buy_now'
    elif _text(item.get('priceAccuracy'), 'estimated') == 'estimated':
        verdict = 'check_store'
    else:
        verdict = 'safe_deal'
    return deal, trust, quality, verdict


def product_fingerprint(item: dict[str, Any]) -> str:
    raw = '|'.join([
        _text(item.get('store')).lower(),
        re.sub(r'[^a-z0-9]+', ' ', _text(item.get('name') or item.get('title')).lower()).strip(),
        str(round(_number(item.get('newPrice') or item.get('price')), 2)),
    ])
    return hashlib.sha1(raw.encode('utf-8')).hexdigest()


def normalize_product(item: dict[str, Any], *, fallback_country: str = 'global') -> dict[str, Any]:
    full_title = _text(item.get('fullTitle') or item.get('title') or item.get('name'), 'Product')
    name = _short_name(_text(item.get('name'), full_title))
    image = _text(item.get('mainImage') or item.get('image') or item.get('imageUrl') or item.get('image_url'))
    images_raw: list[str] = []
    for img in [image, *_list(item.get('images') or item.get('imageUrls') or item.get('gallery'))]:
        if img and img.startswith('http') and img not in images_raw:
            images_raw.append(img)

    try:
        images = filter_valid_images_sync(images_raw, max_images=3)
    except Exception:
        images = images_raw[:3]

    stored = str(item.get('categoryGroup') or '').strip().lower()
    other = str(item.get('category') or '').strip().lower()
    # Import already stored the English key on both fields. Home builds the
    # feed from that snapshot; classifying every description again is the
    # work that kept /home-feed open after the Firestore read had finished.
    if stored in ELITE_CATEGORIES and stored == other and stored != 'general':
        try:
            confidence = float(item.get('categoryConfidence') or 0.9)
        except (TypeError, ValueError):
            confidence = 0.9
        category, confidence, reason = stored, max(0.0, min(confidence, 1.0)), 'stored'
    else:
        category, confidence, reason = classify_elite_category({**item, 'name': name, 'title': full_title})

    price = _number(item.get('newPrice') or item.get('price') or item.get('sale_price'))
    old = _number(item.get('oldPrice') or item.get('old_price') or item.get('original_price'))
    discount = _int(item.get('discount'))
    if discount <= 0 and old > price > 0:
        discount = int(round(((old - price) / old) * 100))

    country = _text(item.get('countryCode') or item.get('country') or fallback_country, 'global').lower()
    available = [x.lower() for x in _list(item.get('availableCountries'))]
    ships = [x.lower() for x in _list(item.get('shipsTo'))]

    deal, trust, quality, _formula_verdict = score_product({
        **item,
        'newPrice': price,
        'oldPrice': old,
        'discount': discount,
        'images': images,
        'category': category,
    })
    # score_product's label is a formula, not a review or a price-history
    # verdict. Only an explicitly sourced verdict is sent to the app.
    verdict_source = _text(item.get('verdictSource')).lower()
    stored_verdict = _text(item.get('aiVerdict') or item.get('verdict'))
    real_verdict = stored_verdict if verdict_source in {'human', 'moderator', 'merchant'} else ''

    status = _text(item.get('status'), 'active').lower()
    visible = _bool(item.get('visibleToUsers'), True)
    is_expired = _bool(item.get('isExpired'), False)
    admin_issue = _text(item.get('adminIssue'))

    if is_expired:
        status = 'expired'
        visible = False

    if not images or price <= 0 or confidence < 0.55:
        status = 'needs_market_review'
        visible = False
        admin_issue = admin_issue or 'quality_gate_failed'

    if category == 'home':
        hay = f"{name} {full_title} {_text(item.get('description'))}".lower()
        if any(n in hay for n in KITCHEN_NEGATIVE) and any(p in hay for p in KITCHEN_POSITIVE):
            pass
        elif any(n in hay for n in KITCHEN_NEGATIVE):
            status = 'needs_market_review'
            visible = False
            admin_issue = 'category_home_negative_match'

    affiliate_url = _text(item.get('affiliateUrl') or item.get('affiliate_url') or item.get('productUrl') or item.get('url'))

    normalized = dict(item)
    normalized.update({
        'name': name,
        'fullTitle': full_title,
        'description': _text(item.get('description'), full_title),
        'mainImage': images[0] if images else image,
        'image': images[0] if images else image,
        'images': images,
        'newPrice': price,
        'oldPrice': old,
        'discount': discount,
        'store': _text(item.get('store') or item.get('merchant') or item.get('source'), 'Store'),
        'category': category,
        'categoryGroup': category,
        'categoryConfidence': confidence,
        'categoryReason': reason,
        'countryCode': country,
        'country': country,
        'availableCountries': available,
        'shipsTo': ships,
        'currency': _text(item.get('currency'), 'EUR'),
        'rating': _number(item.get('rating')),
        'reviewCount': _int(item.get('reviewCount') or item.get('reviews')),
        'soldCount': _int(item.get('soldCount') or item.get('sold') or item.get('orders')),
        'dealScore': deal,
        'trustScore': trust,
        'qualityScore': quality,
        'verdict': real_verdict or None,
        'aiVerdict': real_verdict or None,
        'aiVerdictLabel': None,
        'priceAccuracy': _text(item.get('priceAccuracy'), 'estimated'),
        'priceSource': _text(item.get('priceSource'), 'feed'),
        'finalPriceInStore': _bool(item.get('finalPriceInStore'), True),
        'visibleToUsers': visible,
        'status': status,
        'isExpired': is_expired,
        'adminIssue': admin_issue,
        'affiliateUrl': affiliate_url,
        'fingerprint': _text(item.get('fingerprint')) or product_fingerprint({'store': item.get('store'), 'name': name, 'newPrice': price}),
        'updatedAt': item.get('updatedAt') or datetime.now(timezone.utc).isoformat(),
    })
    if is_impact_catalog_reference(item):
        normalized['priceConfidence'] = (
            impact_reference_confidence(item.get('priceConfidence')) if price > 0 else 'missing'
        )
        normalized['priceAccuracy'] = 'estimated'
        normalized['finalPriceInStore'] = True
    normalized.update(price_period_fields({**item, **normalized}))
    return normalized
