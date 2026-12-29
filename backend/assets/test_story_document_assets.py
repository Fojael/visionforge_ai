import hashlib
import io
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django

django.setup()

from django.core.exceptions import ValidationError
from django.db.backends.base.base import BaseDatabaseWrapper
from django.core.files.uploadedfile import SimpleUploadedFile

from assets.services import _inspect_document
from assets.serializers import MediaAssetUploadSerializer


class StoryDocumentAssetTests(unittest.TestCase):
    def setUp(self):
        guard = patch.object(
            BaseDatabaseWrapper,
            "ensure_connection",
            side_effect=AssertionError("Document asset test must not use a database."),
        )
        guard.start()
        self.addCleanup(guard.stop)

    def test_asset_upload_serializer_accepts_story_documents(self):
        serializer = MediaAssetUploadSerializer(
            data={
                "file": SimpleUploadedFile("story.pdf", b"%PDF-1.4"),
                "kind": "document",
            }
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_document_asset_verification_records_format_and_sha256(self):
        payload = b"A persisted story.\n\nA second paragraph."
        asset = SimpleNamespace(
            original_filename="story.txt",
            size_bytes=len(payload),
            file=SimpleNamespace(open=lambda mode: io.BytesIO(payload)),
        )

        mime_type, digest, metadata = _inspect_document(asset)

        self.assertEqual(mime_type, "text/plain")
        self.assertEqual(digest, hashlib.sha256(payload).hexdigest())
        self.assertEqual(metadata["source_format"], "text")
        self.assertEqual(metadata["provenance_entry_count"], 2)

    def test_corrupt_document_asset_fails_verification(self):
        payload = b"not a pdf"
        asset = SimpleNamespace(
            original_filename="story.pdf",
            size_bytes=len(payload),
            file=SimpleNamespace(open=lambda mode: io.BytesIO(payload)),
        )

        with self.assertRaises(ValidationError):
            _inspect_document(asset)


if __name__ == "__main__":
    unittest.main()
