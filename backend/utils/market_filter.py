from core.market_config import known_market


def _normalize_country_code(value: str | None) -> str | None:
    raw = str(value or "").strip().lower().replace("_", "-")
    if raw == "global":
        return "global"
    return known_market(raw)


def _list(value):
    if value is None:
        return []

    if isinstance(value, list):
        raw_values = value
    elif isinstance(value, str):
        raw_values = value.split(",")
    else:
        return []

    result = []
    for item in raw_values:
        raw = str(item).strip().lower()
        if not raw:
            continue
        code = _normalize_country_code(raw)
        if code and code not in result:
            result.append(code)
    return result


def _country(item: dict, fields: tuple[str, ...], default: str) -> str:
    supplied = [item[key] for key in fields if str(item.get(key) or "").strip()]
    if not supplied:
        return default
    resolved = {_normalize_country_code(value) for value in supplied}
    return next(iter(resolved)) if len(resolved) == 1 and None not in resolved else "unknown"


def item_available_for_country(item: dict, country: str, *, strict: bool = True) -> bool:
    """Strict storefront availability requires declared, consistent geography."""
    code = known_market(country)
    if code is None or item.get("isExpired") is True:
        return False

    item_country = _country(item, ("countryCode", "country_code", "country"), "global")
    if item_country == "unknown":
        return False
    seller_country = _country(item, ("sellerCountryCode", "seller_country_code"), item_country)
    pickup_raw = item.get("pickupOnly", item.get("pickup_only"))
    pickup_only = pickup_raw is True or str(pickup_raw).strip().lower() in {"true", "1", "yes"}
    available = _list(item.get("availableCountries") or item.get("available_countries"))
    ships_to = _list(item.get("shipsTo") or item.get("ships_to"))

    if pickup_only:
        return seller_country == code

    authorized = code in available or code in ships_to
    if strict:
        if item_country == "global" or item.get("isExplicitlyGlobal") is True:
            # Even a worldwide flag needs destinations. "global" in an
            # availability list is not proof of delivery to any one country.
            return authorized
        return item_country == code
    return item_country == code or seller_country == code or authorized


def normalize_item_market_fields(item: dict, fallback_country: str = "es") -> dict:
    # Kept for older callers, but request preferences are not product evidence.
    country = _country(item, ("countryCode", "country_code", "country"), "global")
    item["countryCode"] = country
    item["country"] = country

    available = _list(item.get("availableCountries") or item.get("available_countries"))
    ships_to = _list(item.get("shipsTo") or item.get("ships_to"))
    if country == "global":
        item["isExplicitlyGlobal"] = item.get("isExplicitlyGlobal") is True or bool(available or ships_to)

    item["availableCountries"] = [c for c in available if c != "global"]
    item["shipsTo"] = [c for c in ships_to if c != "global"]
    return item
