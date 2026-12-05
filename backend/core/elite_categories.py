from __future__ import annotations

import re
import unicodedata
from typing import Any

"""Canonical Alvenook category keys (one set, English, lowercase).

Every stored product `category`/`categoryGroup` is one of ELITE_CATEGORIES.
Spanish/French/legacy words (coches, casa y jardín, regalos, moda, ...) are
aliases only: use normalize_category_key() for filters and imports.
"""

ELITE_CATEGORIES: tuple[str, ...] = (
    "fashion",
    "electronics",
    "phones",
    "computers",
    "home",
    "beauty",
    "sports",
    "kids",
    "gaming",
    "food",
    "supermarket",
    "pharmacy",
    "travel",
    "tools",
    "pets",
    "automotive",
    "jewelry",
    "gifts",
    "general",
)

_LEGACY_TO_ELITE: dict[str, str] = {
    "smart watches": "electronics",
    "smartwatches": "electronics",
    "phones": "phones",
    "phone": "phones",
    "electronics": "electronics",
    "electronica": "electronics",
    "electrónica": "electronics",
    "tech": "electronics",
    "gadgets": "electronics",
    "computers": "computers",
    "computer": "computers",
    "laptop": "computers",
    "pc": "computers",
    "beauty": "beauty",
    "belleza": "beauty",
    "skincare": "beauty",
    "makeup": "beauty",
    "perfume": "beauty",
    "cosmetic": "beauty",
    "fashion": "fashion",
    "moda": "fashion",
    "ropa": "fashion",
    "clothes": "fashion",
    "shoes": "fashion",
    "jewelry": "jewelry",
    "jewellery": "jewelry",
    "kitchen": "home",
    "home": "home",
    "casa": "home",
    "hogar": "home",
    "furniture": "home",
    "tools": "tools",
    "herramientas": "tools",
    "cars": "automotive",
    "car": "automotive",
    "automotive": "automotive",
    "auto": "automotive",
    "vehicle": "automotive",
    "kids": "kids",
    "baby": "kids",
    "toys": "kids",
    "gaming": "gaming",
    "gamer": "gaming",
    "fitness": "sports",
    "sports": "sports",
    "sport": "sports",
    "gym": "sports",
    "food": "food",
    "comida": "food",
    "restaurant": "food",
    "supermarket": "supermarket",
    "supermercado": "supermarket",
    "grocery": "supermarket",
    "pharmacy": "pharmacy",
    "farmacia": "pharmacy",
    "health": "pharmacy",
    "travel": "travel",
    "viajes": "travel",
    "hotel": "travel",
    "pets": "pets",
    "mascotas": "pets",
    "general": "general",
    "coche": "automotive",
    "coches": "automotive",
    "vehiculos": "automotive",
    "casa y jardin": "home",
    "jardin": "home",
    "garden": "home",
    "regalos": "gifts",
    "regalo": "gifts",
    "gift": "gifts",
    "gifts": "gifts",
    "gift card": "gifts",
}

# Canonical keys for the special rules below. The app matches these through
# its alias lists (cars -> automotive, home -> home, gifts -> gifts).
CATEGORY_COCHES = "automotive"
CATEGORY_CASA = "home"
CATEGORY_REGALOS = "gifts"

_SOURCE_FIELDS = (
    "categoryPath",
    "categoryName",
    "sourceCategory",
    "storeCategory",
    "subCategory",
    "SubCategory",
    "category",
    "categoryGroup",
)
_NAME_FIELDS = ("name", "title", "fullTitle", "productName")
_STORE_FIELDS = ("store", "campaignName", "CampaignName", "merchant", "programName")

_GIFT_PHRASES = (
    "gift card",
    "gift cards",
    "giftcard",
    "giftcards",
    "tarjeta regalo",
    "tarjetas regalo",
)
_GARDEN_PHRASES = (
    "bat house",
    "bat houses",
    "bird house",
    "bird houses",
    "birdhouse",
    "birdhouses",
    "bee house",
    "bee houses",
    "squirrel house",
    "squirrel houses",
    "wildlife house",
    "wildlife houses",
    "pollinator",
    "home & garden",
    "home and garden",
    "casa y jardin",
    "jardin",
    "garden",
)
_VEHICLE_PHRASES = (
    "coche",
    "coches",
    "automotive",
    "automovil",
    "vehiculo",
    "vehicle",
    "cars",
    "car",
    "suv",
    "motor",
)

_CATEGORY_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("phones", ("iphone", "smartphone", "mobile", "phone", "android phone")),
    ("automotive", ("coche", "coches", "automovil", "vehiculo", "vehicle", "motorcycle", "tire", "suv")),
    ("computers", ("laptop", "notebook", "macbook", "desktop", "pc", "ssd", "monitor")),
    ("electronics", ("camera", "speaker", "headphone", "headphones", "earbuds", "charger", "tablet", "tv", "smartwatch")),
    ("beauty", ("beauty", "makeup", "cosmetic", "perfume", "skincare", "nail", "hair care")),
    ("fashion", ("dress", "shirt", "pants", "jeans", "jacket", "shoe", "sneaker", "bag", "fashion")),
    ("jewelry", ("ring", "necklace", "bracelet", "earring", "jewelry", "gold chain")),
    ("home", ("kitchen", "cookware", "furniture", "lamp", "sofa", "bed", "decor", "home")),
    ("tools", ("drill", "wrench", "screwdriver", "tool", "hardware")),
    ("kids", ("baby", "kid", "children", "toy", "stroller")),
    ("gaming", ("gaming", "playstation", "xbox", "nintendo", "controller")),
    ("sports", ("fitness", "gym", "yoga", "running", "sport", "football")),
    ("food", ("food", "snack", "restaurant", "meal")),
    ("supermarket", ("supermarket", "grocery", "supermercado")),
    ("pharmacy", ("pharmacy", "vitamin", "medicine", "farmacia")),
    ("travel", ("travel", "hotel", "flight", "luggage", "viaje")),
    ("pets", ("pet", "dog", "cat", "mascota")),
]


def _fold(value: Any) -> str:
    text = unicodedata.normalize("NFD", str(value or "").lower())
    return "".join(ch for ch in text if unicodedata.category(ch) != "Mn")


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", _fold(value)).strip()


def _joined(item: dict[str, Any], fields: tuple[str, ...]) -> str:
    return _fold(" ".join(str(item.get(field) or "") for field in fields))


def _has_phrase(hay: str, phrase: str) -> bool:
    needle = _fold(phrase).strip()
    if not needle:
        return False
    return re.search(rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])", hay) is not None


def _any_phrase(hay: str, phrases: tuple[str, ...]) -> str:
    for phrase in phrases:
        if _has_phrase(hay, phrase):
            return phrase
    return ""


def map_to_elite_category(raw: str | None) -> str:
    if not raw:
        return "general"
    key = _slug(raw)
    if key in ELITE_CATEGORIES:
        return key
    if key in _LEGACY_TO_ELITE:
        return _LEGACY_TO_ELITE[key]
    tokens = set(key.split())
    for token, mapped in _LEGACY_TO_ELITE.items():
        parts = set(_slug(token).split())
        if parts and parts <= tokens:
            return mapped
    return "general"


def _keyword_match(hay: str) -> tuple[str, float, str]:
    best = ("general", 0.35, "fallback")
    for category, keywords in _CATEGORY_KEYWORDS:
        hits = [kw for kw in keywords if _has_phrase(hay, kw)]
        if not hits:
            continue
        confidence = min(0.98, 0.72 + len(hits) * 0.08)
        if confidence > best[1]:
            best = (category, confidence, f"matched: {', '.join(hits[:4])}")
    return best


def classify_elite_category(item: dict[str, Any]) -> tuple[str, float, str]:
    """Map a catalog row onto the labels the app already filters.

    Merchant Category / SubCategory / category path win over loose words in
    the description, and words match on boundaries so "flowering" is not a
    ring and "compacto" is not a PC.
    """
    name = _joined(item, _NAME_FIELDS)
    source = _joined(item, _SOURCE_FIELDS)
    store = _joined(item, _STORE_FIELDS)
    description = _fold(item.get("description"))
    labeled = f"{name} {source}".strip()

    gift = _any_phrase(labeled, _GIFT_PHRASES)
    if gift:
        return CATEGORY_REGALOS, 0.97, f"gift card: {gift}"

    garden = _any_phrase(labeled, _GARDEN_PHRASES)
    if garden:
        return CATEGORY_CASA, 0.97, f"home and garden: {garden}"

    if _has_phrase(store, "revel"):
        return CATEGORY_COCHES, 0.96, "revel vehicle subscription"

    vehicle = _any_phrase(source, _VEHICLE_PHRASES) or _any_phrase(name, _VEHICLE_PHRASES)
    if vehicle:
        return CATEGORY_COCHES, 0.95, f"vehicle: {vehicle}"

    best = _keyword_match(labeled)
    if best[0] == "general":
        mapped = map_to_elite_category(source or name)
        if mapped != "general":
            return mapped, 0.9, f"source category: {mapped}"
        if description:
            best = _keyword_match(f"{labeled} {description}")
    return best


def normalize_category_key(value: str | None) -> str:
    """Map any alias or label to the canonical key ('' when empty)."""
    if not value or not str(value).strip():
        return ""
    key = _slug(str(value))
    if key in ELITE_CATEGORIES:
        return key
    if key in _LEGACY_TO_ELITE:
        return _LEGACY_TO_ELITE[key]
    mapped = map_to_elite_category(key)
    return mapped if mapped != "general" else key
