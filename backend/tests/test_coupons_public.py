"""Public coupon list must survive Impact deals that have no redemption code."""

from __future__ import annotations

import os

from fastapi.testclient import TestClient

os.environ.setdefault("FIREBASE_REQUIRED", "false")

from main import app
from services.coupon_service import coupon_service


def test_coupons_without_a_code_are_listed_with_their_tracking_link(monkeypatch):
    deals = [
        {
            "id": "impact_promo_promo-2",
            "title": "Automatic markdown",
            "store": "Nike ES",
            "description": "Automatic markdown",
            "country": "ES",
            "currency": "EUR",
            "status": "active",
            "discount_label": "10",
            "source_url": "https://track.example/es",
            "updated_at": "2026-12-01T00:00:00+00:00",
        },
        {
            "id": "impact_promo_promo-1",
            "title": "Ten off headphones",
            "code": "TENOFF",
            "store": "Nike ES",
            "description": "Ten off headphones",
            "country": "ES",
            "currency": "EUR",
            "status": "active",
            "source_url": "https://track.example/es",
            "updated_at": "2026-12-01T00:00:00+00:00",
        },
    ]

    monkeypatch.setattr(
        coupon_service,
        "list",
        lambda **_kwargs: {"items": deals},
    )

    with TestClient(app) as client:
        response = client.get("/coupons")

    assert response.status_code == 200
    body = response.json()
    items = body["data"]["items"] if "data" in body else body["items"]
    assert len(items) == 2
    uncoded = next(item for item in items if item["id"] == "impact_promo_promo-2")
    assert uncoded["code"] is None
    assert uncoded["source_url"] == "https://track.example/es"
    coded = next(item for item in items if item["id"] == "impact_promo_promo-1")
    assert coded["code"] == "TENOFF"
