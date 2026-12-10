"""Look up an exact barcode across the four open Product Opener catalogs.

External names stay separate from the merchant catalog and are never offers.
"""

from __future__ import annotations

import logging
from time import monotonic
from urllib.parse import urljoin

import httpx

logger = logging.getLogger("ofertix.off")

_FOOD_HOST = "world.openfoodfacts.org"
_SOURCES = {
    _FOOD_HOST: "Open Food Facts",
    "world.openbeautyfacts.org": "Open Beauty Facts",
    "world.openpetfoodfacts.org": "Open Pet Food Facts",
    "world.openproductsfacts.org": "Open Products Facts",
}
_TYPES = {
    "food": _FOOD_HOST,
    "beauty": "world.openbeautyfacts.org",
    "petfood": "world.openpetfoodfacts.org",
    "product": "world.openproductsfacts.org",
}
_HOST_TYPES = {host: category for category, host in _TYPES.items()}
_FIELDS = "code,product_name_es,product_name,product_name_en,brands,product_type"
_HEADERS = {"User-Agent": "ALVENOOK/1.0 (https://alvenook.com)"}
_BUDGET = 8.0
_REQUEST_TIMEOUT = 4.0


def _valid_code(code: str) -> bool:
    return code.isascii() and code.isdigit() and len(code) in {8, 12, 13, 14}


def _get(host: str, code: str, product_type: str, timeout: float) -> httpx.Response:
    return httpx.get(
        f"https://{host}/api/v3/product/{code}",
        params={"product_type": product_type, "fields": _FIELDS},
        headers=_HEADERS,
        timeout=timeout,
        follow_redirects=False,
    )


def _string(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def lookup_barcode(code: str) -> dict | None:
    if not _valid_code(code):
        return None

    deadline = monotonic() + _BUDGET
    host = _FOOD_HOST
    try:
        response = _get(host, code, "all", _REQUEST_TIMEOUT)
        if response.status_code in {301, 302, 303, 307, 308}:
            location = _string(response.headers.get("location"))
            if not location:
                return None
            target = httpx.URL(urljoin(str(response.request.url), location))
            if target.scheme != "https" or target.host not in _SOURCES or target.host == host:
                return None
            # Reconstruct the request to the known host. Never forward the
            # upstream path, query, port, userinfo, or another redirect.
            host = target.host
            remaining = deadline - monotonic()
            if remaining <= 0:
                return None
            response = _get(host, code, _HOST_TYPES[host], min(remaining, _REQUEST_TIMEOUT))

        if response.status_code != 200:
            return None
        payload = response.json()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        logger.warning("Open barcode directory lookup unavailable")
        return None

    if not isinstance(payload, dict) or not isinstance(payload.get("product"), dict):
        return None
    product = payload["product"]
    returned_code = _string(product.get("code")) or _string(payload.get("code"))
    if not _valid_code(returned_code) or returned_code.zfill(14) != code.zfill(14):
        return None
    name = next(
        (value for key in ("product_name_es", "product_name", "product_name_en")
         if (value := _string(product.get(key)))),
        "",
    )
    if not name:
        return None
    source_host = _TYPES.get(_string(product.get("product_type")), host) if host == _FOOD_HOST else host
    return {
        "name": name,
        "brand": _string(product.get("brands")).split(",")[0].strip(),
        "source": _SOURCES[source_host],
        "sourceUrl": f"https://{source_host}/product/{returned_code}",
    }
