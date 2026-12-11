"""Catalog purge safety and the importers that must not refill Spain with guesses."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from google.cloud.firestore_v1.base_query import FieldFilter

from importers.amazon import import_amazon
from importers.impact import build_impact_product, configured_feed_path, import_impact
from scripts.purge_catalog import (
    EXPECTED_PROJECT_ID,
    PAGE_SIZE,
    PurgeError,
    begin_catalog_purge,
    claim_purge,
    read_purge_status,
    run_catalog_purge,
)


class _Store:
    def __init__(self, project: str = EXPECTED_PROJECT_ID) -> None:
        self.docs: dict[tuple[str, ...], dict] = {}
        self.project = project
        self.unbounded_reads = 0

    def collection(self, name: str) -> "_Col":
        return _Col(self, (name,))

    def batch(self) -> "_Batch":
        return _Batch(self)


class _Count:
    def __init__(self, value: int) -> None:
        self.value = value


class _CountQuery:
    def __init__(self, value: int) -> None:
        self.value = value

    def get(self) -> list[list[_Count]]:
        return [[_Count(self.value)]]


class _Query:
    def __init__(
        self,
        store: _Store,
        path: tuple[str, ...],
        *,
        limit: int | None = None,
        after_id: str | None = None,
        field: str | None = None,
        op: str | None = None,
        value=None,
    ) -> None:
        self.store = store
        self.path = path
        self.row_limit = limit
        self.after_id = after_id
        self.field = field
        self.op = op
        self.value = value

    def order_by(self, _field: str) -> "_Query":
        return _Query(
            self.store,
            self.path,
            limit=self.row_limit,
            after_id=self.after_id,
            field=self.field,
            op=self.op,
            value=self.value,
        )

    def limit(self, size: int) -> "_Query":
        return _Query(
            self.store,
            self.path,
            limit=size,
            after_id=self.after_id,
            field=self.field,
            op=self.op,
            value=self.value,
        )

    def start_after(self, cursor) -> "_Query":
        if isinstance(cursor, (list, tuple)):
            cursor = cursor[0]
        after_id = getattr(cursor, "id", cursor)
        return _Query(
            self.store,
            self.path,
            limit=self.row_limit,
            after_id=str(after_id),
            field=self.field,
            op=self.op,
            value=self.value,
        )

    def where(self, filter=None, **kwargs) -> "_Query":
        if filter is not None:
            field, op, value = filter.field_path, filter.op_string, filter.value
        else:
            field = kwargs.get("field_path")
            op = kwargs.get("op_string")
            value = kwargs.get("value")
        return _Query(
            self.store,
            self.path,
            limit=self.row_limit,
            after_id=self.after_id,
            field=field,
            op=op,
            value=value,
        )

    def _matches(self) -> list["_Snap"]:
        snaps = []
        for path, data in self.store.docs.items():
            if len(path) != len(self.path) + 1 or path[: len(self.path)] != self.path:
                continue
            snap = _Snap(self.store, path, data)
            if self.op == "in" and str(snap.to_dict().get(self.field) or "") not in set(self.value or []):
                continue
            snaps.append(snap)
        snaps.sort(key=lambda item: item.id)
        if self.after_id is not None:
            snaps = [item for item in snaps if item.id > self.after_id]
        return snaps

    def count(self, alias: str | None = None) -> _CountQuery:
        del alias
        if self.field is None:
            self.store.unbounded_reads += 1
            raise RuntimeError("unbounded count")
        return _CountQuery(len(self._matches()))

    def stream(self) -> list["_Snap"]:
        if self.row_limit is None:
            self.store.unbounded_reads += 1
            raise RuntimeError(f"unbounded read of {'/'.join(self.path)}")
        return self._matches()[: self.row_limit]


class _Col:
    def __init__(self, store: _Store, path: tuple[str, ...]) -> None:
        self.store = store
        self.path = path
        self.id = path[-1]

    def order_by(self, field: str) -> _Query:
        return _Query(self.store, self.path).order_by(field)

    def where(self, filter=None, **kwargs) -> _Query:
        return _Query(self.store, self.path).where(filter=filter, **kwargs)

    def limit(self, size: int) -> _Query:
        return _Query(self.store, self.path, limit=size)

    def stream(self) -> list["_Snap"]:
        self.store.unbounded_reads += 1
        raise RuntimeError(f"unbounded collection stream {'/'.join(self.path)}")

    def document(self, doc_id: str) -> "_Ref":
        return _Ref(self.store, self.path + (doc_id,))


class _Ref:
    def __init__(self, store: _Store, path: tuple[str, ...]) -> None:
        self.store = store
        self.path = path
        self.id = path[-1]

    def get(self) -> "_Snap":
        data = self.store.docs.get(self.path)
        snap = _Snap(self.store, self.path, data or {})
        snap.exists = data is not None
        return snap

    def set(self, data: dict, merge: bool = False) -> None:
        if merge and self.path in self.store.docs:
            merged = dict(self.store.docs[self.path])
            merged.update(data)
            self.store.docs[self.path] = merged
        else:
            self.store.docs[self.path] = dict(data)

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
        self.exists = True

    def to_dict(self) -> dict:
        return dict(self._data)


class _Batch:
    def __init__(self, store: _Store) -> None:
        self.store = store
        self.ops: list[tuple] = []

    def delete(self, ref: _Ref) -> None:
        self.ops.append(ref.path)

    def commit(self) -> None:
        for path in self.ops:
            self.store.docs.pop(path, None)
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


def test_dry_run_counts_and_writes_nothing():
    store = _seed()
    before = set(store.docs)
    result = run_catalog_purge(store, apply=False)

    assert result["dryRun"] is True
    assert result["products"] == 2
    assert result["productSubcollectionDocs"] == 1
    assert result["marketplaceItems"] == 1
    assert result["marketplaceSubcollectionDocs"] == 1
    assert result["priceHistory"] == 1
    assert result["deleted"]["products"] == 0
    assert set(store.docs) == before
    assert store.unbounded_reads == 0
    assert not any(path[0] == "catalog_backups" for path in store.docs)
    assert not any(path[0] == "jobs_status" for path in store.docs)


def test_apply_deletes_catalog_without_a_backup():
    store = _seed()
    result = run_catalog_purge(store, apply=True)

    assert result["dryRun"] is False
    assert result["state"] == "done"
    assert result["deleted"]["products"] == 2
    assert result["deleted"]["marketplaceItems"] == 1
    assert result["deleted"]["priceHistory"] == 1
    assert ("products", "p1") not in store.docs
    assert ("products", "p1", "price_history", "old") not in store.docs
    assert ("products", "p2") not in store.docs
    assert ("marketplace_items", "m1") not in store.docs
    assert ("marketplace_items", "m1", "notes", "n1") not in store.docs
    assert ("price_history", "ph_p1") not in store.docs
    assert store.docs[("price_history", "ph_other")]["productId"] == "someone-else"
    assert store.docs[("ads", "banner")]["title"] == "Keep me"
    assert store.docs[("users", "u1")]["email"] == "owner@example.com"
    assert not any(path[0] == "catalog_backups" for path in store.docs)
    status = read_purge_status(store)
    assert status["state"] == "done"
    assert store.unbounded_reads == 0

    again = run_catalog_purge(store, apply=True)
    assert again["products"] == 0
    assert again["marketplaceItems"] == 0
    assert again["priceHistory"] == 0
    assert store.docs[("ads", "banner")]["title"] == "Keep me"


def test_apply_pages_and_can_resume(caplog):
    store = _Store()
    for index in range(PAGE_SIZE + 5):
        store.docs[("products", f"p{index:04d}")] = {"fullTitle": f"Item {index}"}
    store.docs[("price_history", "ph_first")] = {"productId": "p0000", "price": 1}
    store.docs[("ads", "banner")] = {"title": "Keep me"}

    def crash(page: int, phase: str) -> None:
        if phase == "products" and page == 1:
            raise RuntimeError("oom")

    with caplog.at_level("INFO", logger="ofertix.purge"):
        with pytest.raises(RuntimeError, match="oom"):
            run_catalog_purge(store, apply=True, after_page=crash)

    assert read_purge_status(store)["state"] == "error"
    assert ("products", "p0000") not in store.docs
    assert ("price_history", "ph_first") not in store.docs
    assert any(path[0] == "products" for path in store.docs)
    assert "catalog purge page 1 phase=products" in caplog.text

    finished = run_catalog_purge(store, apply=True)
    assert finished["state"] == "done"
    assert not any(path[0] == "products" for path in store.docs)
    assert store.docs[("ads", "banner")]["title"] == "Keep me"
    assert store.unbounded_reads == 0


def test_fresh_run_blocks_a_second_one_and_a_stale_run_can_resume():
    store = _seed()
    claim_purge(store)
    with pytest.raises(PurgeError) as busy:
        claim_purge(store)
    assert busy.value.status_code == 409
    assert ("products", "p1") in store.docs

    stale = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    store.docs[("jobs_status", "catalog_purge")]["state"] = "running"
    store.docs[("jobs_status", "catalog_purge")]["heartbeatAt"] = stale
    result = run_catalog_purge(store, apply=True)
    assert result["state"] == "done"
    assert ("products", "p1") not in store.docs


def test_purge_refuses_a_different_project():
    store = _seed()
    store.project = "other-project"
    with pytest.raises(PurgeError):
        run_catalog_purge(store, apply=True)
    assert ("products", "p1") in store.docs


def test_begin_returns_running_and_rejects_overlap(monkeypatch):
    store = _seed()

    def hold(*_args, **_kwargs):
        time.sleep(0.3)

    monkeypatch.setattr("scripts.purge_catalog.run_catalog_purge", hold)
    status = begin_catalog_purge(store)
    assert status["state"] == "running"
    with pytest.raises(PurgeError) as busy:
        begin_catalog_purge(store)
    assert busy.value.status_code == 409
    assert FieldFilter("productId", "in", ["p1"]).op_string == "in"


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
            "Currency": "USD",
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
            "Currency": "USD",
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

        def fake_begin(client):
            calls["client"] = client
            return {"state": "running", "page": 0, "products": 0}

        monkeypatch.setattr("scripts.purge_catalog.begin_catalog_purge", fake_begin)
        monkeypatch.setattr("core.firebase.db", object())
        accepted = client.post(
            "/api/jobs/purge-catalog",
            json={"confirm": "DELETE-ALL-PRODUCTS"},
            headers={"X-Job-Secret": "job-secret"},
        )
        assert accepted.status_code == 200
        payload = accepted.json().get("data", accepted.json())
        assert payload["state"] == "running"
        assert calls["client"] is not None

        def fake_status(_client):
            return {"state": "done", "products": 2, "marketplaceItems": 3}

        monkeypatch.setattr("scripts.purge_catalog.read_purge_status", fake_status)
        status = client.get(
            "/api/jobs/purge-catalog/status",
            headers={"X-Job-Secret": "job-secret"},
        )
        assert status.status_code == 200
        body = status.json().get("data", status.json())
        assert body["state"] == "done"
        assert body["products"] == 2

        hidden = client.get("/api/jobs/purge-catalog/status")
        assert hidden.status_code == 401


def test_local_impact_csv_does_not_invent_currency_or_availability(monkeypatch):
    monkeypatch.setattr("core.image_validator.filter_valid_images_sync", lambda urls, max_images=3: urls)
    row = {
        "Sku": "sku-2", "Program Id": "33479", "Name": "Rocking chair",
        "Image Url": "https://cdn.example/chair.jpg",
        "Url": "https://merchant.example/chair", "Current Price": "19.99",
        "Ships To": "US",
    }
    assert build_impact_product(row) is None
    row["Currency"] = "usd"
    assert build_impact_product(row)["stockAvailability"] == "Unknown"
    assert build_impact_product({**row, "Stock Availability": "Sold out"}) is None
    assert build_impact_product({**row, "Program Id": "18359"}) is None
