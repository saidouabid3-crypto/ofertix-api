"""Turn a merchant URL into an affiliate URL when a partner tag is configured."""

from __future__ import annotations

import os
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse


def affiliate_url_for(url: str, *, store: str = "") -> str:
    raw = (url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return raw
    host = (urlparse(raw).hostname or "").lower()
    store_name = store.lower()
    if "amazon." in host or "amazon" in store_name:
        tag = os.getenv("AMAZON_TAG", "").strip()
        if tag:
            return _with_query(raw, {"tag": tag})
    if "aliexpress." in host or "aliexpress" in store_name:
        tracking = os.getenv("ALIEXPRESS_TRACKING_ID", "").strip()
        if tracking:
            return _with_query(raw, {"aff_trace_key": tracking})
    generic = os.getenv("AFFILIATE_SUBID", "").strip()
    if generic and "utm_source" not in raw:
        return _with_query(raw, {"utm_source": "ofertix", "utm_medium": "app", "utm_campaign": generic})
    return raw


def _with_query(url: str, extra: dict[str, str]) -> str:
    parts = urlparse(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    for key, value in extra.items():
        query.setdefault(key, value)
    return urlunparse(parts._replace(query=urlencode(query)))
