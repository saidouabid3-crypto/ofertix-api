import csv
import os
import re
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from dotenv import load_dotenv

from core.firebase import db
from importers.impact_prices import (
    PRICE_SCALE_MAJOR,
    decode_catalog_text,
    impact_amount,
    impact_campaign_price_quarantined,
    unavailable_stock,
    price_discount,
)
from utils.product_normalizer import (
    clean_price,
    clean_text,
    normalize_product,
    stable_product_id,
)

load_dotenv()

# No default file. An empty IMPACT_FEED_PATH must not import the DHgate catalog.
IMPACT_IMPORT_LIMIT = int(os.getenv("IMPACT_IMPORT_LIMIT", "200"))


def configured_feed_path(feed_path: str | None = None) -> Path | None:
    if feed_path:
        return Path(feed_path)
    raw = os.getenv("IMPACT_FEED_PATH", "").strip()
    if not raw:
        return None
    return Path(raw)


def feed_ship_countries(row: dict) -> list[str]:
    """Two-letter countries the feed itself names. Never invent a market."""
    raw = ""
    for key in ("Ships To", "Shipping Countries", "Available Countries", "Country"):
        raw = clean_text(row.get(key))
        if raw:
            break
    codes: list[str] = []
    for part in re.split(r"[,|;/]", raw):
        code = clean_text(part).lower()
        if len(code) == 2 and code.isalpha() and code not in codes:
            codes.append(code)
    return codes


def extract_original_url(affiliate_url: str) -> str:
    affiliate_url = clean_text(affiliate_url)
    if not affiliate_url:
        return ""
    try:
        parsed = urlparse(affiliate_url)
        query = parse_qs(parsed.query)
        if query.get("u"):
            return unquote(query["u"][0])
    except Exception:
        pass
    return ""


def build_impact_product(row: dict) -> dict | None:
    sku = clean_text(row.get("Sku"))
    program_id = clean_text(row.get("Program Id"))
    catalog_id = clean_text(row.get("Catalog Id"))
    store = clean_text(row.get("Program Names")) or "Impact"

    full_title = decode_catalog_text(row.get("Name"))
    feed_description = decode_catalog_text(row.get("Description"))
    image = clean_text(row.get("Image Url"))
    affiliate_url = clean_text(row.get("Url"))
    product_url = clean_text(row.get("Original Url")) or extract_original_url(affiliate_url)

    new_price = impact_amount(row.get("Current Price"), program_id, catalog_id)
    old_price = impact_amount(row.get("Original Price"), program_id, catalog_id)
    if old_price <= new_price:
        old_price = 0.0
    discount = price_discount(new_price, old_price)

    category_name = clean_text(row.get("Category Name"))
    category_path = clean_text(row.get("Category Path"))
    currency = clean_text(row.get("Currency")).upper()
    stock = clean_text(row.get("Stock Availability"))

    if (
        impact_campaign_price_quarantined(program_id, f"impact_{program_id}_{sku}")
        or not re.fullmatch(r"[A-Z]{3}", currency)
        or unavailable_stock(row.get("Stock Availability"))
    ):
        return None

    if not full_title or not image.startswith("http") or not affiliate_url.startswith("http") or new_price <= 0:
        return None

    ship_countries = feed_ship_countries(row)

    raw_product = {
        "sku": sku,
        "programId": program_id,
        "catalogId": catalog_id,
        "fullTitle": full_title,
        "description": feed_description or full_title,
        "image": image,
        "additionalImages": clean_text(row.get("Additional ImageUrls")),
        "newPrice": new_price,
        "oldPrice": old_price,
        "discount": discount,
        "priceScale": PRICE_SCALE_MAJOR,
        "currency": currency,
        "store": store,
        "source": "impact",
        "affiliateNetwork": "impact",
        "affiliateUrl": affiliate_url,
        "productUrl": product_url,
        "categoryName": category_name,
        "categoryPath": category_path,

        "countryCode": "global",
        "country": "global",
        "isExplicitlyGlobal": bool(ship_countries),
        "availableCountries": ship_countries,
        "shipsTo": ship_countries,
        "marketType": "international",
        "shippingConfidence": "medium" if ship_countries else "low",
        "deliveryCheckStatus": "feed_countries" if ship_countries else "ship_to_unknown",
        "pickupOnly": False,

        "language": clean_text(row.get("Language Locale")) or "en",
        "stockAvailability": stock or "Unknown",
        "minimumDiscount": 5,
        "priceAccuracy": "estimated",
        "priceSource": "impact_feed",
        "finalPriceInStore": True,
        "priceNote": (
            "Precio aproximado desde el feed de afiliación. "
            "El precio final se confirma en la tienda."
        ),
        "commissionMin": clean_price(row.get("Min Commission Percentage")),
        "commissionMax": clean_price(row.get("Max Commission Percentage")),
        "commissionCurrency": clean_text(row.get("Commission Currency")),
        "lastUpdatedFromFeed": clean_text(row.get("Last Updated")),
    }

    product = normalize_product(raw_product)
    # The normalizer fills every supported market when both lists are empty.
    # Restore the feed list so Spain is not assumed.
    product["shipsTo"] = list(ship_countries)
    product["availableCountries"] = list(ship_countries)
    product["isExplicitlyGlobal"] = bool(ship_countries)
    product["countryCode"] = "global"
    product["country"] = "global"
    return product


def impact_doc_id(product: dict) -> str:
    program_id = clean_text(product.get("programId"))
    sku = clean_text(product.get("sku"))

    if program_id and sku:
        return f"impact_{program_id}_{sku}"

    return stable_product_id(
        "impact",
        program_id,
        sku,
        product.get("fullTitle"),
        product.get("affiliateUrl"),
    )


def import_impact(
    feed_path: str | None = None,
    limit: int | None = None,
    dry_run: bool = False,
    governed: bool = True,
):
    from services.catalog_governance_service import GovernedImportSession

    path = configured_feed_path(feed_path)
    max_items = limit or IMPACT_IMPORT_LIMIT

    print("Impact importer started")
    print("Feed:", path or "(not set)")
    print("Limit:", max_items)
    print("Dry run:", dry_run)
    print("Governed:", governed)

    if path is None:
        print("Impact importer skipped: IMPACT_FEED_PATH is not set")
        return {
            "imported": 0,
            "active": 0,
            "needs_review": 0,
            "skipped": 0,
            "reason": "feed_not_configured",
        }

    if not path.exists():
        print(f"Impact importer skipped: feed file not found: {path}")
        return {
            "imported": 0,
            "active": 0,
            "needs_review": 0,
            "skipped": 0,
            "reason": "feed_not_found",
        }

    session: GovernedImportSession | None = None
    if governed:
        store_name = "Impact"
        session = GovernedImportSession(
            source="impact",
            store=store_name,
            source_type="impact_feed",
            dry_run=dry_run,
        )
        session.start()

    imported = 0
    active = 0
    review = 0
    skipped = 0
    batch_count = 0
    fb_batch = db.batch()

    with path.open("r", encoding="utf-8", errors="replace", newline="") as file:
        reader = csv.DictReader(file, delimiter="\t")

        for row in reader:
            if imported >= max_items:
                break

            product = build_impact_product(row)
            if not product:
                skipped += 1
                if session:
                    session.skipped += 1
                continue

            # Governance enrichment
            if session:
                try:
                    gov_fields = session.process_product(product)
                    product.update(gov_fields)
                except Exception:
                    pass

            if not dry_run:
                doc_ref = db.collection("products").document(impact_doc_id(product))
                fb_batch.set(doc_ref, product, merge=True)
                batch_count += 1

                if batch_count >= 400:
                    fb_batch.commit()
                    fb_batch = db.batch()
                    batch_count = 0

            imported += 1

            if product.get("status") == "active":
                active += 1
            else:
                review += 1

    if not dry_run and batch_count:
        fb_batch.commit()

    # Finalize governance session
    gov_result = {}
    if session:
        gov_result = session.finalize()

    print("Impact importer finished")
    print("Imported:", imported)
    print("Active:", active)
    print("Needs review:", review)
    print("Skipped:", skipped)
    if gov_result:
        print("Batch ID:", gov_result.get("batchId"))
        print("Batch status:", gov_result.get("status"))
        print("Source trust before:", gov_result.get("sourceTrustScoreBefore"))
        print("Source trust after:", gov_result.get("sourceTrustScoreAfter"))

    return {
        "imported": imported,
        "active": active,
        "needs_review": review,
        "skipped": skipped,
        "governance": gov_result,
    }


if __name__ == "__main__":
    import_impact()
