"""Impact rows use the merchant category, not a substring inside the description."""

from __future__ import annotations

from core.elite_categories import (
    CATEGORY_CASA,
    CATEGORY_COCHES,
    CATEGORY_REGALOS,
    classify_elite_category,
)
from services.catalog_recategorize import apply_recategorize, recategorize_fields
from utils.product_standard import normalize_product


def test_bat_houses_gift_cards_and_cars_use_app_categories():
    bat = classify_elite_category(
        {
            "name": "Pollinator Bundle",
            "description": "Hang it close to flowering plants. A single-chamber bat house.",
            "categoryPath": "home & garden > decor > bird & wildlife houses > bat houses",
            "categoryName": "home & garden > decor > bird & wildlife houses > bat houses",
            "store": "Big Bat Box",
        }
    )
    assert bat[0] == CATEGORY_CASA
    assert "ring" not in bat[2]

    gift = classify_elite_category(
        {
            "name": "WildYard Digital Gift Card",
            "description": "A string of offers for the garden.",
            "category": "jewelry",
        }
    )
    assert gift[0] == CATEGORY_REGALOS

    seat = classify_elite_category(
        {
            "name": "SEAT IBIZA",
            "description": "Un compacto de cinco puertas con pantalla y Apple CarPlay.",
            "store": "REVEL",
            "category": "computers",
        }
    )
    assert seat[0] == CATEGORY_COCHES

    mercedes = classify_elite_category(
        {
            "name": "MERCEDES-BENZ",
            "description": "SUV coupé con un interior espacioso y especificaciones de confort.",
            "store": "REVEL",
            "category": "computers",
        }
    )
    assert mercedes[0] == CATEGORY_COCHES

    headphones = classify_elite_category(
        {
            "name": "Sony wireless headphones",
            "category": "Electronics",
            "categoryPath": "Electronics > Headphones",
        }
    )
    assert headphones[0] == "electronics"


def test_public_normalization_keeps_the_garden_label():
    product = normalize_product(
        {
            "name": "Three Chamber Bat House",
            "description": "Cedar bat house for the garden.",
            "categoryPath": "home & garden > bat houses",
            "category": "jewelry",
            "newPrice": 89.95,
            "currency": "USD",
            "image": "https://cdn.example/bat.jpg",
            "images": ["https://cdn.example/bat.jpg"],
            "store": "Big Bat Box",
            "affiliateUrl": "https://example.com/bat",
        }
    )
    assert product["category"] == CATEGORY_CASA
    kept = normalize_product(
        {
            "name": "flowering ring compacto laptop",
            "description": "shoe phone watch " * 40,
            "category": "automotive",
            "categoryGroup": "automotive",
            "categoryConfidence": 0.96,
            "newPrice": 20,
            "currency": "EUR",
            "image": "https://cdn.example/car.jpg",
            "images": ["https://cdn.example/car.jpg"],
            "store": "REVEL",
            "affiliateUrl": "https://example.com/car",
        }
    )
    assert kept["category"] == "automotive"
    assert kept["categoryReason"] == "stored"
    assert product["categoryGroup"] == CATEGORY_CASA
    assert product["currency"] == "USD"
    assert product["verdict"] is None
    assert product["aiVerdict"] is None

    reviewed = normalize_product(
        {
            "name": "Reviewed lamp",
            "newPrice": 20,
            "currency": "EUR",
            "image": "https://cdn.example/lamp.jpg",
            "images": ["https://cdn.example/lamp.jpg"],
            "store": "Shop",
            "affiliateUrl": "https://example.com/lamp",
            "verdict": "buy_now",
            "verdictSource": "merchant",
        }
    )
    assert reviewed["verdict"] == "buy_now"
    assert reviewed["aiVerdict"] == "buy_now"


class _Doc:
    def __init__(self, doc_id: str, data: dict) -> None:
        self.id = doc_id
        self.reference = doc_id
        self._data = data
        self.writes: list[dict] = []

    def to_dict(self) -> dict:
        return dict(self._data)


class _Batch:
    def __init__(self, docs: dict[str, _Doc]) -> None:
        self.docs = docs
        self.pending: list[tuple[str, dict]] = []

    def update(self, ref, data) -> None:
        self.pending.append((ref, data))

    def commit(self) -> None:
        for ref, data in self.pending:
            self.docs[ref]._data.update(data)
        self.pending.clear()


def test_recategorize_updates_fields_and_does_not_delete():
    bat = _Doc(
        "bat",
        {
            "name": "Pollinator Bundle",
            "category": "jewelry",
            "categoryGroup": "jewelry",
            "categoryPath": "home & garden > bat houses",
            "visibleToUsers": True,
        },
    )
    phone = _Doc(
        "phone",
        {
            "name": "Samsung smartphone",
            "category": "phones",
            "categoryGroup": "phones",
        },
    )
    docs = {"bat": bat, "phone": phone}

    dry = apply_recategorize([bat, phone], apply=False)
    assert dry["wouldUpdate"] == 1
    assert bat._data["category"] == "jewelry"
    assert "deleted" not in dry

    def factory():
        return _Batch(docs)

    applied = apply_recategorize([bat, phone], apply=True, batch_factory=factory, now="2026-12-04T00:00:00+00:00")
    assert applied["updated"] == 1
    assert bat._data["category"] == CATEGORY_CASA
    assert bat._data["categoryGroup"] == CATEGORY_CASA
    assert bat._data["visibleToUsers"] is True
    assert phone._data["category"] == "phones"
    assert recategorize_fields(phone._data) is None
