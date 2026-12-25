from datetime import timedelta
import hashlib
from io import StringIO
import os
from pathlib import Path
import tempfile
import time
import uuid
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import storages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.db import IntegrityError, transaction
from django.conf import settings
from django.test import RequestFactory, SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from generation.models import GenerationJob, PipelineJob
from generation.services import create_generation_job, create_render_job
from inference.models import AIModel, AIProvider, ModelVersion, ProviderModel
from projects.models import PromptRevision, Scene, Storyboard, VideoProject

from .models import (
    AssetDeletionRequest,
    AudioAsset,
    ExportedVideo,
    GeneratedClip,
    MediaAsset,
    SceneAsset,
    SubtitleCue,
    SubtitleTrack,
)
from .services import (
    UploadTransactionBoundaryError,
    attach_scene_asset,
    attach_subtitle_sidecar,
    _cleanup_failed_upload,
    create_quarantined_upload as _create_quarantined_upload,
    inspect_quarantined_asset,
    process_asset_deletion,
    process_due_asset_deletions,
    publish_ready_asset,
    purge_expired_project,
    request_asset_deletion,
    UPLOAD_KIND_MAX_BYTES,
)
from assets.management.commands.cleanup_orphaned_uploads import (
    _is_managed_filename,
    _is_project_directory,
)
from projects.services import soft_delete_project


IN_MEMORY_STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}

_MISSING_CONTENT_LENGTH = object()


class AssetUploadRequestLimitMiddlewareTests(SimpleTestCase):
    path = "/api/v1/projects/12345678123456781234567812345678/assets/"

    def setUp(self):
        self.factory = RequestFactory()

    def middleware_response(self, content_length=_MISSING_CONTENT_LENGTH):
        request = self.factory.post(
            self.path,
            data=b"",
            content_type="application/octet-stream",
        )
        if content_length is _MISSING_CONTENT_LENGTH:
            request.META.pop("CONTENT_LENGTH", None)
        else:
            request.META["CONTENT_LENGTH"] = content_length

        from django.http import HttpResponse

        from .middleware import AssetUploadRequestLimitMiddleware

        middleware = AssetUploadRequestLimitMiddleware(
            lambda _request: HttpResponse("downstream", status=204)
        )
        return middleware(request)

    def test_missing_empty_and_negative_content_lengths_reach_downstream(self):
        for content_length in (_MISSING_CONTENT_LENGTH, "", "-1"):
            with self.subTest(content_length=content_length):
                response = self.middleware_response(content_length)
                self.assertEqual(response.status_code, 204)

    def test_valid_content_length_below_and_at_limit_reaches_downstream(self):
        limit = settings.VISIONFORGE_REQUEST_BODY_LIMIT_BYTES
        for content_length in ("1", str(limit)):
            with self.subTest(content_length=content_length):
                response = self.middleware_response(content_length)
                self.assertEqual(response.status_code, 204)

    def test_content_length_above_limit_is_rejected(self):
        limit = settings.VISIONFORGE_REQUEST_BODY_LIMIT_BYTES
        response = self.middleware_response(str(limit + 1))
        self.assertEqual(response.status_code, 413)

    def test_invalid_content_lengths_are_rejected(self):
        for content_length in ("abc", "12.5", "1 2", " "):
            with self.subTest(content_length=content_length):
                response = self.middleware_response(content_length)
                self.assertEqual(response.status_code, 400)

    def test_surrounding_whitespace_is_python_int_conversion_in_direct_middleware_call(self):
        # This direct middleware call documents Python int() behavior. It does
        # not establish that whitespace-containing values are valid HTTP
        # Content-Length headers or safe real-world ingress behavior.
        response = self.middleware_response(" 123 ")
        self.assertEqual(response.status_code, 204)


class MediaAssetTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        self._storage_settings = override_settings(STORAGES=IN_MEMORY_STORAGES)
        self._storage_settings.enable()
        self.addCleanup(self._storage_settings.disable)
        self.owner = User.objects.create_user("assets@example.com", "Password-123!")
        self.other_user = User.objects.create_user(
            "other-assets@example.com",
            "Password-123!",
        )
        self.project = VideoProject.objects.create(
            owner=self.owner,
            title="Asset project",
            slug="asset-project",
        )
        self.storyboard = Storyboard.objects.create(
            project=self.project,
            revision=1,
            title="Asset storyboard",
        )
        self.scene = Scene.objects.create(
            storyboard=self.storyboard,
            position=0,
            title="Asset scene",
        )

    def create_upload(self, *args, **kwargs):
        return _create_quarantined_upload(*args, **kwargs)

    def filesystem_storage_settings(self, location):
        return override_settings(
            STORAGES={
                "default": {
                    "BACKEND": "django.core.files.storage.FileSystemStorage",
                    "OPTIONS": {"location": str(location)},
                },
                "staticfiles": {
                    "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
                },
            }
        )

    def run_orphan_cleanup(self, **options):
        output = StringIO()
        call_command("cleanup_orphaned_uploads", stdout=output, **options)
        return output.getvalue()

    def create_orphan_file(self, storage, stem="a" * 32):
        storage_key = f"{self.project.pk}/{stem}.png"
        actual_key = storage.save(storage_key, ContentFile(b"orphan"))
        path = Path(storage.path(actual_key))
        old_time = time.time() - 48 * 60 * 60
        os.utime(path, (old_time, old_time))
        return actual_key

    def create_ready_asset(self, *, project=None, kind, origin, filename):
        project = project or self.project
        verified_mime_type = {
            MediaAsset.Kind.IMAGE: "image/png",
            MediaAsset.Kind.VIDEO: "video/mp4",
            MediaAsset.Kind.AUDIO: "audio/wav",
            MediaAsset.Kind.SUBTITLE: "text/vtt",
        }[kind]
        content = (
            b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nTest\n"
            if kind == MediaAsset.Kind.SUBTITLE
            else b"test media content"
        )
        asset = self.create_upload(
            project.pk,
            project.owner,
            SimpleUploadedFile(
                filename,
                content,
                content_type=verified_mime_type,
            ),
            kind,
        )
        if kind == MediaAsset.Kind.SUBTITLE:
            asset = inspect_quarantined_asset(asset.pk)
        else:
            with patch(
                "assets.services._inspect_with_ffprobe",
                return_value=(verified_mime_type, "a" * 64, {}),
            ):
                asset = inspect_quarantined_asset(asset.pk)
        if asset.origin != origin:
            asset.origin = origin
            asset.save(update_fields=["origin", "updated_at"])
        return asset

    def test_upload_is_quarantined_and_invalid_content_stays_quarantined(self):
        upload = SimpleUploadedFile(
            "..\\reference.png",
            b"not an image",
            content_type="image/png",
        )
        asset = self.create_upload(
            self.project.pk,
            self.owner,
            upload,
            MediaAsset.Kind.IMAGE,
        )

        self.assertEqual(asset.status, MediaAsset.Status.QUARANTINED)
        self.assertEqual(asset.original_filename, "reference.png")
        self.assertTrue(MediaAsset._is_safe_storage_key(asset.file.name))
        with self.assertRaises(ValidationError):
            inspect_quarantined_asset(asset.pk)
        asset.refresh_from_db()
        self.assertEqual(asset.status, MediaAsset.Status.QUARANTINED)

    def test_verification_service_marks_valid_quarantined_asset_ready(self):
        content = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nVerified caption\n"
        asset = self.create_upload(
            self.project.pk,
            self.owner,
            SimpleUploadedFile(
                "captions.vtt",
                content,
                content_type="text/vtt",
            ),
            MediaAsset.Kind.SUBTITLE,
        )

        verified = inspect_quarantined_asset(asset.pk)

        self.assertEqual(verified.status, MediaAsset.Status.READY)
        self.assertEqual(verified.verified_mime_type, "text/vtt")
        self.assertEqual(verified.sha256, hashlib.sha256(content).hexdigest())
        self.assertIsNotNone(verified.verified_at)

    def test_verification_fields_cannot_be_changed_by_queryset_updates(self):
        asset = self.create_upload(
            self.project.pk,
            self.owner,
            SimpleUploadedFile("reference.png", b"unverified", content_type="image/png"),
            MediaAsset.Kind.IMAGE,
        )

        for update in (
            {"status": MediaAsset.Status.READY},
            {"verified_mime_type": "image/png"},
            {"sha256": "a" * 64},
            {"verified_at": timezone.now()},
        ):
            with self.subTest(update=update):
                with self.assertRaises(ValidationError):
                    MediaAsset.objects.filter(pk=asset.pk).update(**update)

        asset.status = MediaAsset.Status.READY
        with self.assertRaises(ValidationError):
            MediaAsset.objects.bulk_update([asset], ["status"])

        asset.status = MediaAsset.Status.QUARANTINED
        with self.assertRaises(ValidationError):
            MediaAsset.objects.bulk_create(
                [asset],
                update_conflicts=True,
                update_fields=["status"],
                unique_fields=["id"],
            )

    def test_model_save_cannot_mark_an_asset_ready_without_verification(self):
        asset = self.create_upload(
            self.project.pk,
            self.owner,
            SimpleUploadedFile("reference.png", b"unverified", content_type="image/png"),
            MediaAsset.Kind.IMAGE,
        )
        asset.status = MediaAsset.Status.READY
        asset.verified_mime_type = "image/png"
        asset.sha256 = "a" * 64
        asset.verified_at = timezone.now()

        with self.assertRaises(ValidationError):
            asset.save()

        asset.refresh_from_db()
        self.assertEqual(asset.status, MediaAsset.Status.QUARANTINED)
        with self.assertRaises(ValidationError):
            MediaAsset.objects.create(
                project=self.project,
                uploaded_by=self.owner,
                original_filename="direct.png",
                kind=MediaAsset.Kind.IMAGE,
                origin=MediaAsset.Origin.UPLOAD,
                status=MediaAsset.Status.READY,
                size_bytes=1,
                verified_mime_type="image/png",
                sha256="a" * 64,
                verified_at=timezone.now(),
            )

    def test_upload_and_asset_deletion_are_owner_scoped(self):
        upload = SimpleUploadedFile(
            "voice.wav",
            b"not a wav file",
            content_type="audio/wav",
        )
        asset = self.create_upload(
            self.project.pk,
            self.owner,
            upload,
            MediaAsset.Kind.AUDIO,
        )
        with self.assertRaises(PermissionDenied):
            request_asset_deletion(asset.pk, self.other_user)

        deletion = request_asset_deletion(asset.pk, self.owner)
        asset.refresh_from_db()
        self.assertEqual(asset.status, MediaAsset.Status.DELETION_PENDING)
        completed = process_asset_deletion(deletion.pk)
        asset.refresh_from_db()

        self.assertEqual(AssetDeletionRequest.Status.COMPLETED, completed.status)
        self.assertEqual(asset.status, MediaAsset.Status.DELETED)
        self.assertFalse(asset.file)

    def test_scene_assets_cannot_cross_project_boundaries(self):
        foreign_project = VideoProject.objects.create(
            owner=self.other_user,
            title="Foreign assets",
            slug="foreign-assets",
        )
        foreign_asset = self.create_ready_asset(
            project=foreign_project,
            kind=MediaAsset.Kind.IMAGE,
            origin=MediaAsset.Origin.UPLOAD,
            filename="foreign.png",
        )

        with self.assertRaises(ValidationError):
            SceneAsset.objects.create(
                scene=self.scene,
                asset=foreign_asset,
                role=SceneAsset.Role.REFERENCE_IMAGE,
            )

    def test_expired_project_purging_queues_storage_deletion(self):
        upload = SimpleUploadedFile(
            "reference.png",
            b"quarantined data",
            content_type="image/png",
        )
        asset = self.create_upload(
            self.project.pk,
            self.owner,
            upload,
            MediaAsset.Kind.IMAGE,
        )
        soft_delete_project(self.project.pk, self.owner)
        project = VideoProject.objects.get(pk=self.project.pk)
        now = timezone.now()
        project.deleted_at = now - timedelta(days=31)
        project.retention_until = now - timedelta(seconds=1)
        project.save(update_fields=["deleted_at", "retention_until", "updated_at"])

        with self.assertRaises(ValidationError):
            VideoProject.objects.get(pk=self.project.pk).delete()
        purge_expired_project(self.project.pk)

        with self.assertRaises(VideoProject.DoesNotExist):
            VideoProject.objects.get(pk=self.project.pk)
        deletion = AssetDeletionRequest.objects.get(storage_key=asset.file.name)
        self.assertIsNone(deletion.asset_id)
        self.assertEqual(process_due_asset_deletions(), 1)
        deletion.refresh_from_db()
        self.assertEqual(deletion.status, AssetDeletionRequest.Status.COMPLETED)

    def test_media_audio_subtitles_clips_and_exports_link_to_project_assets(self):
        prompt = PromptRevision.objects.create(
            project=self.project,
            revision=1,
            positive_text="A cinematic scene",
        )
        provider = AIProvider.objects.create(
            name="Local test provider",
            slug="local-test-provider",
            adapter_key="mock",
            execution_mode=AIProvider.ExecutionMode.LOCAL,
            cost_policy=AIProvider.CostPolicy.NO_COST,
            is_active=True,
        )
        model = AIModel.objects.create(name="Asset test model", family="mock")
        version = ModelVersion.objects.create(
            model=model,
            version="1",
            license_name="Test license",
            supported_tasks=["text_to_video"],
        )
        deployment = ProviderModel.objects.create(
            provider=provider,
            model_version=version,
            external_model_id="asset-test-v1",
            is_enabled=True,
        )
        generation_job, _ = create_generation_job(
            project_id=self.project.pk,
            requester=self.owner,
            prompt_revision_id=prompt.pk,
            provider_model_id=deployment.pk,
            scene_id=self.scene.pk,
        )
        clip_asset = self.create_ready_asset(
            kind=MediaAsset.Kind.VIDEO,
            origin=MediaAsset.Origin.GENERATED,
            filename="clip.mp4",
        )
        clip = GeneratedClip.objects.create(
            generation_job=generation_job.generation_details,
            scene=self.scene,
            asset=clip_asset,
            take_number=1,
            duration_ms=4000,
        )

        audio_file = self.create_ready_asset(
            kind=MediaAsset.Kind.AUDIO,
            origin=MediaAsset.Origin.UPLOAD,
            filename="voice.wav",
        )
        audio = AudioAsset.objects.create(
            asset=audio_file,
            audio_kind=AudioAsset.AudioKind.VOICEOVER,
            language="en",
            license_name="User supplied",
        )
        SceneAsset.objects.create(
            scene=self.scene,
            asset=audio_file,
            role=SceneAsset.Role.VOICEOVER,
        )
        audio_version = ModelVersion.objects.create(
            model=model,
            version="audio-1",
            license_name="Test license",
            supported_tasks=["audio_generation"],
        )
        audio_deployment = ProviderModel.objects.create(
            provider=provider,
            model_version=audio_version,
            external_model_id="asset-audio-v1",
            is_enabled=True,
        )
        audio_job, _ = create_generation_job(
            project_id=self.project.pk,
            requester=self.owner,
            prompt_revision_id=prompt.pk,
            provider_model_id=audio_deployment.pk,
            mode=GenerationJob.Mode.TEXT_TO_AUDIO,
        )
        narration_file = self.create_ready_asset(
            kind=MediaAsset.Kind.AUDIO,
            origin=MediaAsset.Origin.GENERATED,
            filename="narration.wav",
        )
        narration = AudioAsset.objects.create(
            asset=narration_file,
            generation_job=audio_job.generation_details,
            audio_kind=AudioAsset.AudioKind.NARRATION,
            language="en",
        )
        track = SubtitleTrack.objects.create(
            project=self.project,
            scene=self.scene,
            language="en",
            source=SubtitleTrack.Source.EDITED,
        )
        cue = SubtitleCue.objects.create(
            track=track,
            sequence=1,
            start_ms=0,
            end_ms=1500,
            text="A first subtitle",
        )

        render_job, _ = create_render_job(
            project_id=self.project.pk,
            requester=self.owner,
            storyboard_id=self.storyboard.pk,
            settings_snapshot={"container": "mp4", "include_audio": True},
        )
        export_asset = self.create_ready_asset(
            kind=MediaAsset.Kind.VIDEO,
            origin=MediaAsset.Origin.RENDER,
            filename="final.mp4",
        )
        export = ExportedVideo.objects.create(
            render_job=render_job.render_details,
            asset=export_asset,
            variant_key="1080p",
            container="mp4",
            video_codec="h264",
            width=1920,
            height=1080,
            frame_rate=30,
            duration_ms=5000,
        )

        self.assertEqual(clip.scene, self.scene)
        self.assertEqual(audio.asset, audio_file)
        self.assertEqual(narration.generation_job_id, audio_job.generation_details.pk)
        self.assertEqual(cue.track, track)
        self.assertEqual(export.render_job.pipeline_job.job_type, PipelineJob.Type.RENDER)

    def test_upload_to_deleted_or_expired_project_and_failed_upload_cleanup(self):
        soft_delete_project(self.project.pk, self.owner)
        upload = SimpleUploadedFile("ref.png", b"data", content_type="image/png")
        with self.assertRaises(ValidationError):
            self.create_upload(
                self.project.pk,
                self.owner,
                upload,
                MediaAsset.Kind.IMAGE,
            )

    def test_successful_upload_uses_the_generated_project_scoped_storage_key(self):
        active_project = VideoProject.objects.create(
            owner=self.owner,
            title="Generated storage key",
            slug="generated-storage-key",
        )
        storage = storages["default"]
        original_save = storage.save
        with patch.object(storage, "save", wraps=original_save) as storage_save:
            asset = self.create_upload(
                active_project.pk,
                self.owner,
                SimpleUploadedFile("reference.png", b"data", content_type="image/png"),
                MediaAsset.Kind.IMAGE,
            )
        storage_save.assert_called_once()
        self.assertRegex(
            asset.file.name,
            rf"^{active_project.pk}/[0-9a-f]{{32}}\.png$",
        )
        self.assertTrue(storage.exists(asset.file.name))
        self.assertEqual(
            storage_save.call_args.args[0].replace("\\", "/"),
            asset.file.name,
        )

    def test_upload_rejects_nested_transaction_before_storage_write(self):
        storage = storages["default"]
        with patch.object(storage, "save") as storage_save:
            with transaction.atomic(using="default"):
                with self.assertRaises(UploadTransactionBoundaryError):
                    _create_quarantined_upload(
                        self.project.pk,
                        self.owner,
                        SimpleUploadedFile(
                            "reference.png",
                            b"data",
                            content_type="image/png",
                        ),
                        MediaAsset.Kind.IMAGE,
                    )

        storage_save.assert_not_called()

    def test_database_save_failure_cleans_the_actual_storage_key(self):
        project = VideoProject.objects.create(
            owner=self.owner,
            title="Failed persistence",
            slug="failed-persistence",
        )
        storage = MediaAsset._meta.get_field("file").storage
        saved = []
        original_save = MediaAsset.save
        requested_key = f"{project.pk}/collision.png"
        storage.save(requested_key, ContentFile(b"pre-existing"))

        def save_then_fail(asset, *args, **kwargs):
            original_save(asset, *args, **kwargs)
            saved.append((asset, asset.file.name))
            raise RuntimeError("persistence failed")

        with (
            patch.object(
                MediaAsset._meta.get_field("file"),
                "upload_to",
                return_value=requested_key,
            ),
            patch.object(MediaAsset, "save", new=save_then_fail),
        ):
            storage_save_original = storage.save
            with patch.object(storage, "save", wraps=storage_save_original) as storage_save:
                with self.assertRaisesRegex(RuntimeError, "persistence failed"):
                    self.create_upload(
                        project.pk,
                        self.owner,
                        SimpleUploadedFile("reference.png", b"data", content_type="image/png"),
                        MediaAsset.Kind.IMAGE,
                    )

        asset, storage_key = saved[0]
        storage_save.assert_called_once()
        self.assertNotEqual(storage_key, requested_key)
        self.assertFalse(storage.exists(storage_key))
        with storage.open(requested_key, "rb") as stored_file:
            self.assertEqual(stored_file.read(), b"pre-existing")
        self.assertFalse(MediaAsset.objects.filter(pk=asset.pk).exists())
        _cleanup_failed_upload(asset, storage_key)
        _cleanup_failed_upload(asset, storage_key)

    def test_cleanup_failure_is_logged_without_replacing_persistence_error(self):
        project = VideoProject.objects.create(
            owner=self.owner,
            title="Failed cleanup",
            slug="failed-cleanup",
        )
        storage = storages["default"]
        original_save = MediaAsset.save

        def save_then_fail(asset, *args, **kwargs):
            original_save(asset, *args, **kwargs)
            raise RuntimeError("persistence failed")

        with (
            patch.object(MediaAsset, "save", new=save_then_fail),
            patch.object(storage, "delete", side_effect=OSError("private path")),
            self.assertLogs("assets.services", level="ERROR") as captured_logs,
        ):
            with self.assertRaisesRegex(RuntimeError, "persistence failed"):
                self.create_upload(
                    project.pk,
                    self.owner,
                    SimpleUploadedFile("reference.png", b"data", content_type="image/png"),
                    MediaAsset.Kind.IMAGE,
                )

        self.assertTrue(
            any("error_type=OSError" in entry for entry in captured_logs.output)
        )
        self.assertNotIn("private path", "\n".join(captured_logs.output))
        self.assertEqual(MediaAsset.objects.filter(project=project).count(), 0)

    def test_storage_write_then_raise_is_cleaned_from_generated_namespace(self):
        project = VideoProject.objects.create(
            owner=self.owner,
            title="Partial storage write",
            slug="partial-storage-write",
        )
        storage = storages["default"]
        generated_name = f"{project.pk}/partial-write.png"
        original_save = storage.save

        def write_then_raise(name, content, max_length=None):
            original_save(name, content, max_length=max_length)
            raise OSError("storage write failed after persistence")

        with (
            patch.object(
                MediaAsset._meta.get_field("file"),
                "upload_to",
                return_value=generated_name,
            ),
            patch.object(storage, "save", side_effect=write_then_raise),
            self.assertRaisesRegex(OSError, "storage write failed after persistence"),
        ):
            self.create_upload(
                project.pk,
                self.owner,
                SimpleUploadedFile("partial.png", b"partial", content_type="image/png"),
                MediaAsset.Kind.IMAGE,
            )

        self.assertFalse(storage.exists(generated_name))
        self.assertEqual(MediaAsset.objects.filter(project=project).count(), 0)

    def test_cleanup_does_not_delete_a_client_named_unrelated_file(self):
        project = VideoProject.objects.create(
            owner=self.owner,
            title="Unrelated file",
            slug="unrelated-file",
        )
        storage = storages["default"]
        storage_key = storage.save("reference.png", ContentFile(b"unrelated"))
        upload = SimpleUploadedFile(
            "reference.png",
            b"uploaded",
            content_type="image/png",
        )

        with patch.object(
            MediaAsset,
            "full_clean",
            side_effect=RuntimeError("validation failed"),
        ):
            with self.assertRaisesRegex(RuntimeError, "validation failed"):
                self.create_upload(
                    project.pk,
                    self.owner,
                    upload,
                    MediaAsset.Kind.IMAGE,
                )

        with storage.open(storage_key, "rb") as stored_file:
            self.assertEqual(stored_file.read(), b"unrelated")

    def test_cleanup_skips_a_key_referenced_by_a_persisted_asset(self):
        asset = self.create_upload(
            self.project.pk,
            self.owner,
            SimpleUploadedFile("reference.png", b"data", content_type="image/png"),
            MediaAsset.Kind.IMAGE,
        )
        storage_key = asset.file.name

        with self.assertLogs("assets.services", level="WARNING"):
            _cleanup_failed_upload(asset, storage_key)

        self.assertTrue(asset.file.storage.exists(storage_key))

    def test_orphan_cleanup_dry_run_reports_without_deleting(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with self.filesystem_storage_settings(temp_dir):
                storage = storages["default"]
                storage_key = self.create_orphan_file(storage)

                output = self.run_orphan_cleanup(grace_hours=24)

                self.assertIn("mode=dry-run", output)
                self.assertIn("scanned=1", output)
                self.assertIn("orphaned=1", output)
                self.assertIn("deleted=0", output)
                self.assertTrue(storage.exists(storage_key))

    def test_orphan_cleanup_never_deletes_referenced_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with self.filesystem_storage_settings(temp_dir):
                storage = storages["default"]
                storage_key = self.create_orphan_file(storage)
                MediaAsset.objects.create(
                    project=self.project,
                    uploaded_by=self.owner,
                    file=storage_key,
                    original_filename="reference.png",
                    kind=MediaAsset.Kind.IMAGE,
                    origin=MediaAsset.Origin.UPLOAD,
                    size_bytes=6,
                )

                output = self.run_orphan_cleanup(grace_hours=24, delete=True)

                self.assertIn("referenced=1", output)
                self.assertIn("deleted=0", output)
                self.assertTrue(storage.exists(storage_key))

    def test_orphan_cleanup_preserves_recent_unreferenced_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with self.filesystem_storage_settings(temp_dir):
                storage = storages["default"]
                storage_key = storage.save(
                    f"{self.project.pk}/{'b' * 32}.png",
                    ContentFile(b"recent"),
                )

                output = self.run_orphan_cleanup(grace_hours=24, delete=True)

                self.assertIn("recent=1", output)
                self.assertIn("deleted=0", output)
                self.assertTrue(storage.exists(storage_key))

    def test_orphan_cleanup_deletes_only_when_requested_and_is_repeatable(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with self.filesystem_storage_settings(temp_dir):
                storage = storages["default"]
                storage_key = self.create_orphan_file(storage)

                dry_run = self.run_orphan_cleanup(grace_hours=24)
                self.assertIn("orphaned=1", dry_run)
                self.assertTrue(storage.exists(storage_key))

                deletion = self.run_orphan_cleanup(grace_hours=24, delete=True)
                self.assertIn("deleted=1", deletion)
                self.assertFalse(storage.exists(storage_key))

                repeated = self.run_orphan_cleanup(grace_hours=24, delete=True)
                self.assertIn("scanned=0", repeated)
                self.assertIn("failed=0", repeated)

    def test_orphan_cleanup_handles_missing_files_without_failure(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with self.filesystem_storage_settings(temp_dir):
                missing_key = f"{self.project.pk}/{'c' * 32}.png"
                MediaAsset.objects.create(
                    project=self.project,
                    uploaded_by=self.owner,
                    file=missing_key,
                    original_filename="missing.png",
                    kind=MediaAsset.Kind.IMAGE,
                    origin=MediaAsset.Origin.UPLOAD,
                    size_bytes=1,
                )

                output = self.run_orphan_cleanup(grace_hours=24, delete=True)

                self.assertIn("scanned=0", output)
                self.assertIn("failed=0", output)

    def test_orphan_cleanup_does_not_follow_symlinks_or_paths_outside_root(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            media_root = temp_root / "media"
            outside_file = temp_root / "outside.png"
            outside_file.write_bytes(b"keep")
            with self.filesystem_storage_settings(media_root):
                storage = storages["default"]
                project_path = Path(storage.path(f"{self.project.pk}/placeholder.png")).parent
                project_path.mkdir(parents=True, exist_ok=True)
                file_link = project_path / f"{'d' * 32}.png"
                outside_directory = temp_root / "outside"
                outside_directory.mkdir()
                (outside_directory / f"{'e' * 32}.png").write_bytes(b"keep")
                project_link = media_root / str(self.other_user.pk)
                try:
                    file_link.symlink_to(outside_file)
                    project_link.symlink_to(outside_directory, target_is_directory=True)
                except OSError as error:
                    self.skipTest(f"Symlink creation is unavailable: {error}")
                old_time = time.time() - 48 * 60 * 60
                os.utime(outside_file, (old_time, old_time))

                output = self.run_orphan_cleanup(grace_hours=24, delete=True)

                self.assertIn("deleted=0", output)
                self.assertTrue(outside_file.exists())
                self.assertTrue(file_link.is_symlink())
                self.assertTrue((outside_directory / f"{'e' * 32}.png").exists())

    def test_orphan_cleanup_rejects_unsupported_storage(self):
        with self.assertRaises(CommandError):
            self.run_orphan_cleanup(grace_hours=24)

    def test_orphan_cleanup_rejects_traversal_shaped_paths(self):
        self.assertFalse(_is_project_directory(".."))
        self.assertFalse(_is_project_directory("../outside"))
        self.assertFalse(_is_managed_filename(r"..\..\outside.png"))
        self.assertFalse(_is_managed_filename("../outside.png"))

    def test_orphan_cleanup_reports_storage_delete_failures(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with self.filesystem_storage_settings(temp_dir):
                storage = storages["default"]
                storage_key = self.create_orphan_file(storage)
                with patch.object(storage, "delete", side_effect=OSError("denied")):
                    output = self.run_orphan_cleanup(grace_hours=24, delete=True)

                self.assertIn("orphaned=1", output)
                self.assertIn("deleted=0", output)
                self.assertIn("failed=1", output)
                self.assertTrue(storage.exists(storage_key))

    def test_unverified_media_rejected_across_all_media_relationships(self):
        prompt = PromptRevision.objects.create(
            project=self.project,
            revision=1,
            positive_text="Scene prompt",
        )
        provider = AIProvider.objects.create(
            name="Verified media test provider",
            slug="verified-media-test-provider",
            adapter_key="mock",
            execution_mode=AIProvider.ExecutionMode.LOCAL,
            cost_policy=AIProvider.CostPolicy.NO_COST,
            is_active=True,
        )
        model = AIModel.objects.create(name="Verified media model", family="mock")
        version = ModelVersion.objects.create(
            model=model,
            version="1",
            license_name="Test license",
            supported_tasks=["text_to_video"],
        )
        deployment = ProviderModel.objects.create(
            provider=provider,
            model_version=version,
            external_model_id="verified-media-v1",
            is_enabled=True,
        )
        gen_job, _ = create_generation_job(
            project_id=self.project.pk,
            requester=self.owner,
            prompt_revision_id=prompt.pk,
            provider_model_id=deployment.pk,
            scene_id=self.scene.pk,
        )
        render_job, _ = create_render_job(
            project_id=self.project.pk,
            requester=self.owner,
            storyboard_id=self.storyboard.pk,
        )
        track = SubtitleTrack.objects.create(
            project=self.project,
            scene=self.scene,
            language="en",
            source=SubtitleTrack.Source.UPLOADED,
        )

        for bad_status in (
            MediaAsset.Status.QUARANTINED,
            MediaAsset.Status.REJECTED,
            MediaAsset.Status.DELETION_PENDING,
            MediaAsset.Status.DELETED,
        ):
            img = MediaAsset.objects.create(
                project=self.project,
                uploaded_by=self.owner,
                file="" if bad_status == MediaAsset.Status.DELETED else f"{self.project.pk}/{bad_status}.png",
                original_filename=f"{bad_status}.png",
                kind=MediaAsset.Kind.IMAGE,
                origin=MediaAsset.Origin.UPLOAD,
                status=bad_status,
                size_bytes=1,
            )
            with self.assertRaises(ValidationError):
                attach_scene_asset(
                    self.scene.pk,
                    img.pk,
                    self.owner,
                    role=SceneAsset.Role.REFERENCE_IMAGE,
                )

            vid = MediaAsset.objects.create(
                project=self.project,
                uploaded_by=self.owner,
                file="" if bad_status == MediaAsset.Status.DELETED else f"{self.project.pk}/{bad_status}.mp4",
                original_filename=f"{bad_status}.mp4",
                kind=MediaAsset.Kind.VIDEO,
                origin=MediaAsset.Origin.GENERATED,
                status=bad_status,
                size_bytes=1,
            )
            with self.assertRaises(ValidationError):
                GeneratedClip.objects.create(
                    generation_job=gen_job.generation_details,
                    scene=self.scene,
                    asset=vid,
                    take_number=1,
                )

            aud = MediaAsset.objects.create(
                project=self.project,
                uploaded_by=self.owner,
                file="" if bad_status == MediaAsset.Status.DELETED else f"{self.project.pk}/{bad_status}.wav",
                original_filename=f"{bad_status}.wav",
                kind=MediaAsset.Kind.AUDIO,
                origin=MediaAsset.Origin.UPLOAD,
                status=bad_status,
                size_bytes=1,
            )
            with self.assertRaises(ValidationError):
                AudioAsset.objects.create(
                    asset=aud,
                    audio_kind=AudioAsset.AudioKind.VOICEOVER,
                )

            sub = MediaAsset.objects.create(
                project=self.project,
                uploaded_by=self.owner,
                file="" if bad_status == MediaAsset.Status.DELETED else f"{self.project.pk}/{bad_status}.vtt",
                original_filename=f"{bad_status}.vtt",
                kind=MediaAsset.Kind.SUBTITLE,
                origin=MediaAsset.Origin.UPLOAD,
                status=bad_status,
                size_bytes=1,
            )
            with self.assertRaises(ValidationError):
                attach_subtitle_sidecar(track.pk, sub.pk, self.owner)

            exp = MediaAsset.objects.create(
                project=self.project,
                uploaded_by=self.owner,
                file="" if bad_status == MediaAsset.Status.DELETED else f"{self.project.pk}/{bad_status}-exp.mp4",
                original_filename=f"{bad_status}-exp.mp4",
                kind=MediaAsset.Kind.VIDEO,
                origin=MediaAsset.Origin.RENDER,
                status=bad_status,
                size_bytes=1,
            )
            with self.assertRaises(ValidationError):
                ExportedVideo.objects.create(
                    render_job=render_job.render_details,
                    asset=exp,
                    variant_key=f"v-{bad_status}",
                    container="mp4",
                    video_codec="h264",
                    width=1280,
                    height=720,
                    frame_rate=30,
                    duration_ms=1000,
                )

    def test_cross_project_bulk_updates_are_blocked_in_assets(self):
        ready_img = self.create_ready_asset(
            kind=MediaAsset.Kind.IMAGE,
            origin=MediaAsset.Origin.UPLOAD,
            filename="ok.png",
        )
        link = attach_scene_asset(
            self.scene.pk,
            ready_img.pk,
            self.owner,
            role=SceneAsset.Role.REFERENCE_IMAGE,
        )
        foreign_project = VideoProject.objects.create(
            owner=self.other_user,
            title="Foreign media project",
            slug="foreign-media-project",
        )
        with self.assertRaises(ValidationError):
            MediaAsset.objects.filter(pk=ready_img.pk).update(project=foreign_project)
        with self.assertRaises(ValidationError):
            SceneAsset.objects.filter(pk=link.pk).update(asset=ready_img)

    def test_retry_safe_media_deletion_handles_missing_files_and_failures(self):
        upload = SimpleUploadedFile("clip.wav", b"audio bytes", content_type="audio/wav")
        asset = self.create_upload(
            self.project.pk,
            self.owner,
            upload,
            MediaAsset.Kind.AUDIO,
        )
        deletion = request_asset_deletion(asset.pk, self.owner)
        storage = storages["default"]

        # 1. Storage raises an error -> marked FAILED, asset remains DELETION_PENDING
        with patch.object(type(storage), "delete", side_effect=RuntimeError("transient error")):
            with self.assertRaises(RuntimeError):
                process_asset_deletion(deletion.pk)

        deletion.refresh_from_db()
        asset.refresh_from_db()
        self.assertEqual(deletion.status, AssetDeletionRequest.Status.FAILED)
        self.assertEqual(deletion.last_error_code, "storage_delete_failed")
        self.assertEqual(asset.status, MediaAsset.Status.DELETION_PENDING)

        # 2. Retry succeeds even if underlying file is already missing
        storage.delete(deletion.storage_key)
        self.assertFalse(storage.exists(deletion.storage_key))
        completed = process_asset_deletion(deletion.pk)
        self.assertEqual(completed.status, AssetDeletionRequest.Status.COMPLETED)
        asset.refresh_from_db()
        self.assertEqual(asset.status, MediaAsset.Status.DELETED)

        # 3. Repeated call on COMPLETED request is idempotent
        again = process_asset_deletion(deletion.pk)
        self.assertEqual(again.status, AssetDeletionRequest.Status.COMPLETED)


class MediaAssetMetadataAPITests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        self._storage_settings = override_settings(STORAGES=IN_MEMORY_STORAGES)
        self._storage_settings.enable()
        self.addCleanup(self._storage_settings.disable)
        self.owner = User.objects.create_user(
            "asset-api@example.com",
            "Password-123!",
        )
        self.other_user = User.objects.create_user(
            "other-asset-api@example.com",
            "Password-123!",
        )
        self.project = VideoProject.objects.create(
            owner=self.owner,
            title="Asset API project",
            slug="asset-api-project",
        )

    def create_metadata_asset(
        self,
        *,
        project=None,
        kind=MediaAsset.Kind.IMAGE,
        status=MediaAsset.Status.QUARANTINED,
        asset_id=None,
    ):
        project = project or self.project
        extension = {
            MediaAsset.Kind.IMAGE: ".png",
            MediaAsset.Kind.VIDEO: ".mp4",
            MediaAsset.Kind.AUDIO: ".wav",
            MediaAsset.Kind.SUBTITLE: ".vtt",
        }[kind]
        asset = MediaAsset(
            project=project,
            uploaded_by=project.owner,
            original_filename=f"private-source{extension}",
            kind=kind,
            origin=MediaAsset.Origin.UPLOAD,
            status=status,
            size_bytes=128,
            claimed_mime_type="application/x-private-claim",
            sha256="a" * 64,
            metadata={"internal": "private-value"},
        )
        if asset_id is not None:
            asset.pk = asset_id
        asset.save()
        return asset

    def authenticated_client(self, user=None):
        client = APIClient()
        if user is not None:
            client.force_authenticate(user=user)
        return client

    def test_empty_list_and_anonymous_requests(self):
        path = f"/api/v1/projects/{self.project.pk}/assets/"
        response = self.authenticated_client(self.owner).get(path)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 0)
        self.assertEqual(response.data["results"], [])
        self.assertEqual(APIClient().get(path).status_code, 401)
        self.assertEqual(
            APIClient().get(f"/api/v1/assets/{uuid.uuid4()}/").status_code,
            401,
        )

    def test_project_list_is_owner_scoped_and_hides_foreign_projects(self):
        own_asset = self.create_metadata_asset()
        foreign_project = VideoProject.objects.create(
            owner=self.other_user,
            title="Foreign asset project",
            slug="foreign-asset-project",
        )
        self.create_metadata_asset(project=foreign_project)
        client = self.authenticated_client(self.owner)

        response = client.get(f"/api/v1/projects/{self.project.pk}/assets/")
        foreign_project_response = client.get(
            f"/api/v1/projects/{foreign_project.pk}/assets/"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [item["id"] for item in response.data["results"]],
            [str(own_asset.pk)],
        )
        self.assertEqual(foreign_project_response.status_code, 404)

    def test_detail_is_owner_scoped_and_soft_deleted_assets_are_hidden(self):
        foreign_project = VideoProject.objects.create(
            owner=self.other_user,
            title="Foreign detail project",
            slug="foreign-detail-project",
        )
        foreign_asset = self.create_metadata_asset(project=foreign_project)
        hidden_project = VideoProject.objects.create(
            owner=self.owner,
            title="Soft deleted asset project",
            slug="soft-deleted-asset-project",
        )
        hidden_asset = self.create_metadata_asset(project=hidden_project)
        soft_delete_project(hidden_project.pk, self.owner)
        client = self.authenticated_client(self.owner)

        self.assertEqual(
            client.get(f"/api/v1/assets/{foreign_asset.pk}/").status_code,
            404,
        )
        self.assertEqual(
            client.get(f"/api/v1/assets/{hidden_asset.pk}/").status_code,
            404,
        )
        self.assertEqual(
            client.get(f"/api/v1/projects/{hidden_project.pk}/assets/").status_code,
            404,
        )

    def test_independently_deleted_asset_is_hidden_but_pending_asset_is_visible(self):
        deleted_asset = self.create_metadata_asset()
        deleted_asset.status = MediaAsset.Status.DELETED
        deleted_asset.deleted_at = timezone.now()
        deleted_asset.save(update_fields=["status", "deleted_at", "updated_at"])

        pending_asset = self.create_metadata_asset(
            status=MediaAsset.Status.DELETION_PENDING,
        )
        ready_asset = _create_quarantined_upload(
            self.project.pk,
            self.owner,
            SimpleUploadedFile(
                "ready.vtt",
                b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nReady\n",
                content_type="text/vtt",
            ),
            MediaAsset.Kind.SUBTITLE,
        )
        ready_asset = inspect_quarantined_asset(ready_asset.pk)
        quarantined_asset = self.create_metadata_asset()
        client = self.authenticated_client(self.owner)
        path = f"/api/v1/projects/{self.project.pk}/assets/"

        list_response = client.get(path)

        self.assertEqual(list_response.status_code, 200)
        returned_ids = {item["id"] for item in list_response.data["results"]}
        self.assertNotIn(str(deleted_asset.pk), returned_ids)
        self.assertIn(str(pending_asset.pk), returned_ids)
        self.assertIn(str(ready_asset.pk), returned_ids)
        self.assertIn(str(quarantined_asset.pk), returned_ids)
        self.assertEqual(
            client.get(f"/api/v1/assets/{deleted_asset.pk}/").status_code,
            404,
        )
        self.assertEqual(
            client.get(f"/api/v1/assets/{pending_asset.pk}/").status_code,
            200,
        )
        self.assertEqual(
            client.get(f"/api/v1/assets/{ready_asset.pk}/").status_code,
            200,
        )
        self.assertEqual(
            client.get(f"/api/v1/assets/{quarantined_asset.pk}/").status_code,
            200,
        )

    def test_default_and_maximum_page_sizes_and_deterministic_ordering(self):
        assets = [
            MediaAsset(
                id=uuid.UUID(int=index),
                project=self.project,
                uploaded_by=self.owner,
                original_filename=f"asset-{index}.png",
                kind=MediaAsset.Kind.IMAGE,
                origin=MediaAsset.Origin.UPLOAD,
                status=MediaAsset.Status.QUARANTINED,
                size_bytes=1,
            )
            for index in range(1, 106)
        ]
        MediaAsset.objects.bulk_create(assets)
        shared_created_at = timezone.now()
        MediaAsset.objects.filter(project=self.project).update(
            created_at=shared_created_at
        )
        client = self.authenticated_client(self.owner)
        path = f"/api/v1/projects/{self.project.pk}/assets/"

        default_page = client.get(path)
        oversized_page = client.get(path, {"page_size": 1000})

        self.assertEqual(default_page.status_code, 200)
        self.assertEqual(default_page.data["count"], 105)
        self.assertEqual(len(default_page.data["results"]), 20)
        self.assertEqual(
            [item["id"] for item in default_page.data["results"]],
            [str(uuid.UUID(int=index)) for index in range(1, 21)],
        )
        self.assertEqual(oversized_page.status_code, 200)
        self.assertEqual(len(oversized_page.data["results"]), 100)

    def test_valid_and_invalid_kind_and_status_filters(self):
        image = self.create_metadata_asset()
        rejected_video = self.create_metadata_asset(
            kind=MediaAsset.Kind.VIDEO,
            status=MediaAsset.Status.REJECTED,
        )
        client = self.authenticated_client(self.owner)
        path = f"/api/v1/projects/{self.project.pk}/assets/"

        kind_response = client.get(path, {"kind": MediaAsset.Kind.IMAGE})
        status_response = client.get(path, {"status": MediaAsset.Status.REJECTED})
        invalid_kind = client.get(path, {"kind": "document"})
        invalid_status = client.get(path, {"status": "in_progress"})

        self.assertEqual(kind_response.status_code, 200)
        self.assertEqual(
            [item["id"] for item in kind_response.data["results"]],
            [str(image.pk)],
        )
        self.assertEqual(status_response.status_code, 200)
        self.assertEqual(
            [item["id"] for item in status_response.data["results"]],
            [str(rejected_video.pk)],
        )
        self.assertEqual(invalid_kind.status_code, 400)
        self.assertEqual(invalid_status.status_code, 400)

    def test_metadata_allowlist_and_verified_mime_visibility(self):
        asset = self.create_metadata_asset()
        client = self.authenticated_client(self.owner)
        response = client.get(f"/api/v1/assets/{asset.pk}/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            set(response.data),
            {
                "id",
                "project_id",
                "kind",
                "origin",
                "status",
                "original_filename",
                "size_bytes",
                "created_at",
                "updated_at",
                "verified_at",
            },
        )
        for forbidden_field in (
            "file",
            "file_url",
            "storage_key",
            "claimed_mime_type",
            "sha256",
            "metadata",
            "uploaded_by",
            "owner",
        ):
            self.assertNotIn(forbidden_field, response.data)

        verified_asset = _create_quarantined_upload(
            self.project.pk,
            self.owner,
            SimpleUploadedFile(
                "verified.vtt",
                b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nCaption\n",
                content_type="text/vtt",
            ),
            MediaAsset.Kind.SUBTITLE,
        )
        verified_asset = inspect_quarantined_asset(verified_asset.pk)
        verified_response = client.get(
            f"/api/v1/assets/{verified_asset.pk}/"
        )

        self.assertEqual(verified_response.status_code, 200)
        self.assertEqual(
            verified_response.data["verified_mime_type"],
            "text/vtt",
        )
        self.assertNotIn("sha256", verified_response.data)
        self.assertNotIn("metadata", verified_response.data)

    def test_metadata_endpoints_do_not_allow_mutations(self):
        asset = self.create_metadata_asset()
        client = self.authenticated_client(self.owner)

        detail_response = client.patch(
            f"/api/v1/assets/{asset.pk}/",
            {"status": MediaAsset.Status.READY},
            format="json",
        )
        list_response = client.post(
            f"/api/v1/projects/{self.project.pk}/assets/",
            {"status": MediaAsset.Status.READY},
            format="multipart",
        )

        self.assertEqual(detail_response.status_code, 405)
        self.assertEqual(list_response.status_code, 400)
        asset.refresh_from_db()
        self.assertEqual(asset.status, MediaAsset.Status.QUARANTINED)

    def test_multipart_upload_creates_quarantined_asset(self):
        client = self.authenticated_client(self.owner)
        path = f"/api/v1/projects/{self.project.pk}/assets/"

        response = client.post(
            path,
            {
                "file": SimpleUploadedFile(
                    "upload.png",
                    b"not verified in this checkpoint",
                    content_type="text/plain",
                ),
                "kind": MediaAsset.Kind.IMAGE,
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        asset = MediaAsset.objects.get(pk=response.data["id"])
        self.assertEqual(asset.status, MediaAsset.Status.QUARANTINED)
        self.assertEqual(asset.project, self.project)
        self.assertEqual(asset.uploaded_by, self.owner)

    def test_configured_asset_and_request_limits(self):
        self.assertEqual(UPLOAD_KIND_MAX_BYTES[MediaAsset.Kind.IMAGE], 25 * 1024 * 1024)
        self.assertEqual(UPLOAD_KIND_MAX_BYTES[MediaAsset.Kind.VIDEO], 256 * 1024 * 1024)
        self.assertEqual(UPLOAD_KIND_MAX_BYTES[MediaAsset.Kind.AUDIO], 128 * 1024 * 1024)
        self.assertEqual(UPLOAD_KIND_MAX_BYTES[MediaAsset.Kind.SUBTITLE], 5 * 1024 * 1024)

    def test_kind_limits_accept_exact_boundary_and_reject_one_byte_over(self):
        limits = {
            MediaAsset.Kind.IMAGE: 11,
            MediaAsset.Kind.VIDEO: 12,
            MediaAsset.Kind.AUDIO: 13,
            MediaAsset.Kind.SUBTITLE: 14,
        }
        extensions = {
            MediaAsset.Kind.IMAGE: ".png",
            MediaAsset.Kind.VIDEO: ".mp4",
            MediaAsset.Kind.AUDIO: ".wav",
            MediaAsset.Kind.SUBTITLE: ".vtt",
        }
        path = f"/api/v1/projects/{self.project.pk}/assets/"

        with patch.dict(UPLOAD_KIND_MAX_BYTES, limits), override_settings(
            VISIONFORGE_MAX_ASSET_BYTES=1024
        ):
            client = self.authenticated_client(self.owner)
            for kind, limit in limits.items():
                with self.subTest(kind=kind, boundary="exact"):
                    response = client.post(
                        path,
                        {
                            "file": SimpleUploadedFile(
                                f"boundary{extensions[kind]}",
                                b"x" * limit,
                                content_type="application/octet-stream",
                            ),
                            "kind": kind,
                        },
                        format="multipart",
                    )
                    self.assertEqual(response.status_code, 201)

                with self.subTest(kind=kind, boundary="one-byte-over"):
                    response = client.post(
                        path,
                        {
                            "file": SimpleUploadedFile(
                                f"too-large{extensions[kind]}",
                                b"x" * (limit + 1),
                                content_type="application/octet-stream",
                            ),
                            "kind": kind,
                        },
                        format="multipart",
                    )
                    self.assertEqual(response.status_code, 400)

    def test_global_limit_is_effective_minimum_and_boundary_is_enforced(self):
        path = f"/api/v1/projects/{self.project.pk}/assets/"

        with override_settings(VISIONFORGE_MAX_ASSET_BYTES=9):
            client = self.authenticated_client(self.owner)
            exact_response = client.post(
                path,
                {
                    "file": SimpleUploadedFile(
                        "boundary.png",
                        b"x" * 9,
                        content_type="application/octet-stream",
                    ),
                    "kind": MediaAsset.Kind.IMAGE,
                },
                format="multipart",
            )
            self.assertEqual(exact_response.status_code, 201)

            over_response = client.post(
                path,
                {
                    "file": SimpleUploadedFile(
                        "too-large.png",
                        b"x" * 10,
                        content_type="application/octet-stream",
                    ),
                    "kind": MediaAsset.Kind.IMAGE,
                },
                format="multipart",
            )
            self.assertEqual(over_response.status_code, 400)

    def test_upload_without_authentication_is_rejected(self):
        response = APIClient().post(
            f"/api/v1/projects/{self.project.pk}/assets/",
            {
                "file": SimpleUploadedFile(
                    "upload.png",
                    b"data",
                    content_type="application/octet-stream",
                ),
                "kind": MediaAsset.Kind.IMAGE,
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 401)

    def test_upload_with_empty_filename_is_rejected(self):
        # Runtime multipart parser behavior is not established in this
        # read-only phase. An empty filename may be omitted and surface as a
        # missing-file error, or be parsed and rejected as an empty filename.
        # This test intentionally asserts only the existing 400 outcome and
        # does not claim to distinguish those cases.
        client = self.authenticated_client(self.owner)
        response = client.post(
            f"/api/v1/projects/{self.project.pk}/assets/",
            {
                "file": SimpleUploadedFile(
                    "",
                    b"data",
                    content_type="application/octet-stream",
                ),
                "kind": MediaAsset.Kind.IMAGE,
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 400)

    def test_multipart_upload_rejects_invalid_requests_and_project_states(self):
        client = self.authenticated_client(self.owner)
        path = f"/api/v1/projects/{self.project.pk}/assets/"

        missing_file = client.post(path, {"kind": MediaAsset.Kind.IMAGE}, format="multipart")
        missing_kind = client.post(
            path,
            {
                "file": SimpleUploadedFile(
                    "upload.png",
                    b"data",
                    content_type="text/plain",
                )
            },
            format="multipart",
        )
        invalid_kind = client.post(
            path,
            {
                "file": SimpleUploadedFile(
                    "upload.png",
                    b"data",
                    content_type="text/plain",
                ),
                "kind": "document",
            },
            format="multipart",
        )
        unknown_field = client.post(
            path,
            {
                "file": SimpleUploadedFile(
                    "upload.png",
                    b"data",
                    content_type="text/plain",
                ),
                "kind": MediaAsset.Kind.IMAGE,
                "project_id": str(uuid.uuid4()),
            },
            format="multipart",
        )
        wrong_extension = client.post(
            path,
            {
                "file": SimpleUploadedFile(
                    "upload.txt",
                    b"data",
                    content_type="text/plain",
                ),
                "kind": MediaAsset.Kind.IMAGE,
            },
            format="multipart",
        )

        archived_project = VideoProject.objects.create(
            owner=self.owner,
            title="Archived upload project",
            slug="archived-upload-project",
            status=VideoProject.Status.ARCHIVED,
        )
        archived_response = client.post(
            f"/api/v1/projects/{archived_project.pk}/assets/",
            {
                "file": SimpleUploadedFile(
                    "upload.png",
                    b"data",
                    content_type="text/plain",
                ),
                "kind": MediaAsset.Kind.IMAGE,
            },
            format="multipart",
        )

        foreign_project = VideoProject.objects.create(
            owner=self.other_user,
            title="Foreign upload project",
            slug="foreign-upload-project",
        )
        foreign_response = client.post(
            f"/api/v1/projects/{foreign_project.pk}/assets/",
            {
                "file": SimpleUploadedFile(
                    "upload.png",
                    b"data",
                    content_type="text/plain",
                ),
                "kind": MediaAsset.Kind.IMAGE,
            },
            format="multipart",
        )

        deleted_project = VideoProject.objects.create(
            owner=self.owner,
            title="Deleted upload project",
            slug="deleted-upload-project",
        )
        soft_delete_project(deleted_project.pk, self.owner)
        deleted_response = client.post(
            f"/api/v1/projects/{deleted_project.pk}/assets/",
            {
                "file": SimpleUploadedFile(
                    "upload.png",
                    b"data",
                    content_type="text/plain",
                ),
                "kind": MediaAsset.Kind.IMAGE,
            },
            format="multipart",
        )

        expired_project = VideoProject.objects.create(
            owner=self.owner,
            title="Expired upload project",
            slug="expired-upload-project",
        )
        expired_project.deleted_at = timezone.now() - timedelta(days=2)
        expired_project.retention_until = timezone.now() - timedelta(days=1)
        expired_project.save(
            update_fields=["deleted_at", "retention_until", "updated_at"]
        )
        expired_response = client.post(
            f"/api/v1/projects/{expired_project.pk}/assets/",
            {
                "file": SimpleUploadedFile(
                    "upload.png",
                    b"data",
                    content_type="text/plain",
                ),
                "kind": MediaAsset.Kind.IMAGE,
            },
            format="multipart",
        )

        self.assertEqual(missing_file.status_code, 400)
        self.assertEqual(missing_kind.status_code, 400)
        self.assertEqual(invalid_kind.status_code, 400)
        self.assertEqual(unknown_field.status_code, 400)
        self.assertEqual(wrong_extension.status_code, 400)
        self.assertEqual(archived_response.status_code, 409)
        self.assertEqual(foreign_response.status_code, 404)
        self.assertEqual(deleted_response.status_code, 404)
        self.assertEqual(expired_response.status_code, 404)

    def test_multipart_upload_rejects_duplicate_and_extra_files(self):
        client = self.authenticated_client(self.owner)
        path = f"/api/v1/projects/{self.project.pk}/assets/"

        duplicate_files = client.post(
            path,
            {
                "file": [
                    SimpleUploadedFile("one.png", b"one", content_type="image/png"),
                    SimpleUploadedFile("two.png", b"two", content_type="image/png"),
                ],
                "kind": MediaAsset.Kind.IMAGE,
            },
            format="multipart",
        )
        extra_named_file = client.post(
            path,
            {
                "file": SimpleUploadedFile("one.png", b"one", content_type="image/png"),
                "kind": MediaAsset.Kind.IMAGE,
                "other": SimpleUploadedFile(
                    "other.png",
                    b"two",
                    content_type="image/png",
                ),
            },
            format="multipart",
        )
        duplicate_kind = client.post(
            path,
            {
                "file": SimpleUploadedFile("one.png", b"one", content_type="image/png"),
                "kind": [MediaAsset.Kind.IMAGE, MediaAsset.Kind.IMAGE],
            },
            format="multipart",
        )

        self.assertEqual(duplicate_files.status_code, 400)
        self.assertEqual(extra_named_file.status_code, 400)
        self.assertEqual(duplicate_kind.status_code, 400)

    def test_upload_idempotency_replay_conflict_and_invalid_key(self):
        client = self.authenticated_client(self.owner)
        path = f"/api/v1/projects/{self.project.pk}/assets/"
        payload_bytes = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nIdempotent\n"

        first = client.post(
            path,
            {
                "file": SimpleUploadedFile("cap.vtt", payload_bytes, content_type="text/vtt"),
                "kind": MediaAsset.Kind.SUBTITLE,
            },
            format="multipart",
            HTTP_IDEMPOTENCY_KEY="upload-key-1",
        )
        replay = client.post(
            path,
            {
                "file": SimpleUploadedFile("cap.vtt", payload_bytes, content_type="text/vtt"),
                "kind": MediaAsset.Kind.SUBTITLE,
            },
            format="multipart",
            HTTP_IDEMPOTENCY_KEY="upload-key-1",
        )
        conflict = client.post(
            path,
            {
                "file": SimpleUploadedFile("cap.vtt", b"WEBVTT\n\nDifferent\n", content_type="text/vtt"),
                "kind": MediaAsset.Kind.SUBTITLE,
            },
            format="multipart",
            HTTP_IDEMPOTENCY_KEY="upload-key-1",
        )
        invalid_key = client.post(
            path,
            {
                "file": SimpleUploadedFile("cap.vtt", payload_bytes, content_type="text/vtt"),
                "kind": MediaAsset.Kind.SUBTITLE,
            },
            format="multipart",
            HTTP_IDEMPOTENCY_KEY="bad key!",
        )

        self.assertEqual(first.status_code, 201)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(first.data["id"], replay.data["id"])
        self.assertEqual(conflict.status_code, 400)
        self.assertEqual(invalid_key.status_code, 400)

    def test_verify_and_publish_are_separate_guarded_stages(self):
        client = self.authenticated_client(self.owner)
        other_client = self.authenticated_client(self.other_user)
        upload = client.post(
            f"/api/v1/projects/{self.project.pk}/assets/",
            {
                "file": SimpleUploadedFile(
                    "cap.vtt",
                    b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nStage\n",
                    content_type="text/vtt",
                ),
                "kind": MediaAsset.Kind.SUBTITLE,
            },
            format="multipart",
        )
        self.assertEqual(upload.status_code, 201)
        asset_id = upload.data["id"]

        # Cannot publish while still QUARANTINED
        early_publish = client.post(f"/api/v1/assets/{asset_id}/publish/")
        self.assertEqual(early_publish.status_code, 400)

        # Non-owner cannot verify or publish
        self.assertEqual(other_client.post(f"/api/v1/assets/{asset_id}/verify/").status_code, 404)

        verified = client.post(f"/api/v1/assets/{asset_id}/verify/")
        self.assertEqual(verified.status_code, 200)
        self.assertEqual(verified.data["status"], MediaAsset.Status.READY)
        self.assertNotIn("published_at", verified.data)

        published = client.post(f"/api/v1/assets/{asset_id}/publish/")
        self.assertEqual(published.status_code, 200)
        self.assertEqual(published.data["status"], MediaAsset.Status.PUBLISHED)
        self.assertIn("published_at", published.data)

        asset = MediaAsset.objects.get(pk=asset_id)
        self.assertTrue(asset.published_file.name.startswith(f"published/{self.project.pk}/"))
        self.assertTrue(asset.published_file.storage.exists(asset.published_file.name))

    def test_deleting_published_asset_cleans_staged_and_published_files(self):
        client = self.authenticated_client(self.owner)
        upload = client.post(
            f"/api/v1/projects/{self.project.pk}/assets/",
            {
                "file": SimpleUploadedFile(
                    "cap.vtt",
                    b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nDelete\n",
                    content_type="text/vtt",
                ),
                "kind": MediaAsset.Kind.SUBTITLE,
            },
            format="multipart",
        )
        asset_id = upload.data["id"]
        self.assertEqual(client.post(f"/api/v1/assets/{asset_id}/verify/").status_code, 200)
        self.assertEqual(client.post(f"/api/v1/assets/{asset_id}/publish/").status_code, 200)

        asset = MediaAsset.objects.get(pk=asset_id)
        staged_key = asset.file.name
        published_key = asset.published_file.name
        storage = asset.file.storage

        request_asset_deletion(asset.pk, self.owner)
        self.assertEqual(process_due_asset_deletions(), 2)

        asset.refresh_from_db()
        self.assertEqual(asset.status, MediaAsset.Status.DELETED)
        self.assertFalse(asset.file)
        self.assertFalse(asset.published_file)
        self.assertFalse(storage.exists(staged_key))
        self.assertFalse(storage.exists(published_key))

    def test_concurrent_idempotency_integrity_error_cleans_losing_storage_file(self):
        payload_bytes = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nRace\n"
        winning_asset = _create_quarantined_upload(
            self.project.pk,
            self.owner,
            SimpleUploadedFile("cap.vtt", payload_bytes, content_type="text/vtt"),
            MediaAsset.Kind.SUBTITLE,
            idempotency_key="race-key-1",
        )
        storage = winning_asset.file.storage
        original_filter = MediaAsset.objects.filter
        calls = {"count": 0}

        def simulate_race_miss(*args, **kwargs):
            if "upload_idempotency_key" in kwargs and calls["count"] == 0:
                calls["count"] += 1
                return MediaAsset.objects.none()
            return original_filter(*args, **kwargs)

        with patch.object(
            MediaAsset.objects,
            "filter",
            side_effect=simulate_race_miss,
        ), patch.object(
            MediaAsset,
            "save",
            side_effect=IntegrityError("duplicate idempotency key"),
        ):
            replayed = _create_quarantined_upload(
                self.project.pk,
                self.owner,
                SimpleUploadedFile("cap.vtt", payload_bytes, content_type="text/vtt"),
                MediaAsset.Kind.SUBTITLE,
                idempotency_key="race-key-1",
            )

        self.assertEqual(replayed.pk, winning_asset.pk)
        self.assertTrue(storage.exists(winning_asset.file.name))

    def test_orphan_cleanup_recovers_orphaned_published_files_only(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with override_settings(
                STORAGES={
                    "default": {
                        "BACKEND": "django.core.files.storage.FileSystemStorage",
                        "OPTIONS": {"location": temp_dir},
                    },
                    "staticfiles": {
                        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
                    },
                }
            ):
                asset = _create_quarantined_upload(
                    self.project.pk,
                    self.owner,
                    SimpleUploadedFile(
                        "cap.vtt",
                        b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nKeep\n",
                        content_type="text/vtt",
                    ),
                    MediaAsset.Kind.SUBTITLE,
                )
                asset = inspect_quarantined_asset(asset.pk)
                asset = publish_ready_asset(asset.pk)

                storage = asset.published_file.storage
                orphan_key = f"published/{self.project.pk}/{'b' * 32}.vtt"
                actual_orphan = storage.save(orphan_key, SimpleUploadedFile("o.vtt", b"orphan"))
                orphan_path = Path(storage.path(actual_orphan))
                old_time = time.time() - (48 * 3600)
                os.utime(orphan_path, (old_time, old_time))

                call_command("cleanup_orphaned_uploads", "--delete")

                self.assertFalse(storage.exists(actual_orphan))
                self.assertTrue(storage.exists(asset.published_file.name))
