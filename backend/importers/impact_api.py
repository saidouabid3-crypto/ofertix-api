"""Import real Impact.com catalog items into the Alvenook Firestore catalog.

Reads the partner account configured by IMPACT_ACCOUNT_SID and IMPACT_AUTH_TOKEN.
Pages catalogs one response at a time so a 512 MB process never holds the feed.
Writes nothing unless a caller asks it to. The dry-run command is:

    python -m importers.impact_api --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable
from urllib.parse import quote

import httpx

from core.market_config import SUPPORTED_MARKETS
from importers.impact_prices import (
    unavailable_stock,
    PRICE_SCALE_MAJOR,
    decode_catalog_text,
    impact_amount,
    impact_campaign_price_quarantined,
    price_discount,
)
from services.offer_comparison import canonical_gtin
from utils.price_period import price_period_fields
from utils.product_normalizer import clean_text
from utils.product_standard import normalize_product

_CURRENCY_CODE = re.compile(r"^[A-Z]{3}$")


def resolve_currency(*candidates: Any) -> str:
    """First real ISO currency code. Never invent EUR."""
    for raw in candidates:
        code = clean_text(raw).upper()
        if _CURRENCY_CODE.fullmatch(code):
            return code
    return ""

logger = logging.getLogger("ofertix.impact_api")

API_ROOT = "https://api.impact.com/Mediapartners"
TIMEOUT_SECONDS = 30.0
MAX_ATTEMPTS = 4
SOURCE = "impact_api"
AFFILIATE_NETWORK = "impact"
PRICE_SOURCE = "impact_catalog_api"
COUPON_SOURCE = "impact"
STATUS_COLLECTION = "jobs_status"
STATUS_DOC = "impact_import"
DEFAULT_PAGE_SIZE = 100
DEFAULT_MAX_ITEMS = 2000  # global ceiling per run
DEFAULT_MAX_ITEMS_PER_CATALOG = 200
PRODIRECT_ES_CAMPAIGN = "27940"
PRODIRECT_ES_CATALOG = "39300"
PRODIRECT_ITEMS_PER_RUN = 200
PRODIRECT_CURSOR_DOC = "prodirect_es_catalog_cursor"
INDEX_COLLECTION = "import_state"
GET_ALL_CHUNK = 100
DEFAULT_TARGET_COUNTRY = "es"
MISS_LIMIT = 2
HEARTBEAT_STALE_SECONDS = 300
BATCH_LIMIT = 400
PRODUCTS = "products"
COUPONS = "coupons"

_PROCESS_LOCK = threading.Lock()


class _SecretRedactor(logging.Filter):
    """Drop credential text if a log line ever contains it."""

    def __init__(self) -> None:
        super().__init__()
        self.secrets: tuple[str, ...] = ()

    def filter(self, record: logging.LogRecord) -> bool:
        if not self.secrets:
            return True
        message = record.getMessage()
        redacted = message
        for secret in self.secrets:
            redacted = redacted.replace(secret, "[redacted]")
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


_REDACTOR = _SecretRedactor()
if not any(isinstance(existing, _SecretRedactor) for existing in logger.filters):
    logger.addFilter(_REDACTOR)


class ImpactConfigError(RuntimeError):
    def __init__(self, missing: list[str]) -> None:
        self.missing = list(missing)
        names = ", ".join(self.missing)
        super().__init__(f"Impact import is missing required configuration: {names}.")


class ImpactImportBusy(RuntimeError):
    def __init__(self) -> None:
        super().__init__("An Impact import is already running.")


class ImpactNotReady(RuntimeError):
    def __init__(self, message: str) -> None:
        super().__init__(message)


class ImpactApiError(RuntimeError):
    pass


@dataclass
class ImpactSettings:
    account_sid: str
    auth_token: str
    target_country: str = DEFAULT_TARGET_COUNTRY
    max_items: int = DEFAULT_MAX_ITEMS
    max_items_per_catalog: int = DEFAULT_MAX_ITEMS_PER_CATALOG
    page_size: int = DEFAULT_PAGE_SIZE
    allowlist: set[str] = field(default_factory=set)
    # Tokens that should be fetched before USD/global catalogs. A 3-letter
    # token is a currency, EU means an EU-wide service area, and a 2-letter
    # token is a country. This never converts a price.
    catalog_priority: tuple[str, ...] = ("EUR", "ES", "EU")

    def secrets(self) -> list[str]:
        return [self.account_sid, self.auth_token]


@dataclass
class MarketDecision:
    """How a kept campaign is allowed to appear in the catalog."""

    country_code: str
    ships_to: list[str]
    available_countries: list[str]
    explicitly_global: bool
    allowlisted: bool = False


def load_settings() -> ImpactSettings:
    missing: list[str] = []
    account_sid = os.getenv("IMPACT_ACCOUNT_SID", "").strip()
    auth_token = os.getenv("IMPACT_AUTH_TOKEN", "").strip()
    if not account_sid:
        missing.append("IMPACT_ACCOUNT_SID")
    if not auth_token:
        missing.append("IMPACT_AUTH_TOKEN")
    if missing:
        raise ImpactConfigError(missing)

    target = os.getenv("IMPACT_TARGET_COUNTRY", DEFAULT_TARGET_COUNTRY).strip().lower()
    if target in {"spain", "esp", "españa", "espana"}:
        target = "es"
    if target not in SUPPORTED_MARKETS or target == "other":
        target = DEFAULT_TARGET_COUNTRY

    return ImpactSettings(
        account_sid=account_sid,
        auth_token=auth_token,
        target_country=target,
        max_items=_positive_int("IMPACT_MAX_ITEMS_PER_RUN", DEFAULT_MAX_ITEMS),
        max_items_per_catalog=_positive_int("IMPACT_MAX_ITEMS_PER_CATALOG", DEFAULT_MAX_ITEMS_PER_CATALOG),
        page_size=min(200, _positive_int("IMPACT_PAGE_SIZE", DEFAULT_PAGE_SIZE)),
        allowlist=_allowlist(os.getenv("IMPACT_CAMPAIGN_ALLOWLIST", "")),
        catalog_priority=_priority_tokens(os.getenv("IMPACT_CATALOG_PRIORITY", "")),
    )


def _positive_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _allowlist(raw: str) -> set[str]:
    return {part.strip() for part in re.split(r"[,;\s]+", raw) if part.strip()}


def _priority_tokens(raw: str) -> tuple[str, ...]:
    """IMPACT_CATALOG_PRIORITY=EUR,ES,EU. Empty means that default."""
    tokens: list[str] = []
    for part in raw.split(","):
        token = part.strip().upper()
        if token in {"SPAIN", "ESP", "ESPAÑA", "ESPANA"}:
            token = "ES"
        if token in {"EUROPE", "EUROPEANUNION", "EEA"}:
            token = "EU"
        if token and token not in tokens:
            tokens.append(token)
    return tuple(tokens) or ("EUR", "ES", "EU")


def _iso(moment: datetime | None = None) -> str:
    return (moment or datetime.now(timezone.utc)).isoformat()


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        raw = raw + "T00:00:00+00:00"
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _entities(value: Any) -> list[dict[str, Any]]:
    """Accept a JSON list, one object, or an XML-style single-key wrapper."""
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if isinstance(value, dict):
        if len(value) == 1:
            inner = next(iter(value.values()))
            if isinstance(inner, (list, dict)):
                return _entities(inner)
        return [value]
    return []


def _pick(payload: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in payload:
            return payload[key]
    folded = {str(key).lower(): item for key, item in payload.items()}
    for key in keys:
        if key.lower() in folded:
            return folded[key.lower()]
    return None


def _page_count(payload: dict[str, Any]) -> int | None:
    for key in ("@numpages", "numpages", "NumPages"):
        if key not in payload:
            continue
        raw = str(payload.get(key) or "").strip()
        if not raw:
            return None
        try:
            return int(float(raw))
        except ValueError:
            return None
    return None


def _walk_strings(value: Any) -> list[str]:
    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, str):
            text = node.strip()
            if text:
                found.append(text)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            for item in node.values():
                walk(item)

    walk(value)
    return found


def _region_tokens(value: Any) -> list[str]:
    tokens: list[str] = []
    for text in _walk_strings(value):
        for part in re.split(r"[,|;]", text):
            cleaned = part.strip()
            if cleaned:
                tokens.append(cleaned)
    return tokens


def _http_urls(*values: Any) -> list[str]:
    urls: list[str] = []
    for value in values:
        for text in _walk_strings(value):
            for part in re.split(r"[|\s]+", text):
                if part.startswith(("http://", "https://")) and part not in urls:
                    urls.append(part)
    return urls


from services.coupon_labels import impact_discount_label  # noqa: E402


def https_url(url: str) -> str:
    """Android blocks cleartext http images; store https instead."""
    text = str(url or "").strip()
    if text.lower().startswith("http://"):
        return "https://" + text[7:]
    return text


def impact_doc_id(campaign_id: str, catalog_item_id: str) -> str:
    def piece(value: str) -> str:
        return clean_text(value).replace("/", "_")

    return f"impact_{piece(campaign_id)}_{piece(catalog_item_id)}"


_STORE_TAIL = re.compile(
    r"(?i)(?:"
    r"\s*[(\[{]\s*(?:spain|españa|espana|es|eu|europe)\s*[)\]}]\s*"
    r"|\s*[-–—|/]\s*(?:spain|españa|espana|es|eu|europe|affiliate(?:\s+program)?|partner(?:\s+program)?)\s*"
    r"|\s+(?:spain|españa|espana|es|eu|europe|affiliate(?:\s+program)?|partner(?:\s+program)?)\s*"
    r")$"
)


def clean_store_name(name: str) -> str:
    cleaned = re.sub(r"\s+", " ", clean_text(name))
    original = cleaned
    for _ in range(3):
        nxt = _STORE_TAIL.sub("", cleaned).strip(" -–—|/")
        if not nxt or nxt == cleaned:
            break
        cleaned = nxt
    return cleaned or original


_REGION_NAMES = {
    "es": "es",
    "esp": "es",
    "spain": "es",
    "espana": "es",
    "españa": "es",
    "fr": "fr",
    "france": "fr",
    "pt": "pt",
    "portugal": "pt",
    "it": "it",
    "italy": "it",
    "italia": "it",
    "de": "de",
    "germany": "de",
    "deutschland": "de",
    "uk": "uk",
    "gb": "uk",
    "unitedkingdom": "uk",
    "greatbritain": "uk",
    "us": "us",
    "usa": "us",
    "unitedstates": "us",
    "ma": "ma",
    "morocco": "ma",
    "dz": "dz",
    "algeria": "dz",
    "ca": "ca",
    "canada": "ca",
    "eg": "eg",
    "egypt": "eg",
    "sa": "sa",
    "saudiarabia": "sa",
    "ae": "ae",
    "uae": "ae",
    "unitedarabemirates": "ae",
    "mx": "mx",
    "mexico": "mx",
    "nl": "nl",
    "netherlands": "nl",
    "holland": "nl",
    "be": "be",
    "belgium": "be",
    "at": "at",
    "austria": "at",
    "ie": "ie",
    "ireland": "ie",
    "pl": "pl",
    "poland": "pl",
    "se": "se",
    "sweden": "se",
    "dk": "dk",
    "denmark": "dk",
    "fi": "fi",
    "finland": "fi",
    "gr": "gr",
    "greece": "gr",
    "cz": "cz",
    "czechia": "cz",
    "czechrepublic": "cz",
    "hu": "hu",
    "hungary": "hu",
    "ro": "ro",
    "romania": "ro",
    "bg": "bg",
    "bulgaria": "bg",
    "hr": "hr",
    "croatia": "hr",
    "sk": "sk",
    "slovakia": "sk",
    "si": "si",
    "slovenia": "si",
    "lt": "lt",
    "lithuania": "lt",
    "lv": "lv",
    "latvia": "lv",
    "ee": "ee",
    "estonia": "ee",
    "lu": "lu",
    "luxembourg": "lu",
    "mt": "mt",
    "malta": "mt",
    "cy": "cy",
    "cyprus": "cy",
}
_EU_WIDE = {
    "eu",
    "europe",
    "europeanunion",
    "eea",
    "eurozone",
    "schengen",
    "europeaneconomicarea",
}
_WORLDWIDE = {"worldwide", "world", "global", "international", "all", "any"}
_EU_SHIP = ("es", "fr", "pt", "it", "de")


def _token_key(token: str) -> str:
    return re.sub(r"[^a-z0-9ñ]+", "", token.lower())


@dataclass(frozen=True)
class _RegionParse:
    codes: list[str]
    eu_wide: bool = False
    worldwide: bool = False
    unknown: bool = False


def _parse_region_value(value: Any) -> _RegionParse | None:
    """Turn ShippingRegions or ServiceAreas into country codes. None when empty."""
    tokens = _region_tokens(value)
    if not tokens:
        return None
    codes: list[str] = []
    unknown = False
    eu_wide = False
    worldwide = False
    for token in tokens:
        key = _token_key(token)
        if not key:
            continue
        if key in _EU_WIDE:
            eu_wide = True
            continue
        if key in _WORLDWIDE:
            worldwide = True
            continue
        code = _REGION_NAMES.get(key)
        if code is None:
            unknown = True
            continue
        if code not in codes:
            codes.append(code)
    if not codes and not eu_wide and not worldwide and not unknown:
        return None
    return _RegionParse(codes=codes, eu_wide=eu_wide, worldwide=worldwide, unknown=unknown)


def _supported(codes: Iterable[str]) -> list[str]:
    kept: list[str] = []
    for code in codes:
        if code in SUPPORTED_MARKETS and code != "other" and code not in kept:
            kept.append(code)
    return kept


def contract_is_active(campaign: dict[str, Any]) -> bool:
    """InsertionOrderStatus=Active still returns suspended contracts.

    When ContractStatus is present, it has to be Active. A missing or blank
    field stays eligible so older payloads are not dropped.
    """
    if "ContractStatus" not in campaign:
        return True
    status = clean_text(campaign.get("ContractStatus"))
    if not status:
        return True
    return status.lower() == "active"


def classify_campaign(campaign: dict[str, Any], settings: ImpactSettings) -> MarketDecision | None:
    """Keep Spain, EU-wide shipping that includes Spain, or an explicit allowlist id."""
    campaign_id = clean_text(campaign.get("CampaignId"))
    allowlisted = campaign_id in settings.allowlist
    target = settings.target_country
    parsed = _parse_region_value(campaign.get("ShippingRegions"))
    codes = list(parsed.codes) if parsed else []
    unknown = bool(parsed and parsed.unknown)
    eu_wide = bool(parsed and parsed.eu_wide)
    worldwide = bool(parsed and parsed.worldwide)

    if worldwide:
        ships = _supported(SUPPORTED_MARKETS.keys())
        return _decision("global", ships, explicitly_global=True, allowlisted=allowlisted)
    if eu_wide:
        ships = _supported([*_EU_SHIP, *codes])
        if target not in ships and not allowlisted:
            return None
        if target not in ships and allowlisted:
            ships = _supported([target, *ships])
        return _decision("global", ships, explicitly_global=True, allowlisted=allowlisted)
    if target in codes and (unknown or len(codes) > 1):
        ships = _supported(codes)
        if target not in ships:
            return None
        return _decision("global", ships, explicitly_global=True, allowlisted=allowlisted)
    if codes == [target]:
        return _decision(target, [target], explicitly_global=False, allowlisted=allowlisted)
    # The joined ProDirect Spain program and its own ES storefront were
    # verified independently. Its active program may omit ShippingRegions.
    # Do not use this proof to override an explicitly non-Spain region.
    if campaign_id == PRODIRECT_ES_CAMPAIGN and target == "es" and parsed is None:
        return _decision("es", ["es"], explicitly_global=False, allowlisted=True)
    if not allowlisted:
        return None
    if codes:
        country = codes[0] if len(codes) == 1 else "global"
        ships = _supported(codes)
        return _decision(
            country,
            ships,
            explicitly_global=country == "global" and bool(ships),
            allowlisted=True,
        )
    return _decision(target, [target], explicitly_global=False, allowlisted=True)


def _decision(
    country: str,
    ships: list[str],
    *,
    explicitly_global: bool,
    allowlisted: bool,
) -> MarketDecision:
    return MarketDecision(
        country_code=country,
        ships_to=list(ships),
        available_countries=list(ships) or ([country] if country != "global" else []),
        explicitly_global=explicitly_global,
        allowlisted=allowlisted,
    )


def _description(item: dict[str, Any], title: str) -> str:
    text = decode_catalog_text(item.get("Description"))
    if text:
        return text
    bullets = [decode_catalog_text(part) for part in _walk_strings(item.get("Bullets"))]
    bullets = [part for part in bullets if part]
    return " ".join(bullets) or title


def _category_path(category: str, subcategory: str) -> str:
    if category and subcategory and subcategory.lower() != category.lower():
        return f"{category} > {subcategory}"
    return category or subcategory


def _discount(_item: dict[str, Any], new_price: float, old_price: float) -> int:
    """Discount from the two prices only. A partner percentage is not copied."""
    return price_discount(new_price, old_price)


def _first_promotion(item: dict[str, Any]) -> dict[str, Any] | None:
    promos = _entities(item.get("Promotions"))
    return promos[0] if promos else None


def _promotion_end(value: Any) -> str:
    text = clean_text(value)
    if not text:
        return ""
    if "/" in text and "T" not in text.split("/")[0]:
        end = text.split("/")[-1].strip()
        return end
    parsed = _parse_time(text)
    return parsed.date().isoformat() if parsed else ""


def _redemption_code(record: dict[str, Any]) -> str:
    """Code only when the partner published one.

    Promotions use GenericRedemptionCode. Deals publish DefaultPromoCode.
    Ads publish DealDefaultPromoCode, which is often set when the deal's
    own code is blank. An empty value stays off the document.
    """
    for key in ("GenericRedemptionCode", "DefaultPromoCode", "DealDefaultPromoCode"):
        code = clean_text(record.get(key))
        if code:
            return code
    return ""


def _record_expired(record: dict[str, Any], now: str) -> bool:
    """True when the partner marked the offer expired or its end is past."""
    moment = _parse_time(now) or datetime.now(timezone.utc)
    state = clean_text(record.get("DealState") or record.get("State")).upper()
    if state == "EXPIRED":
        return True
    for key in ("EndDate", "DealEndDate"):
        parsed = _parse_time(record.get(key))
        if parsed is not None and parsed < moment:
            return True
    return False


def _normalize_offline(draft: dict[str, Any]) -> dict[str, Any]:
    """Run normalize_product while an event loop exists.

    The image helper then keeps real http(s) URLs and does not HEAD them.
    A HEAD against every catalog image would blow the request budget on the
    512 MB instance, and a failed HEAD is not a reason to invent a picture.
    """

    async def _run() -> dict[str, Any]:
        return normalize_product(draft)

    return asyncio.run(_run())


def _exact_gtin(item: dict[str, Any]) -> str | None:
    values = {
        valid for key in ("Gtin", "GTIN", "EAN", "Ean", "EAN13", "UPC", "Upc")
        if (valid := canonical_gtin(item.get(key))) is not None
    }
    return next(iter(values)) if len(values) == 1 else None


def _prodirect_feed(campaign_id: str, catalog_id: str, country: str) -> bool:
    return campaign_id == PRODIRECT_ES_CAMPAIGN and catalog_id == PRODIRECT_ES_CATALOG and country == "es"


def map_impact_item(
    item: dict[str, Any],
    *,
    market: MarketDecision,
    catalog_id: str,
    now: str,
    run_id: str,
    feed_updated_at: str = "",
    catalog_currency: str = "",
) -> tuple[str, dict[str, Any]] | None:
    if unavailable_stock(item.get("StockAvailability")):
        return None

    campaign_id = clean_text(item.get("CampaignId"))
    catalog_item_id = clean_text(item.get("CatalogItemId"))
    if not campaign_id or not catalog_item_id:
        return None
    if impact_campaign_price_quarantined(campaign_id, impact_doc_id(campaign_id, catalog_item_id)):
        return None
    supplied_currencies = {
        clean_text(item.get(key)).upper() for key in ("CurrencyCode", "Currency")
        if clean_text(item.get(key))
    }
    if len(supplied_currencies) > 1 or any(
        not _CURRENCY_CODE.fullmatch(code) for code in supplied_currencies
    ):
        return None
    item_currency = next(iter(supplied_currencies), "")
    feed_currency = resolve_currency(catalog_currency)
    currency = item_currency or feed_currency
    # Prefer a product's explicit listed currency. Bad or missing source
    # currency is an unusable price, not a license to invent EUR.
    if not currency or (item_currency and feed_currency and item_currency != feed_currency):
        return None
    prodirect = _prodirect_feed(campaign_id, clean_text(catalog_id), market.country_code)
    if campaign_id == PRODIRECT_ES_CAMPAIGN and not prodirect:
        return None
    gtin = _exact_gtin(item)
    if prodirect:
        if clean_text(item.get("CatalogId")) not in {"", PRODIRECT_ES_CATALOG}:
            return None
        # Some feeds send SKU-only rows, stale items or unlabelled prices.
        # Neither an unrelated barcode nor a guessed EUR price is an offer.
        declared = {
            c for key in ("CurrencyCode", "Currency") if (c := resolve_currency(item.get(key)))
        }
        confirmed_currency = declared or {resolve_currency(catalog_currency)}
        stock = re.sub(r"[^a-z]", "", str(item.get("StockAvailability") or "").lower())
        if not gtin or confirmed_currency != {"EUR"} or stock not in {"y", "instock", "available", "true"}:
            return None

    title = decode_catalog_text(item.get("Name"))
    affiliate_url = clean_text(item.get("Url"))
    images = [https_url(url) for url in _http_urls(item.get("ImageUrl"), item.get("AdditionalImageUrls"))]
    if prodirect:
        from services.prodirect_spain_catalog import _direct_link, _photo
        images = [photo for img in images if (photo := _photo(img)) is not None]
        if _direct_link(affiliate_url) is None:
            return None
    # Campaign and catalog ids both count: the item and the parent catalog
    # carry them, and a row is scaled only when one of those ids is a proven
    # integer-cent catalog. The currency code is not changed.
    price_ids = (
        campaign_id,
        item.get("CatalogId"),
        catalog_id,
    )
    new_price = impact_amount(item.get("CurrentPrice"), *price_ids)
    if not title or not affiliate_url.startswith(("http://", "https://")) or not images or new_price <= 0:
        return None

    original = 0 if prodirect else impact_amount(item.get("OriginalPrice"), *price_ids)
    old_price = original if original > new_price else 0.0
    category = clean_text(item.get("Category"))
    subcategory = clean_text(item.get("SubCategory"))
    mobile = "" if prodirect else clean_text(item.get("MobileUrl"))
    expired = False
    expiration = _parse_time(item.get("ExpirationDate"))
    if expiration is not None and expiration < datetime.now(timezone.utc):
        expired = True

    draft: dict[str, Any] = {
        "id": impact_doc_id(campaign_id, catalog_item_id),
        "name": title,
        "fullTitle": title,
        "description": _description(item, title),
        "image": images[0],
        "mainImage": images[0],
        "images": images,
        "newPrice": new_price,
        "oldPrice": old_price,
        "discount": _discount(item, new_price, old_price),
        "priceScale": PRICE_SCALE_MAJOR,
        "store": clean_store_name(clean_text(item.get("CampaignName"))),
        "campaignId": campaign_id,
        "catalogId": clean_text(item.get("CatalogId")) or clean_text(catalog_id),
        "catalogItemId": catalog_item_id,
        "brand": clean_text(item.get("Manufacturer")),
        "affiliateUrl": affiliate_url,
        "mobileAffiliateUrl": mobile if mobile.startswith(("http://", "https://")) else "",
        "gtin": gtin if prodirect else (gtin or clean_text(item.get("Gtin"))),
        "mpn": clean_text(item.get("Mpn")),
        "asin": clean_text(item.get("Asin")),
        "categoryName": category,
        "categoryPath": _category_path(category, subcategory),
        "category": category,
        "source": SOURCE,
        "affiliateNetwork": AFFILIATE_NETWORK,
        "priceSource": PRICE_SOURCE,
        "priceAccuracy": "catalog",
        "status": "expired" if expired else "active",
        "visibleToUsers": not expired,
        "isExpired": expired,
        "lastSeenAt": now,
        "updatedAt": now,
        "feedUpdatedAt": feed_updated_at or now,
        "impactRunId": run_id,
        "impactMissStreak": 0,
        "countryCode": market.country_code,
        "country": market.country_code,
        "availableCountries": list(market.available_countries),
        "shipsTo": list(market.ships_to),
        "isExplicitlyGlobal": market.explicitly_global,
        "pickupOnly": False,
        "rating": 0,
        "reviewCount": 0,
        "soldCount": 0,
    }
    if clean_text(item.get("StockAvailability")):
        draft["stockAvailability"] = clean_text(item.get("StockAvailability"))

    promo = None if prodirect else _first_promotion(item)
    if promo:
        code = _redemption_code(promo)
        promo_title = decode_catalog_text(promo.get("PromotionTitle"))
        valid_until = _promotion_end(promo.get("PromotionEffectiveDates") or promo.get("EndDate"))
        if code:
            draft["promoCode"] = code
        if promo_title:
            draft["promoTitle"] = promo_title
        if valid_until:
            draft["promoValidUntil"] = valid_until

    draft["currency"] = currency
    draft["currencyCode"] = currency
    if feed_currency:
        draft["catalogCurrency"] = feed_currency
    draft["priceCurrencySource"] = "impact_item" if item_currency else "impact_catalog"

    product = _normalize_offline(draft)
    product["images"] = images
    product["image"] = images[0]
    product["mainImage"] = images[0]
    product["source"] = SOURCE
    product["affiliateNetwork"] = AFFILIATE_NETWORK
    product["priceSource"] = PRICE_SOURCE
    # normalize_product defaults a missing currency to EUR. Put the partner
    # code back, or clear it when the catalog did not send one.
    product["currency"] = currency or None
    if currency:
        product["currencyCode"] = currency
    product.update(price_period_fields(product))
    product["newPrice"] = new_price
    product["oldPrice"] = old_price
    product["discount"] = price_discount(new_price, old_price)
    product["priceScale"] = PRICE_SCALE_MAJOR
    product["rating"] = 0
    product["reviewCount"] = 0
    product["soldCount"] = 0
    product["countryCode"] = market.country_code
    product["country"] = market.country_code
    product["availableCountries"] = list(market.available_countries)
    product["shipsTo"] = list(market.ships_to)
    product["isExplicitlyGlobal"] = market.explicitly_global
    product["isExpired"] = expired
    product["status"] = "expired" if expired else "active"
    product["visibleToUsers"] = not expired
    product["publicVisible"] = not expired
    product["affiliateUrl"] = affiliate_url
    if prodirect:
        product["priceAccuracy"] = "estimated"
        product["finalPriceInStore"] = True
        product["priceType"] = "one_time"
        product["oldPrice"] = 0.0
        product["discount"] = 0
        product["size"] = clean_text(item.get("Size"))[:24]
    return product["id"], product


def map_coupon(
    record: dict[str, Any],
    *,
    campaign: dict[str, Any],
    kind: str,
    now: str,
) -> tuple[str, dict[str, Any]] | None:
    if kind == "ad":
        # Coupon creatives, and any ad that actually carries a code.
        # Banners and text links with no code are not coupons.
        if _record_expired(record, now):
            return None
        ad_type = clean_text(record.get("Type")).upper()
        if ad_type != "COUPON" and not _redemption_code(record):
            return None
        title = decode_catalog_text(record.get("Name") or record.get("DealName") or record.get("Description"))
        identity = clean_text(record.get("Id"))
        campaign_id = clean_text(record.get("CampaignId") or campaign.get("CampaignId"))
        doc_id = f"impact_ad_{campaign_id}_{identity}".replace("/", "_")
        expires = _promotion_end(record.get("DealEndDate") or record.get("EndDate"))
        description = decode_catalog_text(record.get("Description") or record.get("DealDescription") or title)
    elif kind == "deal":
        title = decode_catalog_text(record.get("Name") or record.get("PromotionTitle"))
        identity = clean_text(record.get("Id"))
        campaign_id = clean_text(record.get("CampaignId") or campaign.get("CampaignId"))
        doc_id = f"impact_deal_{campaign_id}_{identity}".replace("/", "_")
        expires = _promotion_end(record.get("EndDate"))
        description = decode_catalog_text(record.get("Description"))
    else:
        title = decode_catalog_text(record.get("PromotionTitle"))
        identity = clean_text(record.get("PromotionIds") or record.get("Id"))
        doc_id = f"impact_promo_{identity}".replace("/", "_")
        expires = _promotion_end(record.get("PromotionEffectiveDates") or record.get("EndDate"))
        description = title
    if not title or not identity or doc_id in {"impact_deal__", "impact_promo_", "impact_ad_", "impact_ad__"}:
        return None

    store = clean_store_name(
        clean_text(campaign.get("CampaignName") or record.get("CampaignName") or record.get("AdvertiserName") or "Impact")
    )
    # The ad's own tracking link attributes the click. Campaign link is the fallback.
    tracking = clean_text(record.get("TrackingLink")) or clean_text(campaign.get("TrackingLink"))
    coupon: dict[str, Any] = {
        "id": doc_id,
        "title": title,
        "store": store or "Impact",
        "description": description,
        "country": "ES",
        "currency": "EUR",
        "status": "active",
        "source": COUPON_SOURCE,
        "discount_label": impact_discount_label(record),
        "expires_at": expires or None,
        "source_url": tracking or None,
        "updated_at": now,
        "campaignId": clean_text(record.get("CampaignId") or campaign.get("CampaignId")),
    }
    if kind == "ad":
        # Keep the partner's currency. Do not turn a USD amount into EUR.
        ad_currency = resolve_currency(record.get("DiscountCurrency"), record.get("Currency"))
        if ad_currency:
            coupon["currency"] = ad_currency
    code = _redemption_code(record)
    if code:
        coupon["code"] = code
    return doc_id, coupon


def _sample(doc_id: str, product: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": doc_id,
        "name": product.get("name"),
        "fullTitle": product.get("fullTitle"),
        "newPrice": product.get("newPrice"),
        "oldPrice": product.get("oldPrice"),
        "currency": product.get("currency"),
        "store": product.get("store"),
        "countryCode": product.get("countryCode"),
        "shipsTo": product.get("shipsTo"),
    }


class ImpactClient:
    def __init__(
        self,
        settings: ImpactSettings,
        transport: httpx.BaseTransport | None = None,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self._sleep = sleeper
        _REDACTOR.secrets = tuple(secret for secret in settings.secrets() if len(secret) >= 6)
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        self._client = httpx.Client(
            base_url=f"{API_ROOT}/{quote(settings.account_sid, safe='')}",
            auth=httpx.BasicAuth(settings.account_sid, settings.auth_token),
            headers={"Accept": "application/json"},
            timeout=httpx.Timeout(TIMEOUT_SECONDS),
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "ImpactClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        delay = 1.0
        last_status = 0
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                response = self._client.get(path, params=params)
            except httpx.HTTPError:
                if attempt == MAX_ATTEMPTS:
                    raise ImpactApiError(f"Impact request failed for {path}") from None
                logger.warning("Impact API retry transport attempt=%s path=%s", attempt, path)
                self._sleep(delay)
                delay = min(delay * 2, 8)
                continue
            if response.status_code == 429 or response.status_code >= 500:
                last_status = response.status_code
                logger.warning(
                    "Impact API retry status=%s attempt=%s path=%s",
                    response.status_code,
                    attempt,
                    path,
                )
                if attempt == MAX_ATTEMPTS:
                    break
                wait = delay
                retry_after = response.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    wait = min(float(retry_after), 30.0)
                self._sleep(wait)
                delay = min(delay * 2, 8)
                continue
            if response.status_code >= 400:
                raise ImpactApiError(_impact_http_error(path, response))
            try:
                payload = response.json()
            except ValueError:
                raise ImpactApiError(f"Impact API returned non-JSON for {path}") from None
            if not isinstance(payload, dict):
                raise ImpactApiError(f"Impact API returned an unexpected payload for {path}")
            return payload
        raise ImpactApiError(f"Impact API status {last_status} for {path}")

    def iter_pages(
        self,
        path: str,
        list_key: str,
        params: dict[str, Any] | None = None,
        *,
        start_page: int = 1,
    ):
        page = max(1, start_page)
        while True:
            query = dict(params or {})
            query["Page"] = page
            query["PageSize"] = self.settings.page_size
            payload = self.get_json(path, query)
            rows = _entities(_pick(payload, list_key))
            yield page, payload, rows
            total_pages = _page_count(payload)
            if total_pages is not None and page >= total_pages:
                return
            if not rows:
                return
            if total_pages is None and len(rows) < self.settings.page_size:
                return
            page += 1


def _empty_counts() -> dict[str, int]:
    return {
        "campaigns": 0,
        "catalogs": 0,
        "itemsSeen": 0,
        "imported": 0,
        "skipped": 0,
        "expired": 0,
        "coupons": 0,
        "pages": 0,
    }


class _Writer:
    def __init__(self, client: Any, collection: str) -> None:
        self.client = client
        self.collection = collection
        self.batch = client.batch()
        self.pending = 0
        self.commits = 0

    def set(self, doc_id: str, data: dict[str, Any]) -> None:
        ref = self.client.collection(self.collection).document(doc_id)
        self.batch.set(ref, data, merge=True)
        self.pending += 1
        if self.pending >= BATCH_LIMIT:
            self.flush()

    def flush(self) -> None:
        if self.pending:
            self.batch.commit()
            self.batch = self.client.batch()
            self.pending = 0
            self.commits += 1


def _campaign_ships_to_target(market: MarketDecision, target: str) -> bool:
    return market.country_code == target or target in market.ships_to


def _service_areas(catalog: dict[str, Any]) -> _RegionParse | None:
    """None when ServiceAreas is missing, blank, or an empty list."""
    if "ServiceAreas" not in catalog:
        return None
    return _parse_region_value(catalog.get("ServiceAreas"))


def _areas_include_target(parsed: _RegionParse, target: str) -> bool:
    return target in parsed.codes or parsed.eu_wide or parsed.worldwide


def _areas_are_target_only(parsed: _RegionParse, target: str) -> bool:
    return (
        parsed.codes == [target]
        and not parsed.eu_wide
        and not parsed.worldwide
        and not parsed.unknown
    )


def _market_for_catalog(catalog: dict[str, Any], market: MarketDecision) -> MarketDecision | None:
    """A feed can narrow campaign shipping scope, but never expand it."""
    parsed = _service_areas(catalog)
    if parsed is None:
        return market
    campaign_codes = _supported([*market.ships_to, *market.available_countries, market.country_code])
    allowed = set(campaign_codes) if parsed.worldwide else set(parsed.codes)
    if parsed.eu_wide:
        allowed.update(_EU_SHIP)
    destinations = [code for code in campaign_codes if code in allowed]
    if not destinations:
        return None
    single = len(destinations) == 1
    return _decision(
        destinations[0] if single else "global",
        destinations,
        explicitly_global=not single,
        allowlisted=market.allowlisted,
    )


def choose_catalogs(
    catalogs: list[dict[str, Any]],
    market: MarketDecision,
    settings: ImpactSettings,
) -> list[dict[str, Any]]:
    """Only choose feeds whose campaign AND feed allow the target market.

    An empty ServiceAreas list inherits the campaign region. Prefer the
    target-only feed over wider feeds that may share the same catalog IDs.
    Currency is preserved; it never broadens shipping coverage.
    """
    target = settings.target_country
    chosen = [
        catalog for catalog in catalogs
        if (scope := _market_for_catalog(catalog, market)) is not None
        and _campaign_ships_to_target(scope, target)
    ]
    chosen.sort(key=lambda catalog: _catalog_rank(catalog, target))
    return chosen


def _catalog_rank(catalog: dict[str, Any], target: str) -> int:
    """Write the target-country feed before a broader one so the first doc wins."""
    parsed = _service_areas(catalog)
    if parsed is None:
        return 2
    if _areas_are_target_only(parsed, target):
        return 0
    if _areas_include_target(parsed, target):
        return 1
    return 3


def _catalog_item_count(catalog: dict[str, Any]) -> int | None:
    for key in ("NumberOfItems", "ItemCount", "NumberOfProducts", "TotalItems"):
        raw = catalog.get(key)
        if raw is None or str(raw).strip() == "":
            continue
        try:
            count = int(float(str(raw).strip()))
        except (TypeError, ValueError):
            continue
        if count >= 0:
            return count
    return None


def _feed_is_preferred(catalog: dict[str, Any], settings: ImpactSettings) -> bool:
    """EUR, the target country, or an EU-wide area, from IMPACT_CATALOG_PRIORITY."""
    tokens = settings.catalog_priority or ("EUR", "ES", "EU")
    currency = resolve_currency(catalog.get("Currency"))
    parsed = _service_areas(catalog)
    for token in tokens:
        if token == "EU" and parsed is not None and parsed.eu_wide:
            return True
        if len(token) == 3 and token.isalpha() and currency == token:
            return True
        if (
            len(token) == 2
            and token.isalpha()
            and parsed is not None
            and _areas_are_target_only(parsed, token.lower())
        ):
            return True
    return False


def _read_in_full(catalog: dict[str, Any], settings: ImpactSettings) -> bool:
    """Small preferred catalogs are finished even when the run cap is spent.

    The per-catalog cap still applies, so a huge feed cannot use this path.
    """
    count = _catalog_item_count(catalog)
    if count is None or count <= 0 or count > max(1, settings.max_items_per_catalog):
        return False
    return _feed_is_preferred(catalog, settings)


def _defer_small_broader(
    catalog: dict[str, Any],
    siblings: list[dict[str, Any]],
    settings: ImpactSettings,
) -> bool:
    """Keep a Spain feed ahead of a smaller EU feed from the same campaign.

    The first write wins on a shared item id, so the target-country catalog
    has to run first. The small EU feed is still read in full afterwards.
    """
    if not _read_in_full(catalog, settings):
        return False
    target = settings.target_country
    parsed = _service_areas(catalog)
    if parsed is not None and _areas_are_target_only(parsed, target):
        return False
    for other in siblings:
        if other is catalog:
            continue
        other_parsed = _service_areas(other)
        if other_parsed is None or not _areas_are_target_only(other_parsed, target):
            continue
        if not _read_in_full(other, settings):
            return True
    return False


def order_catalog_work(
    entries: list[tuple[dict[str, Any], MarketDecision, dict[str, Any]]],
    settings: ImpactSettings,
) -> list[tuple[dict[str, Any], MarketDecision, dict[str, Any]]]:
    """EUR/ES/EU catalogs before USD/global ones, small preferred catalogs first.

    Order is stable. A price is never converted: USD catalogs are still
    imported as USD, just after the Spain and EUR feeds.
    """
    by_campaign: dict[str, list[dict[str, Any]]] = {}
    for campaign, _market, catalog in entries:
        by_campaign.setdefault(clean_text(campaign.get("CampaignId")), []).append(catalog)

    def key(entry: tuple[dict[str, Any], MarketDecision, dict[str, Any]]) -> tuple:
        campaign, _market, catalog = entry
        siblings = by_campaign.get(clean_text(campaign.get("CampaignId")), [])
        preferred = _feed_is_preferred(catalog, settings)
        small = _read_in_full(catalog, settings) and not _defer_small_broader(catalog, siblings, settings)
        count = _catalog_item_count(catalog)
        size = count if count is not None else 10**15
        return (
            0 if preferred else 1,
            0 if small else 1,
            0 if _prodirect_feed(
                clean_text(campaign.get("CampaignId")), clean_text(catalog.get("Id")), settings.target_country
            ) else 1,
            _catalog_rank(catalog, settings.target_country),
            size,
        )

    return sorted(entries, key=key)


def _campaign_by_advertiser(campaigns: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for campaign in campaigns:
        advertiser_id = clean_text(campaign.get("AdvertiserId"))
        if advertiser_id and advertiser_id not in found:
            found[advertiser_id] = campaign
    return found


def _apply_governance(product: dict[str, Any], session: Any) -> None:
    if session is None:
        return
    preserved = {
        "status": product.get("status"),
        "visibleToUsers": product.get("visibleToUsers"),
        "isExpired": product.get("isExpired"),
        "publicVisible": product.get("publicVisible"),
        "rating": 0,
        "reviewCount": 0,
        "soldCount": 0,
        "currency": product.get("currency"),
        "source": SOURCE,
        "countryCode": product.get("countryCode"),
        "country": product.get("country"),
        "shipsTo": list(product.get("shipsTo") or []),
        "availableCountries": list(product.get("availableCountries") or []),
        "isExplicitlyGlobal": product.get("isExplicitlyGlobal"),
        "images": list(product.get("images") or []),
        "image": product.get("image"),
        "mainImage": product.get("mainImage"),
        "affiliateUrl": product.get("affiliateUrl"),
    }
    try:
        product.update(session.process_product(product))
    except Exception:
        logger.warning("Impact governance skipped one item")
    product.update(preserved)


def _each_product_page(client: Any, page_size: int):
    collection = client.collection(PRODUCTS)
    cursor = None
    while True:
        query = collection.order_by("__name__").limit(page_size)
        if cursor is not None:
            query = query.start_after(cursor)
        docs = list(query.stream())
        if not docs:
            break
        yield docs
        cursor = docs[-1]
        if len(docs) < page_size:
            break


def _index_ref(client: Any, campaign_id: str) -> Any:
    return client.collection(INDEX_COLLECTION).document(f"impact_campaign_{campaign_id}")


def _get_many(client: Any, doc_ids: list[str]) -> list[Any]:
    """Batched get-by-id (no collection scans)."""
    refs = [client.collection(PRODUCTS).document(doc_id) for doc_id in doc_ids]
    snaps: list[Any] = []
    get_all = getattr(client, "get_all", None)
    for start in range(0, len(refs), GET_ALL_CHUNK):
        chunk = refs[start : start + GET_ALL_CHUNK]
        if callable(get_all):
            snaps.extend(get_all(chunk))
        else:
            snaps.extend(ref.get() for ref in chunk)
    return snaps


def expire_missing(
    client: Any,
    *,
    run_id: str,
    now: str,
    page_size: int = DEFAULT_PAGE_SIZE,
    seen_by_campaign: dict[str, set[str]] | None = None,
    complete_campaigns: set[str] | None = None,
) -> int:
    """Mark impact_api rows missed twice as expired. Never delete them.

    Only campaigns whose catalogs were read to the end this run (no cap, no
    error) are checked, so a capped run never hides items it did not reach.
    Missing ids come from a small per-campaign index doc and are read by id.
    """
    seen_by_campaign = seen_by_campaign or {}
    complete = complete_campaigns or set()
    expired = 0
    for campaign_id, seen_ids in seen_by_campaign.items():
        ref = _index_ref(client, campaign_id)
        snap = ref.get()
        previous = set((snap.to_dict() or {}).get("ids") or []) if getattr(snap, "exists", False) else set()
        still_tracked = set(seen_ids)
        if campaign_id in complete:
            missing = sorted(previous - set(seen_ids))
            writer = _Writer(client, PRODUCTS)
            for doc in _get_many(client, missing):
                if not getattr(doc, "exists", True):
                    continue
                data = doc.to_dict() or {}
                if data.get("source") != SOURCE or data.get("impactRunId") == run_id:
                    continue
                if data.get("isExpired") is True:
                    continue
                try:
                    streak = int(data.get("impactMissStreak") or 0) + 1
                except (TypeError, ValueError):
                    streak = 1
                update: dict[str, Any] = {"impactMissStreak": streak, "updatedAt": now}
                if streak >= MISS_LIMIT:
                    update["status"] = "expired"
                    update["visibleToUsers"] = False
                    update["isExpired"] = True
                    update["publicVisible"] = False
                    expired += 1
                else:
                    still_tracked.add(str(doc.id))
                writer.set(str(doc.id), update)
            writer.flush()
        else:
            # Capped or failed: keep tracking everything we knew about.
            still_tracked |= previous
        ref.set({"ids": sorted(still_tracked), "updatedAt": now, "runId": run_id}, merge=False)
    return expired


def _exact_prodirect_program(client: ImpactClient) -> dict[str, Any]:
    campaign = client.get_json(f"/Campaigns/{PRODIRECT_ES_CAMPAIGN}")
    if clean_text(campaign.get("CampaignId")) != PRODIRECT_ES_CAMPAIGN:
        raise ImpactApiError("ProDirect exact program ID not present in the partner API response")
    if clean_text(campaign.get("ContractStatus")).casefold() != "active":
        raise ImpactApiError("The partner API does not report an active ProDirect contract")
    return campaign


def _impact_http_error(path: str, response: httpx.Response) -> str:
    """Status and Impact's short message. Never the raw body or credentials."""
    message = f"Impact API status {response.status_code} for {path}"
    detail = ""
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        parts = []
        for key in ("Message", "message", "Error"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(" ".join(value.split()))
        detail = "; ".join(parts)[:160]
    if detail:
        message = f"{message}: {detail}"
    return message


def _exact_prodirect_catalog(client: ImpactClient) -> dict[str, Any]:
    """Load catalog 39300 from the campaign list.

    GET /Mediapartners/<AccountSID>/Catalogs/39300 returns HTTP 400 for this
    id (Impact ticket 940695) with or without IrVersion=12. Support confirmed
    the id. The list filtered by CampaignId is the request that already loads
    the other partner feeds, and it returns the same catalog object.
    """
    catalog: dict[str, Any] | None = None
    for _page, _payload, rows in client.iter_pages(
        "/Catalogs",
        "Catalogs",
        {"CampaignId": PRODIRECT_ES_CAMPAIGN},
    ):
        for row in rows:
            if clean_text(row.get("Id")) == PRODIRECT_ES_CATALOG:
                catalog = row
                break
        if catalog is not None:
            break
    if catalog is None:
        raise ImpactApiError("ProDirect exact catalog ID was not in the partner catalog list")
    if clean_text(catalog.get("CampaignId")) != PRODIRECT_ES_CAMPAIGN:
        raise ImpactApiError("ProDirect exact catalog ID or program does not match")
    if clean_text(catalog.get("Status")).casefold() not in {"", "active"}:
        raise ImpactApiError("The partner API does not report an active ProDirect catalog")
    currency = resolve_currency(catalog.get("Currency"))
    if currency and currency != "EUR":
        raise ImpactApiError("The partner API does not report an EUR ProDirect catalog")
    return catalog


def run_impact_import(
    *,
    db: Any | None = None,
    settings: ImpactSettings | None = None,
    transport: httpx.BaseTransport | None = None,
    dry_run: bool = False,
    governed: bool = True,
    sleeper: Callable[[float], None] = time.sleep,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    only_prodirect: bool = False,
) -> dict[str, Any]:
    settings = settings or load_settings()
    if not dry_run and db is None:
        raise ImpactNotReady("Firestore is not configured for Impact import.")

    counts = _empty_counts()
    sample: dict[str, Any] | None = None
    capped = False
    catalog_errors = 0
    imported_ids: set[str] = set()
    now = _iso()
    run_id = f"impact_api_{uuid.uuid4().hex}"
    session = None
    if governed:
        from services.catalog_governance_service import GovernedImportSession

        session = GovernedImportSession(
            source=SOURCE,
            store="Impact",
            source_type="impact_catalog_api",
            dry_run=dry_run or db is None,
        )
        session.start()

    def progress() -> None:
        if on_progress is None:
            return
        on_progress({"counts": dict(counts), "capped": capped, "runId": run_id})

    with ImpactClient(settings, transport=transport, sleeper=sleeper) as client:
        kept: list[tuple[dict[str, Any], MarketDecision]] = []
        if only_prodirect:
            if settings.target_country != "es":
                raise ImpactApiError("ProDirect is only enabled for the Spain market")
            campaign = _exact_prodirect_program(client)
            kept.append((campaign, _decision("es", ["es"], explicitly_global=False, allowlisted=True)))
        else:
            for _page, _payload, campaigns in client.iter_pages(
                "/Campaigns",
                "Campaigns",
                {"InsertionOrderStatus": "Active"},
            ):
                for campaign in campaigns:
                    if not contract_is_active(campaign):
                        continue
                    if impact_campaign_price_quarantined(clean_text(campaign.get("CampaignId"))):
                        # A paused feed is not an authoritative absence: skip
                        # before creating any expiry index or review state.
                        continue
                    market = classify_campaign(campaign, settings)
                    if market is not None and clean_text(campaign.get("CampaignId")):
                        kept.append((campaign, market))
        counts["campaigns"] = len(kept)
        progress()

        seen = 0
        seen_by_campaign: dict[str, set[str]] = {}
        complete_campaigns: set[str] = set()
        catalogs_capped = 0
        planned: list[tuple[dict[str, Any], MarketDecision, dict[str, Any]]] = []
        opened: list[str] = []
        for campaign, market in kept:
            campaign_id = clean_text(campaign.get("CampaignId"))
            if only_prodirect:
                catalog = _exact_prodirect_catalog(client)
                if catalog not in choose_catalogs([catalog], market, settings):
                    raise ImpactApiError("ProDirect API catalog does not authorize the Spain service area")
                catalogs = [catalog]
            else:
                try:
                    catalog_pages = client.iter_pages(
                        "/Catalogs",
                        "Catalogs",
                        {"CampaignId": campaign_id},
                    )
                    catalogs = []
                    for _page, _payload, rows in catalog_pages:
                        catalogs.extend(rows)
                except ImpactApiError:
                    catalog_errors += 1
                    logger.warning("Impact catalogs failed for one campaign")
                    continue
            seen_by_campaign[campaign_id] = set()
            opened.append(campaign_id)
            for catalog in choose_catalogs(catalogs, market, settings):
                if campaign_id == PRODIRECT_ES_CAMPAIGN:
                    if not _prodirect_feed(campaign_id, clean_text(catalog.get("Id")), settings.target_country):
                        continue
                    planned.append((campaign, _decision("es", ["es"], explicitly_global=False, allowlisted=True), catalog))
                else:
                    scope = _market_for_catalog(catalog, market)
                    if scope is not None:
                        planned.append((campaign, scope, catalog))

        # A campaign with no eligible feed wasn't scanned. Do not treat it
        # as authoritative absence or advance the missing-offer counter.
        planned_campaigns = {clean_text(campaign.get("CampaignId")) for campaign, _, _ in planned}
        incomplete = (set(opened) - planned_campaigns) | ({PRODIRECT_ES_CAMPAIGN} & set(opened))
        prodirect_seen = 0
        for campaign, market, catalog in order_catalog_work(planned, settings):
            campaign_id = clean_text(campaign.get("CampaignId"))
            campaign_seen = seen_by_campaign[campaign_id]
            pd = _prodirect_feed(campaign_id, clean_text(catalog.get("Id")), market.country_code)
            full = _read_in_full(catalog, settings)
            if capped and not full and not pd:
                incomplete.add(campaign_id)
                continue
            counts["catalogs"] += 1
            catalog_id = clean_text(catalog.get("Id"))
            feed_updated = clean_text(catalog.get("DateLastUpdated")) or now
            catalog_seen = 0
            per_catalog = max(1, settings.max_items_per_catalog)
            cursor = None
            first_page, first_skip = 1, 0
            next_page, next_skip = 1, 0
            if pd:
                # The default cap used to reread the same first 200 variants.
                # A private per-feed cursor advances only after writes succeed.
                per_catalog = min(PRODIRECT_ITEMS_PER_RUN, settings.max_items)
                if not dry_run and db is not None:
                    cursor = db.collection(INDEX_COLLECTION).document(PRODIRECT_CURSOR_DOC)
                    try:
                        saved = cursor.get().to_dict() or {}
                        if saved.get("pageSize") == settings.page_size:
                            first_page = max(1, min(int(saved.get("page") or 1), 2000))
                            first_skip = max(0, min(int(saved.get("skip") or 0), settings.page_size - 1))
                    except Exception:
                        logger.warning("ProDirect cursor unavailable; scanning from first page")
                # A resumed slice must never expire items that were not in it.
                incomplete.add(campaign_id)
            try:
                item_pages = client.iter_pages(
                    f"/Catalogs/{quote(catalog_id, safe='')}/Items",
                    "Items",
                    start_page=first_page,
                )
                for page, page_payload, items in item_pages:
                    raw_count = len(items)
                    skip = min(first_skip, raw_count) if page == first_page else 0
                    items = items[skip:]
                    if not pd and not full and seen >= settings.max_items:
                        capped = True
                        incomplete.add(campaign_id)
                        break
                    if catalog_seen >= per_catalog:
                        catalogs_capped += 1
                        incomplete.add(campaign_id)
                        break
                    if pd or full:
                        room = per_catalog - catalog_seen
                    else:
                        room = min(settings.max_items - seen, per_catalog - catalog_seen)
                    if room <= 0:
                        if not pd and not full:
                            capped = True
                        catalogs_capped += 1
                        incomplete.add(campaign_id)
                        break
                    chunk = items[:room]
                    catalog_seen += len(chunk)
                    if len(chunk) < len(items):
                        catalogs_capped += 1
                        incomplete.add(campaign_id)
                    if pd:
                        prodirect_seen += len(chunk)
                    else:
                        seen += len(chunk)
                    counts["itemsSeen"] = seen + prodirect_seen
                    counts["pages"] += 1
                    writer = _Writer(db, PRODUCTS) if (db is not None and not dry_run) else None
                    for item in chunk:
                        if pd and not clean_text(item.get("CampaignId")):
                            item = {**item, "CampaignId": campaign_id}
                        mapped = map_impact_item(
                            item,
                            market=market,
                            catalog_id=catalog_id,
                            now=now,
                            run_id=run_id,
                            feed_updated_at=feed_updated,
                            catalog_currency=clean_text(catalog.get("Currency")),
                        )
                        if mapped is None:
                            counts["skipped"] += 1
                            if session is not None:
                                session.skipped += 1
                            continue
                        doc_id, product = mapped
                        if doc_id in imported_ids:
                            counts["skipped"] += 1
                            if session is not None:
                                session.skipped += 1
                            continue
                        imported_ids.add(doc_id)
                        campaign_seen.add(doc_id)
                        _apply_governance(product, session)
                        if sample is None:
                            sample = _sample(doc_id, product)
                        if writer is not None:
                            writer.set(doc_id, product)
                        counts["imported"] += 1
                    if writer is not None:
                        writer.flush()
                    if cursor is not None:
                        total_pages = _page_count(page_payload)
                        if skip + len(chunk) < raw_count:
                            next_page, next_skip = page, skip + len(chunk)
                        elif not raw_count or (total_pages is not None and page >= total_pages) or (
                            total_pages is None and raw_count < settings.page_size
                        ):
                            next_page, next_skip = 1, 0
                        else:
                            next_page, next_skip = page + 1, 0
                        cursor.set({
                            "page": next_page, "skip": next_skip,
                            "pageSize": settings.page_size, "updatedAt": now,
                        }, merge=False)
                    progress()
                    if not pd and not full and seen >= settings.max_items:
                        capped = True
                        incomplete.add(campaign_id)
                        break
                    if len(chunk) < len(items):
                        break
            except ImpactApiError:
                catalog_errors += 1
                incomplete.add(campaign_id)
                logger.warning("Impact items failed for one catalog")
            if seen >= settings.max_items:
                capped = True
        for campaign_id in opened:
            if campaign_id not in incomplete:
                complete_campaigns.add(campaign_id)

        if not only_prodirect:
            counts["coupons"] = _import_coupons(
                client,
                campaigns=[campaign for campaign, _market in kept],
                db=db,
                dry_run=dry_run,
                now=now,
            )

    if not only_prodirect and not dry_run and db is not None:
        counts["expired"] = expire_missing(
            db,
            run_id=run_id,
            now=now,
            page_size=settings.page_size,
            seen_by_campaign=seen_by_campaign,
            complete_campaigns=complete_campaigns,
        )
    counts["catalogsCapped"] = catalogs_capped

    governance: dict[str, Any] = {}
    if session is not None:
        try:
            governance = session.finalize()
        except Exception:
            logger.warning("Impact governance finalize failed")

    return {
        "dryRun": dry_run,
        "runId": run_id,
        "capped": capped,
        "catalogErrors": catalog_errors,
        "counts": counts,
        "sample": sample,
        "governance": governance,
    }


def _import_coupons(
    client: ImpactClient,
    *,
    campaigns: list[dict[str, Any]],
    db: Any | None,
    dry_run: bool,
    now: str,
) -> int:
    if not campaigns:
        return 0
    by_advertiser = _campaign_by_advertiser(campaigns)
    by_id = {clean_text(campaign.get("CampaignId")): campaign for campaign in campaigns}
    written = 0
    writer = _Writer(db, COUPONS) if (db is not None and not dry_run) else None
    # One coupon per deal and per code. Ads fill a blank deal code instead of
    # creating a second document.
    deal_index: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
    code_index: dict[tuple[str, str], str] = {}

    def _remember(campaign_id: str, coupon: dict[str, Any], *, deal_id: str = "") -> None:
        code = clean_text(coupon.get("code")).upper()
        if code:
            code_index.setdefault((campaign_id, code), coupon["id"])
        if deal_id:
            deal_index[(campaign_id, deal_id)] = (coupon["id"], coupon)

    try:
        promo_pages = client.iter_pages("/Promotions", "Promotions")
        for _page, _payload, promos in promo_pages:
            for promo in promos:
                campaign = by_advertiser.get(clean_text(promo.get("AdvertiserId")))
                if campaign is None:
                    continue
                mapped = map_coupon(promo, campaign=campaign, kind="promo", now=now)
                if mapped is None:
                    continue
                doc_id, coupon = mapped
                if writer is not None:
                    writer.set(doc_id, coupon)
                written += 1
                _remember(clean_text(coupon.get("campaignId")), coupon)
    except ImpactApiError:
        logger.warning("Impact promotions failed")

    for campaign_id, campaign in by_id.items():
        if not campaign_id:
            continue
        try:
            deal_pages = client.iter_pages(
                f"/Campaigns/{quote(campaign_id, safe='')}/Deals",
                "Deals",
                {"State": "ACTIVE"},
            )
            for _page, _payload, deals in deal_pages:
                for deal in deals:
                    mapped = map_coupon(deal, campaign=campaign, kind="deal", now=now)
                    if mapped is None:
                        continue
                    doc_id, coupon = mapped
                    if writer is not None:
                        writer.set(doc_id, coupon)
                    written += 1
                    _remember(campaign_id, coupon, deal_id=clean_text(deal.get("Id")))
        except ImpactApiError:
            logger.warning("Impact deals failed for one campaign")

    # /Campaigns/{id}/Ads returns 403. The account-level list is paged.
    try:
        ad_pages = client.iter_pages("/Ads", "Ads")
        for _page, _payload, ads in ad_pages:
            for ad in ads:
                campaign_id = clean_text(ad.get("CampaignId"))
                campaign = by_id.get(campaign_id)
                if campaign is None:
                    continue
                mapped = map_coupon(ad, campaign=campaign, kind="ad", now=now)
                if mapped is None:
                    continue
                doc_id, coupon = mapped
                deal_id = clean_text(ad.get("DealId"))
                code = clean_text(coupon.get("code")).upper()
                if deal_id and (campaign_id, deal_id) in deal_index:
                    existing_id, existing = deal_index[(campaign_id, deal_id)]
                    changed = False
                    if code and not clean_text(existing.get("code")):
                        existing["code"] = coupon["code"]
                        changed = True
                        code_index.setdefault((campaign_id, code), existing_id)
                    tracking = clean_text(ad.get("TrackingLink"))
                    if tracking:
                        existing["source_url"] = tracking
                        changed = True
                    label = clean_text(coupon.get("discount_label"))
                    if label and not clean_text(existing.get("discount_label")):
                        existing["discount_label"] = label
                        changed = True
                    if changed and writer is not None:
                        writer.set(existing_id, existing)
                    continue
                if code and (campaign_id, code) in code_index:
                    continue
                if writer is not None:
                    writer.set(doc_id, coupon)
                written += 1
                _remember(campaign_id, coupon, deal_id=deal_id)
    except ImpactApiError:
        logger.warning("Impact ads failed")

    if writer is not None:
        writer.flush()
    return written


def _status_ref(client: Any) -> Any:
    return client.collection(STATUS_COLLECTION).document(STATUS_DOC)


def read_impact_status(client: Any) -> dict[str, Any]:
    snap = _status_ref(client).get()
    if not getattr(snap, "exists", False):
        return {
            "state": "idle",
            "counts": _empty_counts(),
            "heartbeatAt": None,
            "error": None,
        }
    data = dict(snap.to_dict() or {})
    data.setdefault("state", "idle")
    data.setdefault("counts", _empty_counts())
    data.setdefault("heartbeatAt", data.get("updatedAt"))
    data.setdefault("error", None)
    return data


def _write_status(client: Any, payload: dict[str, Any]) -> dict[str, Any]:
    body = dict(payload)
    body["updatedAt"] = _iso()
    _status_ref(client).set(body)
    return body


def _heartbeat_fresh(payload: dict[str, Any]) -> bool:
    seen = _parse_time(payload.get("heartbeatAt") or payload.get("updatedAt"))
    if seen is None:
        return False
    return (datetime.now(timezone.utc) - seen).total_seconds() <= HEARTBEAT_STALE_SECONDS


def claim_import(client: Any) -> dict[str, Any]:
    with _PROCESS_LOCK:
        current = read_impact_status(client)
        if current.get("state") == "running" and _heartbeat_fresh(current):
            raise ImpactImportBusy()
        now = _iso()
        payload = {
            "state": "running",
            "startedAt": now,
            "updatedAt": now,
            "heartbeatAt": now,
            "finishedAt": None,
            "error": None,
            "capped": False,
            "runId": None,
            "counts": _empty_counts(),
        }
        return _write_status(client, payload)


def _touch_status(client: Any, snapshot: dict[str, Any]) -> None:
    current = read_impact_status(client)
    current["state"] = "running"
    current["error"] = None
    current["heartbeatAt"] = _iso()
    current["counts"] = snapshot.get("counts") or current.get("counts") or _empty_counts()
    current["capped"] = bool(snapshot.get("capped"))
    if snapshot.get("runId"):
        current["runId"] = snapshot["runId"]
    _write_status(client, current)


def _public_error(exc: Exception, settings: ImpactSettings | None) -> str:
    text = f"{type(exc).__name__}: {exc}"[:500]
    if settings is not None:
        for secret in settings.secrets():
            if secret:
                text = text.replace(secret, "[redacted]")
    return text


def _mark_finished(client: Any, result: dict[str, Any], error: str | None) -> dict[str, Any]:
    current = read_impact_status(client)
    if result.get("counts"):
        current["counts"] = result["counts"]
    current["capped"] = bool(result.get("capped"))
    if result.get("runId"):
        current["runId"] = result["runId"]
    current["state"] = "error" if error else "done"
    current["error"] = error
    current["finishedAt"] = _iso()
    current["heartbeatAt"] = current["finishedAt"]
    try:  # new products should show up without waiting for the cache TTL
        from services.catalog_snapshot import invalidate
        from services.listing_snapshot import schedule_rebuild
        from services.ttl_cache import public_cache

        invalidate()
        public_cache.invalidate("coupons_active:")
        schedule_rebuild(client)
    except Exception:
        logger.warning("Could not clear the catalog cache after import")
    return _write_status(client, current)


def _background_run(client: Any, settings: ImpactSettings, only_prodirect: bool = False) -> None:
    try:
        result = run_impact_import(
            db=client,
            settings=settings,
            only_prodirect=only_prodirect,
            on_progress=lambda snapshot: _touch_status(client, snapshot),
        )
        _mark_finished(client, result, error=None)
        if only_prodirect:
            logger.info(
                "ProDirect source checks campaigns=%s catalogs=%s items=%s",
                result["counts"].get("campaigns"),
                result["counts"].get("catalogs"),
                result["counts"].get("itemsSeen"),
            )
        logger.info(
            "Impact import finished imported=%s skipped=%s",
            result["counts"].get("imported"),
            result["counts"].get("skipped"),
        )
    except Exception as exc:
        logger.warning("Impact import failed: %s", type(exc).__name__)
        if only_prodirect and isinstance(exc, ImpactApiError):
            logger.warning("ProDirect API prerequisite not met: %s", _public_error(exc, settings))
        try:
            _mark_finished(client, {}, error=_public_error(exc, settings))
        except Exception:
            logger.warning("Impact import could not record its error")


def begin_impact_import(
    client: Any | None = None, *, only_prodirect: bool = False
) -> dict[str, Any]:
    """Claim jobs_status/impact_import and return. The fetch continues in a thread."""
    settings = load_settings()
    if client is None:
        from core.firebase import db as client  # type: ignore[assignment]
    if client is None:
        raise ImpactNotReady("Firestore is not configured for Impact import.")
    status = claim_import(client)
    thread = threading.Thread(
        target=_background_run,
        args=(client, settings, only_prodirect),
        name="impact-import",
        daemon=True,
    )
    thread.start()
    return status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Preview the Impact.com catalog import. Writes nothing."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print counts and one sample. Do not write to Firestore.",
    )
    args = parser.parse_args(argv)
    if not args.dry_run:
        print(
            "Use --dry-run to preview. Catalog writes run from POST /api/jobs/import-impact.",
            file=sys.stderr,
        )
        return 2

    from dotenv import load_dotenv

    load_dotenv()
    try:
        result = run_impact_import(dry_run=True, governed=False)
    except ImpactConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (ImpactApiError, ImpactNotReady) as exc:
        print(type(exc).__name__, file=sys.stderr)
        return 1

    print(json.dumps({"dryRun": True, "counts": result["counts"], "sample": result["sample"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
