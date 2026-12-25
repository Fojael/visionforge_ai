import os
from pathlib import Path
import tempfile
import unittest

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connections
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.test.runner import DiscoverRunner
from django.test.utils import iter_test_cases


class SafeTestRunner(DiscoverRunner):
    """Fail-closed test runner enforcing isolated PostgreSQL and media storage."""

    EXPECTED_SETTINGS_MODULE = "config.settings_test"
    EXPECTED_TEST_DB_NAME = "test_visionforge_ai"
    EXPECTED_TEST_DB_USER = "visionforge_test"
    FORBIDDEN_DB_NAMES = frozenset({"visionforge_ai", "postgres", "template0", "template1"})
    FORBIDDEN_DB_USERS = frozenset({"visionforge_app", "postgres"})

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._test_media_dir = None
        self._storage_override = None

    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        temp_dir = tempfile.TemporaryDirectory(prefix="visionforge-test-media-")
        try:
            temp_path = Path(temp_dir.name)
            storage_override = override_settings(
                MEDIA_ROOT=temp_path,
                STORAGES={
                    "default": {
                        "BACKEND": "django.core.files.storage.FileSystemStorage",
                        "OPTIONS": {"location": str(temp_path)},
                    },
                    "staticfiles": settings.STORAGES["staticfiles"],
                },
            )
            storage_override.enable()
        except Exception:
            temp_dir.cleanup()
            raise
        self._test_media_dir = temp_dir
        self._storage_override = storage_override

    def teardown_test_environment(self, **kwargs):
        try:
            if self._storage_override is not None:
                self._storage_override.disable()
                self._storage_override = None
            if self._test_media_dir is not None:
                self._test_media_dir.cleanup()
                self._test_media_dir = None
        finally:
            super().teardown_test_environment(**kwargs)

    def build_suite(self, test_labels=None, **kwargs):
        suite = super().build_suite(test_labels, **kwargs)
        self._validate_suite_test_classes(suite)
        return suite

    def _validate_suite_test_classes(self, suite):
        for test in iter_test_cases(suite):
            if not isinstance(test, (SimpleTestCase, TransactionTestCase)):
                raise ImproperlyConfigured(
                    f"Unmanaged test class {type(test).__module__}.{type(test).__name__} "
                    "must inherit SimpleTestCase, TestCase, or TransactionTestCase."
                )

    def _preflight_before_db_setup(self):
        if (
            os.environ.get("DJANGO_SETTINGS_MODULE") != self.EXPECTED_SETTINGS_MODULE
            or getattr(settings, "SETTINGS_MODULE", None) != self.EXPECTED_SETTINGS_MODULE
        ):
            raise ImproperlyConfigured(
                f"Tests must run with DJANGO_SETTINGS_MODULE={self.EXPECTED_SETTINGS_MODULE}."
            )
        if not self.keepdb:
            raise ImproperlyConfigured(
                "SafeTestRunner requires --keepdb for the pre-created "
                f"'{self.EXPECTED_TEST_DB_NAME}' database."
            )
        if set(settings.DATABASES) != {"default"}:
            raise ImproperlyConfigured(
                "Unexpected database aliases configured; only 'default' is permitted."
            )
        if getattr(settings, "DATABASE_ROUTERS", []):
            raise ImproperlyConfigured(
                "DATABASE_ROUTERS must be empty during isolated test execution."
            )

        db_cfg = settings.DATABASES["default"]
        if db_cfg.get("ENGINE") != "django.db.backends.postgresql":
            raise ImproperlyConfigured("Isolated tests require the PostgreSQL backend.")

        db_name = db_cfg.get("NAME")
        db_user = db_cfg.get("USER")
        db_password = db_cfg.get("PASSWORD")
        test_cfg = db_cfg.get("TEST") or {}
        test_name = test_cfg.get("NAME")

        if (
            not db_name
            or db_name in self.FORBIDDEN_DB_NAMES
            or db_name != self.EXPECTED_TEST_DB_NAME
        ):
            raise ImproperlyConfigured(
                f"Unsafe database NAME={db_name!r}; expected {self.EXPECTED_TEST_DB_NAME!r}."
            )
        if (
            not test_name
            or test_name in self.FORBIDDEN_DB_NAMES
            or test_name != self.EXPECTED_TEST_DB_NAME
        ):
            raise ImproperlyConfigured(
                f"Unsafe TEST.NAME={test_name!r}; expected {self.EXPECTED_TEST_DB_NAME!r}."
            )
        if test_cfg.get("MIRROR") is not None:
            raise ImproperlyConfigured("TEST.MIRROR is not permitted.")
        if (
            not db_user
            or db_user in self.FORBIDDEN_DB_USERS
            or db_user != self.EXPECTED_TEST_DB_USER
        ):
            raise ImproperlyConfigured(
                f"Unsafe database USER={db_user!r}; expected {self.EXPECTED_TEST_DB_USER!r}."
            )
        if not db_password:
            raise ImproperlyConfigured("TEST_DB_PASSWORD must be non-empty.")

    def _verify_pre_migration_db_identity(self):
        if set(connections) != {"default"}:
            raise ImproperlyConfigured("Unexpected runtime database connections.")
        conn = connections["default"]
        if conn.settings_dict.get("NAME") != self.EXPECTED_TEST_DB_NAME:
            raise ImproperlyConfigured(
                f"Pre-migration connection NAME={conn.settings_dict.get('NAME')!r} "
                f"does not match {self.EXPECTED_TEST_DB_NAME!r}."
            )
        try:
            with conn.cursor() as cursor:
                cursor.execute("BEGIN READ ONLY")
                try:
                    cursor.execute("SELECT current_database(), current_user")
                    actual_db, actual_user = cursor.fetchone()
                finally:
                    cursor.execute("ROLLBACK")
        except ImproperlyConfigured:
            raise
        except Exception as exc:
            raise ImproperlyConfigured(
                "Pre-migration test database identity verification failed; "
                f"aborting before setup_databases() ({type(exc).__name__})."
            ) from exc
        finally:
            conn.close()

        if (actual_db, actual_user) != (
            self.EXPECTED_TEST_DB_NAME,
            self.EXPECTED_TEST_DB_USER,
        ):
            raise ImproperlyConfigured(
                f"Pre-migration connected to ({actual_db!r}, {actual_user!r}); "
                f"expected ({self.EXPECTED_TEST_DB_NAME!r}, {self.EXPECTED_TEST_DB_USER!r})."
            )

    def _verify_connected_db_identity(self):
        if set(connections) != {"default"}:
            raise ImproperlyConfigured("Unexpected runtime database connections.")
        conn = connections["default"]
        if conn.settings_dict.get("NAME") != self.EXPECTED_TEST_DB_NAME:
            raise ImproperlyConfigured(
                f"Active connection NAME={conn.settings_dict.get('NAME')!r} "
                f"does not match {self.EXPECTED_TEST_DB_NAME!r}."
            )
        if conn.settings_dict.get("TEST", {}).get("MIRROR") is not None:
            raise ImproperlyConfigured("Runtime TEST.MIRROR is not permitted.")
        with conn.cursor() as cursor:
            cursor.execute("BEGIN READ ONLY")
            try:
                cursor.execute("SELECT current_database(), current_user")
                actual_db, actual_user = cursor.fetchone()
            finally:
                cursor.execute("ROLLBACK")
        if (actual_db, actual_user) != (
            self.EXPECTED_TEST_DB_NAME,
            self.EXPECTED_TEST_DB_USER,
        ):
            raise ImproperlyConfigured(
                f"Connected to ({actual_db!r}, {actual_user!r}); expected "
                f"({self.EXPECTED_TEST_DB_NAME!r}, {self.EXPECTED_TEST_DB_USER!r})."
            )

    def setup_databases(self, **kwargs):
        self._preflight_before_db_setup()
        self._verify_pre_migration_db_identity()
        old_config = super().setup_databases(**kwargs)
        try:
            self._verify_connected_db_identity()
        except Exception:
            self.teardown_databases(old_config)
            raise
        return old_config
