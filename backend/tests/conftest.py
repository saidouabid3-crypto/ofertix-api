"""Add backend root to sys.path so tests can import services, routes, etc."""
import sys
import os

os.environ.setdefault('FIREBASE_REQUIRED', 'false')
os.environ['ENABLE_PRODUCT_SYNC_WORKER'] = 'false'
os.environ['ENABLE_PRICE_ALERT_SCHEDULER'] = 'false'
os.environ['ENABLE_PRICE_REFRESH_SCHEDULER'] = 'false'
os.environ['ENABLE_CATALOG_IMPORT_SCHEDULER'] = 'false'
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest


@pytest.fixture(autouse=True)
def _fresh_public_cache():
    """Each test starts with an empty in-process TTL cache."""
    from services.ttl_cache import public_cache

    public_cache.invalidate("")
    try:
        from services.listing_snapshot import reset_listing_state

        reset_listing_state()
    except Exception:
        pass
    yield
    public_cache.invalidate("")
    try:
        from services.listing_snapshot import reset_listing_state

        reset_listing_state()
    except Exception:
        pass
