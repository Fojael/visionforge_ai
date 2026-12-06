from datetime import timedelta
import hashlib
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.storage import storages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone

from accounts.models import User
from common.testing import DatabaseTestCase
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
    attach_scene_asset,
    attach_subtitle_sidecar,
    create_quarantined_upload,
    inspect_quarantined_asset,
    process_asset_deletion,
    process_due_asset_deletions,
    purge_expired_project,
    request_asset_deletion,
)
from projects.services import soft_delete_project


IN_MEMORY_STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}


class MediaAssetTests(DatabaseTestCase):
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
        asset = create_quarantined_upload(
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
        asset = create_quarantined_upload(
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
        asset = create_quarantined_upload(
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
        asset = create_quarantined_upload(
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
        asset = create_quarantined_upload(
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
        asset = create_quarantined_upload(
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
        asset = create_quarantined_upload(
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
            create_quarantined_upload(
                self.project.pk,
                self.owner,
                upload,
                MediaAsset.Kind.IMAGE,
            )

        # Simulate failure during MediaAsset.save() so no untracked file remains
        active_project = VideoProject.objects.create(
            owner=self.owner,
            title="Active upload cleanup",
            slug="active-upload-cleanup",
        )
        storage = storages["default"]
        upload2 = SimpleUploadedFile("ref2.png", b"data", content_type="image/png")
        with patch.object(MediaAsset, "save", side_effect=RuntimeError("db failure")):
            with self.assertRaises(RuntimeError):
                create_quarantined_upload(
                    active_project.pk,
                    self.owner,
                    upload2,
                    MediaAsset.Kind.IMAGE,
                )
        _, files = storage.listdir(str(active_project.pk)) if storage.exists(str(active_project.pk)) else ([], [])
        self.assertEqual(files, [])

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
        asset = create_quarantined_upload(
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
