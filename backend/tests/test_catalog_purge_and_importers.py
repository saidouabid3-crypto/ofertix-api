"""Catalog purge safety and the importers that must not refill Spain with guesses."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from importers.amazon import import_amazon
from importers.impact import build_impact_product, configured_feed_path, import_impact
from scripts.purge_catalog import EXPECTED_PROJECT_ID, PurgeError, run_catalog_purge


class _Store:
    def __init__(self, project: str = EXPECTED_PROJECT_ID) -> None:
        self.docs: dict[tuple[str, ...], dict] = {}
        self.project = project

    def collection(self, name: str) -> "_Col":
        return _Col(self, (name,))

    def batch(self) -> "_Batch":
        return _Batch(self)


class _Col:
    def __init__(self, store: _Store, path: tuple[str, ...]) -> None:
        self.store = store
        self.path = path
        self.id = path[-1]

    def stream(self) -> list["_Snap"]:
        snaps = []
        for path, data in list(self.store.docs.items()):
            if len(path) == len(self.path) + 1 and path[: len(self.path)] == self.path:
                snaps.append(_Snap(self.store, path, data))
        return snaps

    def document(self, doc_id: str) -> "_Ref":
        return _Ref(self.store, self.path + (doc_id,))


class _Ref:
    def __init__(self, store: _Store, path: tuple[str, ...]) -> None:
        self.store = store
        self.path = path

    def collections(self) -> list[_Col]:
        names = set()
        for path in self.store.docs:
            if len(path) >= len(self.path) + 2 and path[: len(self.path)] == self.path:
                names.add(path[len(self.path)])
        return [_Col(self.store, self.path + (name,)) for name in sorted(names)]


class _Snap:
    def __init__(self, store: _Store, path: tuple[str, ...], data: dict) -> None:
        self.store = store
        self.path = path
        self.id = path[-1]
        self.reference = _Ref(store, path)
        self._data = data

    def to_dict(self) -> dict:
        return dict(self._data)


class _Batch:
    def __init__(self, store: _Store) -> None:
        self.store = store
        self.ops: list[tuple] = []

    def delete(self, ref: _Ref) -> None:
        self.ops.append(("del", ref.path))

    def set(self, ref: _Ref, data: dict, merge: bool = False) -> None:
        self.ops.append(("set", ref.path, data))

    def commit(self) -> None:
        for op in self.ops:
            if op[0] == "del":
                self.store.docs.pop(op[1], None)
            else:
                self.store.docs[op[1]] = op[2]
        self.ops.clear()


def _seed() -> _Store:
    store = _Store()
    store.docs[("products", "p1")] = {"fullTitle": "Chair", "store": "Best Choice Products"}
    store.docs[("products", "p1", "price_history", "old")] = {"price": 10}
    store.docs[("products", "p2")] = {"fullTitle": "Hidden", "status": "hidden"}
    store.docs[("marketplace_items", "m1")] = {"title": "Polo", "status": "approved"}
    store.docs[("marketplace_items", "m1", "notes", "n1")] = {"text": "only for this listing"}
    store.docs[("price_history", "ph_p1")] = {"productId": "p1", "price": 12}
    store.docs[("price_history", "ph_other")] = {"productId": "someone-else", "price": 4}
    store.docs[("ads", "banner")] = {"title": "Keep me"}
    store.docs[("users", "u1")] = {"email": "owner@example.com"}
    return store


def test_dry_run_counts_and_writes_nothing(tmp_path: Path):
    store = _seed()
    before = set(store.docs)
    result = run_catalog_purge(store, apply=False, backup_path=tmp_path / "backup.json")

    assert result["dryRun"] is True
    assert result["products"] == 2
    assert result["productSubcollectionDocs"] == 1
    assert result["marketplaceItems"] == 1
    assert result["marketplaceSubcollectionDocs"] == 1
    assert result["priceHistory"] == 1
    assert result["deleted"]["products"] == 0
    assert result["backupFile"] is None
    assert set(store.docs) == before
    assert not (tmp_path / "backup.json").exists()


def test_apply_backs_up_then_deletes_only_catalog_docs(tmp_path: Path):
    store = _seed()
    backup = tmp_path / "catalog.json"
    result = run_catalog_purge(
        store,
        apply=True,
        backup_path=backup,
        store_firestore_backup=True,
    )

    saved = json.loads(backup.read_text(encoding="utf-8"))
    assert {row["id"] for row in saved["products"]} == {"p1", "p2"}
    assert saved["products"][0]["subcollections"] or saved["products"][1]["subcollections"]
    assert saved["marketplace_items"][0]["id"] == "m1"
    assert saved["price_history"][0]["id"] == "ph_p1"
    assert result["chunks"] >= 1
    assert result["backupId"]
    assert ("products", "p1") not in store.docs
    assert ("products", "p1", "price_history", "old") not in store.docs
    assert ("products", "p2") not in store.docs
    assert ("marketplace_items", "m1") not in store.docs
    assert ("marketplace_items", "m1", "notes", "n1") not in store.docs
    assert ("price_history", "ph_p1") not in store.docs
    assert store.docs[("price_history", "ph_other")]["productId"] == "someone-else"
    assert store.docs[("ads", "banner")]["title"] == "Keep me"
    assert store.docs[("users", "u1")]["email"] == "owner@example.com"
    assert any(path[0] == "catalog_backups" for path in store.docs)

    again = run_catalog_purge(
        store,
        apply=True,
        backup_path=tmp_path / "second.json",
        store_firestore_backup=True,
    )
    assert again["products"] == 0
    assert again["marketplaceItems"] == 0
    assert again["priceHistory"] == 0
    assert store.docs[("ads", "banner")]["title"] == "Keep me"
    assert store.docs[("users", "u1")]["email"] == "owner@example.com"


def test_purge_refuses_a_different_project(tmp_path: Path):
    store = _seed()
    store.project = "other-project"
    with pytest.raises(PurgeError):
        run_catalog_purge(store, apply=True, backup_path=tmp_path / "no.json", store_firestore_backup=True)
    assert ("products", "p1") in store.docs


def test_impact_importer_does_not_guess_dhgate_or_spain(monkeypatch):
    monkeypatch.delenv("IMPACT_FEED_PATH", raising=False)
    monkeypatch.setattr(
        "core.image_validator.filter_valid_images_sync",
        lambda urls, max_images=3: [url for url in urls if str(url).startswith("http")][:max_images],
    )
    assert configured_feed_path() is None
    skipped = import_impact()
    assert skipped["imported"] == 0
    assert skipped["reason"] == "feed_not_configured"

    product = build_impact_product(
        {
            "Sku": "SKU-1",
            "Program Id": "33479",
            "Program Names": "Best Choice Products",
            "Name": "Wicker rocking chair",
            "Image Url": "https://cdn.example/chair.jpg",
            "Url": "https://merchant.example/chair",
            "Current Price": "19.99",
        }
    )
    assert product is not None
    assert product["shipsTo"] == []
    assert "es" not in product["availableCountries"]

    named = build_impact_product(
        {
            "Sku": "SKU-2",
            "Program Id": "33479",
            "Program Names": "Best Choice Products",
            "Name": "Wicker rocking chair",
            "Image Url": "https://cdn.example/chair.jpg",
            "Url": "https://merchant.example/chair",
            "Current Price": "19.99",
            "Ships To": "fr,de",
        }
    )
    assert named is not None
    assert named["shipsTo"] == ["fr", "de"]
    assert "es" not in named["shipsTo"]


def test_amazon_importer_does_not_scrape_or_use_a_fallback_tag():
    source = (Path(__file__).resolve().parents[1] / "importers" / "amazon.py").read_text(encoding="utf-8")
    assert "zenrows" not in source.lower()
    assert "hydesnav-21" not in source
    result = import_amazon()
    assert result["imported"] == 0
    assert result["reason"] == "paapi_not_implemented"


def test_purge_job_requires_secret_and_exact_phrase(monkeypatch):
    from main import app

    with TestClient(app) as client:
        monkeypatch.delenv("JOB_SECRET", raising=False)
        missing = client.post(
            "/api/jobs/purge-catalog",
            json={"confirm": "DELETE-ALL-PRODUCTS"},
        )
        assert missing.status_code == 503
        assert "JOB_SECRET" not in missing.text

        monkeypatch.setenv("JOB_SECRET", "job-secret")
        rejected = client.post(
            "/api/jobs/purge-catalog",
            json={"confirm": "delete"},
            headers={"X-Job-Secret": "job-secret"},
        )
        assert rejected.status_code == 400

        calls: dict = {}

        def fake_run(*args, **kwargs):
            calls["kwargs"] = kwargs
            return {"ok": True, "products": 2, "marketplaceItems": 1}

        monkeypatch.setattr("scripts.purge_catalog.run_catalog_purge", fake_run)
        monkeypatch.setattr("core.firebase.db", object())
        accepted = client.post(
            "/api/jobs/purge-catalog",
            json={"confirm": "DELETE-ALL-PRODUCTS"},
            headers={"X-Job-Secret": "job-secret"},
        )
        assert accepted.status_code == 200
        body = accepted.json()
        payload = body.get("data", body)
        assert payload["products"] == 2
        assert calls["kwargs"]["apply"] is True
        assert calls["kwargs"]["store_firestore_backup"] is True
