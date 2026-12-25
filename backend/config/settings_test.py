"""
Isolated test settings for VisionForge AI.

Uses dedicated PostgreSQL test credentials and SafeTestRunner so tests never
connect to or authenticate against the primary `visionforge_ai` database.
"""

import os

from django.core.exceptions import ImproperlyConfigured

from config.settings import *  # noqa: F401, F403
from config.settings import DB_HOST, DB_PORT


TEST_DB_NAME = os.getenv("TEST_DB_NAME", "").strip()
TEST_DB_USER = os.getenv("TEST_DB_USER", "").strip()
TEST_DB_PASSWORD = os.getenv("TEST_DB_PASSWORD", "")

if not TEST_DB_NAME or not TEST_DB_USER or not TEST_DB_PASSWORD:
    raise ImproperlyConfigured(
        "TEST_DB_NAME, TEST_DB_USER, and TEST_DB_PASSWORD must all be set "
        "for isolated test execution."
    )

if TEST_DB_NAME != "test_visionforge_ai":
    raise ImproperlyConfigured(
        "TEST_DB_NAME must be exactly 'test_visionforge_ai'."
    )

if TEST_DB_USER != "visionforge_test":
    raise ImproperlyConfigured(
        "TEST_DB_USER must be exactly 'visionforge_test'."
    )

TEST_DB_HOST = os.getenv("TEST_DB_HOST", DB_HOST).strip() or DB_HOST
TEST_DB_PORT = os.getenv("TEST_DB_PORT", DB_PORT).strip() or DB_PORT

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": TEST_DB_NAME,
        "USER": TEST_DB_USER,
        "PASSWORD": TEST_DB_PASSWORD,
        "HOST": TEST_DB_HOST,
        "PORT": TEST_DB_PORT,
        "CONN_MAX_AGE": 0,
        "TEST": {
            "NAME": TEST_DB_NAME,
        },
    }
}

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "visionforge-test-cache",
    }
}

DATABASE_ROUTERS = []
TEST_RUNNER = "common.testing.SafeTestRunner"
