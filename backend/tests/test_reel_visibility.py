"""Public reels are approved offers, not keyboard-mash test uploads."""

from __future__ import annotations

from repositories.smart_reel_repository import SmartReelRepository
from services.reel_visibility import is_obvious_test_reel, is_public_feed_reel


def test_obvious_test_reel_is_detected_and_a_real_title_is_not():
    assert is_obvious_test_reel(
        {"title": "vhjj", "description": "chj", "store": "mediam", "creator_name": "Creator"}
    )
    assert not is_obvious_test_reel(
        {"title": "Auriculares con descuento", "description": "Oferta de la semana", "store": "MediaMarkt"}
    )


def test_public_feed_keeps_approved_reels_only():
    assert is_public_feed_reel({"title": "Oferta real", "status": "approved", "store": "Amazon"})
    assert not is_public_feed_reel({"title": "Oferta real", "status": "pending", "store": "Amazon"})
    assert not is_public_feed_reel(
        {"title": "Oferta real", "status": "approved", "visibleToUsers": False, "store": "Amazon"}
    )
    assert not is_public_feed_reel(
        {"title": "vhjj", "description": "chj", "status": "approved", "store": "mediam"}
    )


class _Doc:
    def __init__(self, data: dict) -> None:
        self.id = data["id"]
        self._data = data

    def to_dict(self) -> dict:
        return dict(self._data)


class _Coll:
    def __init__(self, docs: list[_Doc]) -> None:
        self._docs = docs

    def where(self, *args, **kwargs):
        return self

    def limit(self, n):
        return self

    def stream(self):
        return iter(self._docs)

    def document(self, *args):
        return self

    def get(self):
        class D:
            exists = False

        return D()


def test_feed_drops_the_test_reel_and_keeps_an_approved_offer():
    docs = [
        _Doc(
            {
                "id": "reel_test",
                "title": "vhjj",
                "description": "chj",
                "store": "mediam",
                "status": "approved",
                "current_price": 10,
                "old_price": 20,
                "creator_id": "mobile_user",
                "created_at": "2026-12-01T00:00:00",
            }
        ),
        _Doc(
            {
                "id": "reel_real",
                "title": "Auriculares bluetooth",
                "description": "Bajada de precio en la tienda",
                "store": "Amazon",
                "status": "approved",
                "current_price": 29,
                "creator_id": "user-1",
                "created_at": "2026-12-02T00:00:00",
            }
        ),
    ]
    repo = SmartReelRepository.__new__(SmartReelRepository)
    coll = _Coll(docs)
    repo.collection = coll
    repo.likes_collection = coll
    repo.saves_collection = coll
    repo.follows_collection = coll

    items, _cursor, _more = repo.list_feed(limit=10)
    assert [item["id"] for item in items] == ["reel_real"]
