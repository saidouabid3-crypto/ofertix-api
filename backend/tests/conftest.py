"""Add backend root to sys.path so tests can import services, routes, etc."""
import sys
import os

os.environ.setdefault('FIREBASE_REQUIRED', 'false')
os.environ['ENABLE_PRODUCT_SYNC_WORKER'] = 'false'
os.environ['ENABLE_PRICE_ALERT_SCHEDULER'] = 'false'
os.environ['ENABLE_PRICE_REFRESH_SCHEDULER'] = 'false'
os.environ['ENABLE_CATALOG_IMPORT_SCHEDULER'] = 'false'
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
