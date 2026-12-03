"""Amazon catalog import.

This module does not scrape Amazon and does not attach a fallback affiliate
tag. Product Advertising API import is not implemented. import_amazon writes
nothing.
"""

from __future__ import annotations

import os


def import_amazon(keyword: str = "iphone", country: str = "es", limit: int = 40) -> dict:
    del keyword, country, limit
    tag_configured = bool(os.getenv("AMAZON_TAG", "").strip())
    print("Amazon importer skipped: Product Advertising API is not implemented")
    return {
        "imported": 0,
        "skipped": 0,
        "reason": "paapi_not_implemented",
        "tagConfigured": tag_configured,
    }
