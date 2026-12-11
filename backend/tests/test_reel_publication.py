"""Moderation and feed regressions using in-memory documents only."""
from types import SimpleNamespace
from unittest.mock import Mock


from repositories import admin_repository as admin_module
from repositories.smart_reel_repository import SmartReelRepository
from services.reel_visibility import is_public_feed_reel
from services.ttl_cache import public_cache


class MemoryReels:
    id = "smart_reels"

    def __init__(self):
        self.rows = {}

    def collection(self, name):
        assert name == self.id
        return self

    def document(self, key):
        store = self.rows
        return SimpleNamespace(
            set=lambda value: store.__setitem__(key, dict(value)),
            update=lambda value: store[key].update(value),
            delete=lambda: store.pop(key, None),
            get=lambda: self.snapshot(key)
        )

    def snapshot(self, key):
        value = self.rows.get(key)
        captured = None if value is None else dict(value)
        return SimpleNamespace(id=key, exists=captured is not None, to_dict=lambda: captured)

    def where(self, field, op, expected):
        assert (field, op, expected) == ("status", "==", "approved")
        return self

    def limit(self, _limit):
        return self

    def stream(self):
        return iter([self.snapshot(k) for k, row in self.rows.items() if row.get("status") == "approved"])


def test_moderation_shows_real_reel_immediately_and_hides_it_again(monkeypatch):
    docs = MemoryReels()
    docs.rows["demo-1"] = {
        "id": "demo-1", "title": "Phone offer", "store": "A store", "creator_id": "author",
        "status": "pending", "visibleToUsers": False,
    }
    feed = SmartReelRepository.__new__(SmartReelRepository)
    feed.collection = docs
    admin = admin_module.AdminRepository()
    monkeypatch.setattr(admin_module, "db", docs)
    monkeypatch.setattr(admin, "_write_admin_log", Mock())
    public_cache.invalidate("reels_approved:")
    assert feed.list_feed()[0] == []  # prime the formerly stale empty cache
    admin.approve_reel("demo-1", "owner", "")
    assert docs.rows["demo-1"]["visibleToUsers"] is True
    assert [r["id"] for r in feed.list_feed()[0]] == ["demo-1"]
    admin.hide_reel("demo-1", "owner", "")
    assert docs.rows["demo-1"]["visibleToUsers"] is False
    assert feed.list_feed()[0] == []
    admin.restore_reel("demo-1", "owner", "")
    assert [r["id"] for r in feed.list_feed()[0]] == ["demo-1"]


def test_legacy_recovery_is_only_for_a_previous_explicit_approval():
    r = dict(title="Phone offer", status="approved", visibleToUsers=False)
    assert not is_public_feed_reel(r)
    r["adminModeratedAt"] = "2026-12-10T10:00:00+00:00"
    assert is_public_feed_reel(r)
    for override in [
        {"status": "pending"}, {"status": "rejected"}, {"status": "hidden"},
        {"status": "deleted"}, {"hiddenReason": "moderated"},
        {"deleted_at": "2026-12-11T00:00:00+00:00"}, {"publicationPolicy": "manual_moderation"},
        {"title": "demo"},
    ]:
        assert not is_public_feed_reel({**r, **override})


def test_approval_does_not_make_test_uploads_public(monkeypatch):
    docs = MemoryReels()
    docs.rows['clip'] = {'title': 'xvddsj', 'store': 'Alvenook', 'status': 'pending',
                         'visibleToUsers': False}
    admin = admin_module.AdminRepository()
    monkeypatch.setattr(admin_module, 'db', docs)
    monkeypatch.setattr(admin, '_write_admin_log', Mock())
    receipt = admin.approve_reel('clip', 'owner', '')
    assert receipt['status'] == 'approved' and receipt['visibleToUsers'] is False
    assert not is_public_feed_reel(docs.rows['clip'])


def test_persisted_engagement_invalidates_an_already_warmed_feed():
    docs = MemoryReels()
    docs.rows['clip'] = {'title': 'Oferta de cocina', 'store': 'A store', 'status': 'approved',
                         'visibleToUsers': True, 'creator_id': 'creator',
                         'comments': 0, 'likes': 0, 'saves': 0}
    repo = SmartReelRepository.__new__(SmartReelRepository)
    repo.collection = docs
    repo.comments_collection = MemoryReels()
    repo.likes_collection = MemoryReels()
    repo.saves_collection = MemoryReels()
    repo.follows_collection = MemoryReels()
    repo.reports_collection = MemoryReels()
    public_cache.invalidate('reels_approved:')

    def row():
        return repo.list_feed(viewer_id='alice')[0][0]

    assert row()['comments'] == 0
    for count in (1, 2):
        receipt = repo.add_comment('clip', 'Useful', user_id='alice')
        assert receipt['text'] == 'Useful' and receipt['comments_count'] == count
        assert row()['comments'] == count
    for field in ('likes', 'saves'):
        toggle = repo.toggle_like if field == 'likes' else repo.toggle_save
        for actor, count in [('alice', 1), ('bob', 2), ('alice', 1), ('bob', 0)]:
            assert toggle('clip', actor)[field] == count
            assert row()[field] == count
