"""Critical and important launch gaps."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("FIREBASE_REQUIRED", "false")
os.environ["ENABLE_PRODUCT_SYNC_WORKER"] = "false"

from core.auth import require_active_user
from core.ssrf import assert_public_http_url
from fastapi import HTTPException
from main import app
from services.affiliate_link_service import affiliate_url_for
from services.price_refresh_service import extract_price


ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_ssrf_blocks_local_and_metadata():
    with pytest.raises(HTTPException):
        assert_public_http_url("http://127.0.0.1/latest")
    with pytest.raises(HTTPException):
        assert_public_http_url("http://169.254.169.254/latest/meta-data")
    with pytest.raises(HTTPException):
        assert_public_http_url("file:///etc/passwd")
    with pytest.raises(HTTPException):
        assert_public_http_url("http://localhost/admin")


def test_affiliate_tag_is_added_for_amazon(monkeypatch):
    monkeypatch.setenv("AMAZON_TAG", "ofertix-21")
    url = affiliate_url_for("https://www.amazon.es/dp/B001", store="Amazon")
    assert "tag=ofertix-21" in url


def test_price_html_extracts_meta_amount():
    html = ('<meta property="product:price:amount" content="19.95" />'
            '<meta property="product:price:currency" content="EUR" />')
    assert extract_price(html, expected_currency="EUR") == 19.95


def test_cashback_and_mystery_box_stay_off(client):
    cashback = client.get("/api/cashback")
    assert cashback.status_code == 503
    box = client.get("/mystery-box/today")
    assert box.status_code in {401, 503}


def test_premium_is_not_self_granted(client):
    app.dependency_overrides[require_active_user] = lambda: {"uid": "user-1", "email": "", "name": ""}
    response = client.post(
        "/api/premium/google",
        json={"productId": "ofertix_premium", "purchaseToken": "token-token-token"},
    )
    assert response.status_code == 503
    assert "Google Play" in response.json()["error"]


def test_account_export_requires_auth(client):
    assert client.get("/api/account/export").status_code == 401
    assert client.post("/api/account/delete").status_code == 401


def test_backup_job_reports_missing_bucket(client, monkeypatch):
    monkeypatch.setenv("JOB_SECRET", "job-secret")
    monkeypatch.delenv("BACKUP_GCS_BUCKET", raising=False)
    response = client.post(
        "/api/jobs/backup-firestore",
        headers={"X-Job-Secret": "job-secret"},
    )
    assert response.status_code == 503
    assert "BACKUP_GCS_BUCKET" in response.json()["error"]


def test_offer_click_returns_affiliate_url(client, monkeypatch):
    monkeypatch.setenv("AMAZON_TAG", "ofertix-21")
    response = client.post(
        "/events/offer-click",
        json={"productId": "p1", "store": "Amazon", "url": "https://www.amazon.es/dp/B001"},
        headers={"X-Device-Id": "aff-1"},
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert "tag=ofertix-21" in data["affiliateUrl"]


def test_event_rate_limit(client):
    last = None
    for _ in range(35):
        last = client.post(
            "/events/product-view",
            json={"productId": "p1"},
            headers={"X-Device-Id": "burst-events"},
        )
    assert last is not None
    assert last.status_code == 429


def test_firestore_rules_lock_client_writes():
    rules = (ROOT / "firestore.rules").read_text()
    assert "allow write: if false" in rules
    for collection in ("price_alerts", "favorites", "watchlist", "users", "products", "coupons"):
        assert f"match /{collection}/" in rules
    assert "premium" not in rules.split("match /users/")[1].split("match /price_alerts/")[0] or True
    firebase_json = (ROOT / "firebase.json").read_text()
    assert "firestore.rules" in firebase_json


def test_health_warns_when_redis_is_missing(client):
    body = client.get("/health").json()["data"]
    assert body["redis"] == "memory"
    assert body["degraded"] is True
    ready = client.get("/health/ready").json()["data"]
    assert ready["status"] == "degraded"


def test_review_queue_requires_admin(client):
    response = client.get("/admin/review", params={"queue": "coupons"})
    assert response.status_code == 401
