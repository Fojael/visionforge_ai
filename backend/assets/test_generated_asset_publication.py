import hashlib
import io
import os
import uuid
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django

django.setup()

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.backends.base.base import BaseDatabaseWrapper

from . import services
from .models import MediaAsset, asset_upload_to


class MemoryStorage:
    def __init__(self, files=None):
        self.files = dict(files or {})
        self.save_calls = 0
        self.delete_calls = []

    def exists(self, name):
        return name in self.files

    def open(self, name, mode="rb"):
        if "r" in mode:
            return io.BytesIO(self.files[name])
        raise AssertionError("Unexpected storage write mode.")

    def save(self, name, content):
        self.save_calls += 1
        if name in self.files:
            name = f"{name}.duplicate"
        self.files[name] = content.read()
        return name

    def delete(self, name):
        self.delete_calls.append(name)
        self.files.pop(name, None)


class StoredFile:
    def __init__(self, storage, name):
        self.storage = storage
        self.name = name

    def __bool__(self):
        return True

    def open(self, mode="rb"):
        return self.storage.open(self.name, mode)


class FakeMediaAsset:
    def __init__(self, storage, source, *, save_error=None):
        self.pk = uuid.uuid4()
        self.project_id = uuid.uuid4()
        self.status = MediaAsset.Status.READY
        self.file = StoredFile(storage, f"{self.project_id}/source.png")
        self.published_file = SimpleNamespace(name="")
        self.sha256 = hashlib.sha256(source).hexdigest()
        self.save_error = save_error
        self.save_calls = 0

    def save(self, *, update_fields):
        self.save_calls += 1
        if self.save_error is not None:
            raise self.save_error


class FakeGeneratedUpload:
    def __init__(self, instance, storage, uploaded_file):
        self.instance = instance
        self.storage = storage
        self.name = uploaded_file.name
        self.field = SimpleNamespace(
            generate_filename=lambda asset, filename: asset_upload_to(
                asset,
                filename,
            )
        )

    def save(self, filename, content, *, save):
        self.name = self.storage.save(
            self.field.generate_filename(self.instance, filename),
            content,
        )


class FakeGeneratedMediaAsset:
    Kind = MediaAsset.Kind
    Origin = MediaAsset.Origin
    Status = MediaAsset.Status
    objects = None
    last_created = None

    def __init__(self, **kwargs):
        FakeGeneratedMediaAsset.last_created = self
        self.pk = uuid.uuid4()
        self.project_id = kwargs["project"].pk
        self.uploaded_by_id = kwargs["uploaded_by"].pk
        self.upload_idempotency_key = kwargs["upload_idempotency_key"]
        self.origin = kwargs["origin"]
        self.kind = kwargs["kind"]
        self.status = kwargs["status"]
        self.size_bytes = kwargs["size_bytes"]
        self.metadata = {}
        self.file = FakeGeneratedUpload(
            self,
            self._storage,
            kwargs["file"],
        )

    def full_clean(self):
        return None

    def save(self, *, using):
        return None


class GeneratedAssetPublicationTests(unittest.TestCase):
    def setUp(self):
        self.database_guard = patch.object(
            BaseDatabaseWrapper,
            "ensure_connection",
            side_effect=AssertionError("Asset publication test attempted a database connection."),
        )
        self.database_guard.start()
        self.addCleanup(self.database_guard.stop)

    def _publish(self, asset):
        query = SimpleNamespace(get=Mock(return_value=asset))
        with patch.object(
            MediaAsset.objects,
            "select_for_update",
            return_value=query,
        ):
            return services.publish_ready_asset.__wrapped__(asset.pk)

    def test_existing_matching_publication_is_reused_without_duplicate_write(self):
        source = b"verified png payload"
        storage = MemoryStorage()
        asset = FakeMediaAsset(storage, source)
        storage.files[asset.file.name] = source
        published_key = (
            f"published/{asset.project_id}/{asset.pk.hex}.png"
        )
        storage.files[published_key] = source

        published = self._publish(asset)

        self.assertIs(published, asset)
        self.assertEqual(published.status, MediaAsset.Status.PUBLISHED)
        self.assertEqual(published.published_file.name, published_key)
        self.assertEqual(storage.save_calls, 0)
        self.assertEqual(storage.delete_calls, [])

    def test_failed_database_update_retains_publication_for_idempotent_recovery(self):
        source = b"verified png payload"
        storage = MemoryStorage()
        asset = FakeMediaAsset(storage, source, save_error=OSError("simulated crash"))
        storage.files[asset.file.name] = source
        published_key = (
            f"published/{asset.project_id}/{asset.pk.hex}.png"
        )

        with self.assertRaisesRegex(OSError, "simulated crash"):
            self._publish(asset)

        self.assertEqual(storage.files[published_key], source)
        self.assertEqual(storage.delete_calls, [])
        self.assertEqual(storage.save_calls, 1)

        asset.save_error = None
        asset.status = MediaAsset.Status.READY
        asset.published_file.name = ""
        published = self._publish(asset)

        self.assertEqual(published.status, MediaAsset.Status.PUBLISHED)
        self.assertEqual(published.published_file.name, published_key)
        self.assertEqual(storage.save_calls, 1)

    def test_conflicting_existing_publication_is_preserved_and_rejected(self):
        source = b"verified png payload"
        storage = MemoryStorage()
        asset = FakeMediaAsset(storage, source)
        storage.files[asset.file.name] = source
        published_key = (
            f"published/{asset.project_id}/{asset.pk.hex}.png"
        )
        storage.files[published_key] = b"different content"

        with self.assertRaisesRegex(ValidationError, "conflicts"):
            self._publish(asset)

        self.assertEqual(storage.files[published_key], b"different content")
        self.assertEqual(storage.delete_calls, [])
        self.assertEqual(asset.save_calls, 0)

    def test_correlated_orphan_blob_is_reused_after_worker_crash(self):
        source = b"staged generated image"
        project = SimpleNamespace(pk=uuid.uuid4(), deleted_at=None)
        actor = SimpleNamespace(pk=uuid.uuid4())
        correlation_key = "gen:7a62f670-6d3c-4c7a-886d-88389f6d2c01"
        upload = SimpleUploadedFile(
            "generated.png",
            source,
            content_type="image/png",
        )
        identity = SimpleNamespace(
            project_id=project.pk,
            uploaded_by_id=actor.pk,
            origin=MediaAsset.Origin.GENERATED,
            upload_idempotency_key=correlation_key,
        )
        storage_key = asset_upload_to(identity, upload.name)
        storage = MemoryStorage({storage_key: source})
        FakeGeneratedMediaAsset._storage = storage
        FakeGeneratedMediaAsset.objects = SimpleNamespace(
            filter=Mock(
                return_value=SimpleNamespace(first=Mock(return_value=None))
            )
        )
        project_query = SimpleNamespace(
            select_for_update=lambda: SimpleNamespace(
                get=Mock(return_value=project)
            )
        )
        with patch.object(services, "MediaAsset", FakeGeneratedMediaAsset), patch.object(
            services.VideoProject.objects,
            "using",
            return_value=project_query,
        ), patch.object(
            services,
            "_assert_upload_transaction_boundary",
        ), patch.object(
            services.transaction,
            "atomic",
            side_effect=lambda *args, **kwargs: nullcontext(),
        ), patch.object(
            services,
            "inspect_quarantined_asset",
            side_effect=lambda asset_id: FakeGeneratedMediaAsset.last_created,
        ), patch.object(
            services,
            "publish_ready_asset",
            side_effect=lambda asset_id: FakeGeneratedMediaAsset.last_created,
        ):
            asset = services.persist_generated_asset(
                project.pk,
                actor,
                upload,
                MediaAsset.Kind.IMAGE,
                correlation_key=correlation_key,
            )

        self.assertEqual(asset.file, storage_key)
        self.assertEqual(storage.files[storage_key], source)
        self.assertEqual(storage.save_calls, 0)
        self.assertEqual(storage.delete_calls, [])


if __name__ == "__main__":
    unittest.main()
