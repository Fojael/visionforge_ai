from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, models, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from accounts.models import User
from inference.models import (
    AIModel,
    AIProvider,
    ComputeResource,
    ModelVersion,
    ProviderModel,
)
from projects.models import PromptRevision, Scene, Storyboard, VideoProject

from .models import (
    ComputeUsage,
    GenerationHistory,
    GenerationJob,
    JobEvent,
    PipelineJob,
)
from .services import (
    cancel_job,
    create_generation_job,
    retry_job,
    revoke_paid_usage_consent,
    transition_job_status,
)


class GenerationJobTests(TestCase):
    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user("jobs@example.com", "Password-123!")
        self.other_user = User.objects.create_user(
            "other-jobs@example.com",
            "Password-123!",
        )
        self.project = VideoProject.objects.create(
            owner=self.owner,
            title="Generation project",
            slug="generation-project",
        )
        self.prompt = PromptRevision.objects.create(
            project=self.project,
            revision=1,
            positive_text="A quiet forest",
            negative_text="Text overlay",
        )
        self.provider = AIProvider.objects.create(
            name="Local provider",
            slug="local-provider",
            adapter_key="mock",
            execution_mode=AIProvider.ExecutionMode.LOCAL,
            cost_policy=AIProvider.CostPolicy.NO_COST,
            is_active=True,
        )
        self.model = AIModel.objects.create(name="Mock video model", family="mock")
        self.model_version = ModelVersion.objects.create(
            model=self.model,
            version="1.0",
            license_name="Open model test license",
            supported_tasks=[
                "text_to_video",
                "image_to_video",
                "video_to_video",
                "animation",
            ],
        )
        self.deployment = ProviderModel.objects.create(
            provider=self.provider,
            model_version=self.model_version,
            external_model_id="mock-video-v1",
            is_enabled=True,
        )

    def create_job(self, **kwargs):
        return create_generation_job(
            project_id=self.project.pk,
            requester=self.owner,
            prompt_revision_id=self.prompt.pk,
            provider_model_id=self.deployment.pk,
            **kwargs,
        )

    def test_creation_preserves_prompt_and_provider_snapshots(self):
        job, details = self.create_job(
            settings_snapshot={"seed": 42, "duration_seconds": 4.0}
        )

        self.assertEqual(job.status, PipelineJob.Status.QUEUED)
        self.assertEqual(details.prompt_revision_id, self.prompt.pk)
        self.assertEqual(details.deployment_snapshot["provider"], "local-provider")
        self.assertEqual(details.deployment_snapshot["model_version"], "1.0")
        self.assertEqual(
            details.deployment_snapshot["cost_policy"],
            AIProvider.CostPolicy.NO_COST,
        )
        self.assertEqual(
            details.deployment_snapshot["supported_tasks"],
            self.model_version.supported_tasks,
        )
        self.assertEqual(
            GenerationHistory.objects.get(job=job).action,
            GenerationHistory.Action.REQUESTED,
        )

    def test_generation_mode_is_persisted_with_history(self):
        job, details = self.create_job(mode=GenerationJob.Mode.IMAGE_TO_VIDEO)

        self.assertEqual(details.mode, GenerationJob.Mode.IMAGE_TO_VIDEO)
        self.assertEqual(
            GenerationHistory.objects.get(job=job).snapshot["mode"],
            GenerationJob.Mode.IMAGE_TO_VIDEO,
        )

    def test_generation_mode_must_be_supported_by_the_model_version(self):
        with self.assertRaises(ValidationError):
            self.create_job(mode=GenerationJob.Mode.IMAGE_GENERATION)

    def test_generation_job_cannot_reference_another_projects_prompt(self):
        foreign_project = VideoProject.objects.create(
            owner=self.other_user,
            title="Foreign prompt project",
            slug="foreign-prompt-project",
        )
        foreign_prompt = PromptRevision.objects.create(
            project=foreign_project,
            revision=1,
            positive_text="Private prompt",
        )

        with self.assertRaises(ValidationError):
            create_generation_job(
                project_id=self.project.pk,
                requester=self.owner,
                prompt_revision_id=foreign_prompt.pk,
                provider_model_id=self.deployment.pk,
            )

    def test_non_owner_cannot_create_or_cancel_generation_jobs(self):
        with self.assertRaises(PermissionDenied):
            create_generation_job(
                project_id=self.project.pk,
                requester=self.other_user,
                prompt_revision_id=self.prompt.pk,
                provider_model_id=self.deployment.pk,
            )
        job, _ = self.create_job()
        with self.assertRaises(PermissionDenied):
            cancel_job(job.pk, self.other_user)

    def test_job_transitions_progress_retry_and_failure_history(self):
        job, _ = self.create_job()
        job.transition_to(PipelineJob.Status.VALIDATING)
        job.transition_to(PipelineJob.Status.RUNNING)
        job.update_progress(35, message="Frames generated")
        job.transition_to(PipelineJob.Status.RETRY_WAIT)
        job.transition_to(PipelineJob.Status.QUEUED)
        job.refresh_from_db()
        self.assertEqual(job.attempt_count, 1)

        job.transition_to(PipelineJob.Status.VALIDATING)
        job.transition_to(PipelineJob.Status.RUNNING)
        job.transition_to(
            PipelineJob.Status.FAILED,
            message="Temporary provider failure",
            error_code="provider_timeout",
        )
        retry = retry_job(job.pk, self.owner)

        self.assertEqual(retry.retry_of_id, job.pk)
        self.assertEqual(retry.status, PipelineJob.Status.QUEUED)
        self.assertEqual(retry.generation_details.prompt_revision_id, self.prompt.pk)
        self.assertEqual(
            GenerationHistory.objects.filter(
                action=GenerationHistory.Action.RETRIED
            ).count(),
            1,
        )
        self.assertGreaterEqual(
            JobEvent.objects.filter(job=job).count(),
            6,
        )

    def test_invalid_transitions_and_backward_progress_are_rejected(self):
        job, _ = self.create_job()
        with self.assertRaises(ValidationError):
            job.transition_to(PipelineJob.Status.SUCCEEDED)

        job.transition_to(PipelineJob.Status.VALIDATING)
        job.transition_to(PipelineJob.Status.RUNNING)
        job.update_progress(50)
        with self.assertRaises(ValidationError):
            job.update_progress(25)

    def test_configuration_is_locked_after_execution_starts(self):
        job, details = self.create_job()
        job.transition_to(PipelineJob.Status.VALIDATING)
        job.transition_to(PipelineJob.Status.RUNNING)
        revised_prompt = PromptRevision.objects.create(
            project=self.project,
            revision=2,
            positive_text="A different forest",
        )
        details.prompt_revision = revised_prompt

        with self.assertRaises(ValidationError):
            details.save()

    def test_paid_provider_requires_explicit_opt_in(self):
        provider = AIProvider.objects.create(
            name="Paid hosted provider",
            slug="paid-hosted-provider",
            adapter_key="mock-hosted",
            execution_mode=AIProvider.ExecutionMode.HOSTED,
            cost_policy=AIProvider.CostPolicy.PAID_OPT_IN,
            is_active=True,
        )
        deployment = ProviderModel.objects.create(
            provider=provider,
            model_version=self.model_version,
            external_model_id="paid-model-v1",
            is_enabled=True,
        )

        with self.assertRaises(ValidationError):
            create_generation_job(
                project_id=self.project.pk,
                requester=self.owner,
                prompt_revision_id=self.prompt.pk,
                provider_model_id=deployment.pk,
            )

        job, details = create_generation_job(
            project_id=self.project.pk,
            requester=self.owner,
            prompt_revision_id=self.prompt.pk,
            provider_model_id=deployment.pk,
            paid_usage_authorized=True,
        )
        self.assertIsNotNone(details.paid_usage_authorized_at)
        job.transition_to(PipelineJob.Status.VALIDATING)
        job.transition_to(PipelineJob.Status.RUNNING)
        job.transition_to(
            PipelineJob.Status.FAILED,
            message="Provider request failed",
            error_code="provider_failure",
        )
        with self.assertRaises(ValidationError):
            retry_job(job.pk, self.owner, paid_usage_authorized="false")
        with self.assertRaises(ValidationError):
            retry_job(job.pk, self.owner)

        retry = retry_job(job.pk, self.owner, paid_usage_authorized=True)
        self.assertIsNotNone(retry.generation_details.paid_usage_authorized_at)

    def test_logs_reject_secrets_and_usage_separates_estimates_from_actuals(self):
        job, _ = self.create_job()
        with self.assertRaises(ValidationError):
            JobEvent.objects.create(
                job=job,
                event_type="unsafe",
                details={"api_key": "do-not-store"},
            )
        event = JobEvent.objects.create(
            job=job,
            event_type="test",
            message="Safe status update",
        )
        with self.assertRaises(ValidationError):
            event.delete()
        history = GenerationHistory.objects.get(job=job)
        with self.assertRaises(ValidationError):
            history.delete()

        resource = ComputeResource.objects.create(
            owner=self.owner,
            name="Local GPU",
            resource_type=ComputeResource.ResourceType.GPU,
            hardware={"device_name": "test adapter", "vram_mb": 2048},
            memory_mb=2048,
        )
        usage = ComputeUsage.objects.create(
            job=job,
            resource=resource,
            estimated_compute_seconds=Decimal("12.5"),
            estimated_cost=Decimal("0"),
            currency="USD",
        )

        self.assertEqual(usage.estimated_compute_seconds, Decimal("12.500"))
        self.assertIsNone(usage.actual_compute_seconds)
        self.assertIsNone(usage.actual_cost)

    def test_usage_cannot_reference_another_users_private_resource(self):
        job, _ = self.create_job()
        resource = ComputeResource.objects.create(
            owner=self.other_user,
            name="Other user's GPU",
            resource_type=ComputeResource.ResourceType.GPU,
        )

        with self.assertRaises(ValidationError):
            ComputeUsage.objects.create(job=job, resource=resource)

    def test_retry_idempotency_and_concurrent_unique_constraint(self):
        job, _ = self.create_job()
        transition_job_status(job.pk, PipelineJob.Status.VALIDATING)
        transition_job_status(job.pk, PipelineJob.Status.RUNNING)
        transition_job_status(
            job.pk,
            PipelineJob.Status.FAILED,
            message="Simulated failure",
            error_code="sim_fail",
        )

        first_retry = retry_job(job.pk, self.owner, idempotency_key="retry-key-1")
        second_retry = retry_job(job.pk, self.owner, idempotency_key="retry-key-1")
        default_retry = retry_job(job.pk, self.owner)

        self.assertEqual(first_retry.pk, second_retry.pk)
        self.assertEqual(first_retry.pk, default_retry.pk)
        self.assertEqual(PipelineJob.objects.filter(retry_of=job).count(), 1)
        self.assertEqual(
            GenerationHistory.objects.filter(
                job=first_retry, action=GenerationHistory.Action.RETRIED
            ).count(),
            1,
        )

        with self.assertRaises(ValidationError):
            retry_job(job.pk, self.owner, idempotency_key="different-key")

        job.refresh_from_db()
        with self.assertRaises(ValidationError):
            PipelineJob.objects.create(
                project=self.project,
                requested_by=self.owner,
                retry_of=job,
                job_type=PipelineJob.Type.GENERATION,
                idempotency_key="bypass-retry",
            )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                duplicate = PipelineJob(
                    project=self.project,
                    requested_by=self.owner,
                    retry_of=job,
                    job_type=PipelineJob.Type.GENERATION,
                    idempotency_key="bypass-retry-db",
                )
                models.Model.save(duplicate, force_insert=True)

    def test_lifecycle_integrity_blocks_direct_writes_and_bulk_updates(self):
        job, _ = self.create_job()

        with self.assertRaises(ValidationError):
            PipelineJob.objects.create(
                project=self.project,
                requested_by=self.owner,
                job_type=PipelineJob.Type.GENERATION,
                status=PipelineJob.Status.RUNNING,
            )

        job.status = PipelineJob.Status.RUNNING
        with self.assertRaises(ValidationError):
            job.save()

        with self.assertRaises(ValidationError):
            PipelineJob.objects.filter(pk=job.pk).update(
                status=PipelineJob.Status.SUCCEEDED
            )

        with self.assertRaises(ValidationError):
            PipelineJob.objects.bulk_update([job], ["status"])

        job.refresh_from_db()
        transition_job_status(job.pk, PipelineJob.Status.VALIDATING)
        transition_job_status(job.pk, PipelineJob.Status.RUNNING)
        transition_job_status(job.pk, PipelineJob.Status.SUCCEEDED)

        with self.assertRaises(ValidationError):
            transition_job_status(job.pk, PipelineJob.Status.FAILED)

        self.assertEqual(
            JobEvent.objects.filter(job=job, event_type="status_changed").count(),
            3,
        )

    def test_dispatch_rechecks_paid_consent_and_deployment_pricing(self):
        free_job, _ = self.create_job()
        transition_job_status(free_job.pk, PipelineJob.Status.VALIDATING)
        allowed_event = JobEvent.objects.filter(
            job=free_job, event_type="status_changed"
        ).latest("created_at")
        self.assertEqual(allowed_event.details["policy_decision"], "allowed")

        # Pricing policy changes to PAID_OPT_IN after job creation without consent
        self.provider.execution_mode = AIProvider.ExecutionMode.HOSTED
        self.provider.cost_policy = AIProvider.CostPolicy.PAID_OPT_IN
        self.provider.save()

        with self.assertRaises(ValidationError):
            transition_job_status(free_job.pk, PipelineJob.Status.RUNNING)

        blocked_event = JobEvent.objects.filter(
            job=free_job, event_type="dispatch_blocked"
        ).latest("created_at")
        self.assertEqual(blocked_event.details["policy_decision"], "rejected")
        self.assertEqual(
            blocked_event.details["cost_policy"], AIProvider.CostPolicy.PAID_OPT_IN
        )

        # Paid job with consent, then consent revoked before dispatch
        paid_job, _ = self.create_job(paid_usage_authorized=True)
        revoke_paid_usage_consent(paid_job.pk, self.owner)
        with self.assertRaises(ValidationError):
            transition_job_status(paid_job.pk, PipelineJob.Status.VALIDATING)

        self.assertTrue(
            JobEvent.objects.filter(
                job=paid_job, event_type="paid_consent_revoked"
            ).exists()
        )
        self.assertTrue(
            JobEvent.objects.filter(
                job=paid_job, event_type="dispatch_blocked"
            ).exists()
        )

    def test_cross_project_bulk_updates_are_blocked_in_generation(self):
        job, details = self.create_job()
        foreign_project = VideoProject.objects.create(
            owner=self.other_user,
            title="Foreign gen project",
            slug="foreign-gen-project",
        )
        foreign_storyboard = Storyboard.objects.create(
            project=foreign_project,
            revision=1,
            title="Foreign storyboard",
        )
        foreign_scene = Scene.objects.create(
            storyboard=foreign_storyboard,
            position=0,
            title="Foreign scene",
        )

        with self.assertRaises(ValidationError):
            PipelineJob.objects.filter(pk=job.pk).update(project=foreign_project)

        with self.assertRaises(ValidationError):
            GenerationJob.objects.filter(pk=details.pk).update(scene=foreign_scene)


class LocalGenerationPipelineTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user("gen-pipe@example.com", "Password-123!")
        self.other_user = User.objects.create_user("other-pipe@example.com", "Password-123!")
        self.project = VideoProject.objects.create(
            owner=self.owner,
            title="Pipeline project",
            slug="pipeline-project",
        )
        self.storyboard = Storyboard.objects.create(
            project=self.project,
            revision=1,
            title="Pipeline storyboard",
        )
        self.scene = Scene.objects.create(
            storyboard=self.storyboard,
            position=0,
            title="Pipeline scene",
        )
        self.prompt = PromptRevision.objects.create(
            project=self.project,
            scene=self.scene,
            revision=1,
            positive_text="A serene mountain sunrise",
        )
        self.provider = AIProvider.objects.create(
            name="Local FFmpeg",
            slug="local-ffmpeg-pipe",
            adapter_key="local_ffmpeg",
            execution_mode=AIProvider.ExecutionMode.LOCAL,
            cost_policy=AIProvider.CostPolicy.NO_COST,
            is_active=True,
        )
        self.model = AIModel.objects.create(name="FFmpeg Preview", family="local")
        self.version = ModelVersion.objects.create(
            model=self.model,
            version="1.0",
            license_name="MIT",
            minimum_vram_mb=512,
            supported_tasks=["text_to_video"],
        )
        self.deployment = ProviderModel.objects.create(
            provider=self.provider,
            model_version=self.version,
            external_model_id="ffmpeg-preview",
            is_enabled=True,
        )

    def _auth_client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def test_submit_generation_job_idempotency_and_ownership(self):
        client = self._auth_client(self.owner)
        other_client = self._auth_client(self.other_user)
        path = f"/api/v1/projects/{self.project.pk}/generation-jobs/"
        payload = {
            "prompt_revision_id": str(self.prompt.pk),
            "mode": "text_to_video",
            "scene_id": str(self.scene.pk),
        }

        with patch("inference.adapters.shutil.which", return_value="ffmpeg"):
            first = client.post(path, payload, format="json", HTTP_IDEMPOTENCY_KEY="gen-1")
            replay = client.post(path, payload, format="json", HTTP_IDEMPOTENCY_KEY="gen-1")
            conflict = client.post(
                path,
                {**payload, "settings_snapshot": {"seed": 7}},
                format="json",
                HTTP_IDEMPOTENCY_KEY="gen-1",
            )
            forbidden = other_client.post(path, payload, format="json")

        self.assertEqual(first.status_code, 201)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(first.data["id"], replay.data["id"])
        self.assertEqual(conflict.status_code, 400)
        self.assertEqual(forbidden.status_code, 404)

    def test_fifo_claim_execution_durable_persistence_and_reconciliation(self):
        from generation.services import (
            claim_next_generation_job,
            execute_generation_job,
            reconcile_interrupted_jobs,
            submit_generation_job,
        )
        from inference.adapters import InferenceResult

        with patch("inference.adapters.shutil.which", return_value="ffmpeg"):
            job1, _, _ = submit_generation_job(
                project_id=self.project.pk,
                requester=self.owner,
                prompt_revision_id=self.prompt.pk,
            )
            job2, _, _ = submit_generation_job(
                project_id=self.project.pk,
                requester=self.owner,
                prompt_revision_id=self.prompt.pk,
            )
            claimed = claim_next_generation_job()
            self.assertEqual(claimed.pk, job1.pk)
            self.assertEqual(claimed.status, PipelineJob.Status.RUNNING)
            # Concurrency=1 prevents claiming job2 while job1 is running
            self.assertIsNone(claim_next_generation_job())

        fake_result = InferenceResult(
            file_bytes=b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nOut\n",
            filename="out.vtt",
            kind="subtitle",
            content_type="text/vtt",
        )
        with patch("inference.adapters.shutil.which", return_value="ffmpeg"), patch(
            "inference.adapters.LocalFFmpegPreviewAdapter.execute",
            return_value=fake_result,
        ):
            completed = execute_generation_job(job1.pk)

        self.assertEqual(completed.status, PipelineJob.Status.SUCCEEDED)
        self.assertEqual(completed.progress, 100)
        self.assertEqual(completed.generation_details.clips.count(), 1)
        clip = completed.generation_details.clips.first()
        self.assertEqual(clip.asset.status, "published")

        # Stale running job2 is reconciled to FAILED on worker restart
        claimed2 = claim_next_generation_job()
        self.assertEqual(claimed2.pk, job2.pk)
        PipelineJob.objects.filter(pk=job2.pk).update(
            updated_at=timezone.now() - timedelta(minutes=10)
        )
        self.assertEqual(reconcile_interrupted_jobs(stale_after_seconds=300), 1)
        job2.refresh_from_db()
        self.assertEqual(job2.status, PipelineJob.Status.FAILED)
        self.assertEqual(job2.error_code, "worker_interrupted")

    def test_cancellation_during_persistence_prevents_clip_and_completes_as_cancelled(self):
        from assets.models import AssetDeletionRequest
        from generation.services import (
            cancel_job,
            claim_next_generation_job,
            execute_generation_job,
            submit_generation_job,
        )
        from inference.adapters import InferenceResult

        with patch("inference.adapters.shutil.which", return_value="ffmpeg"):
            job, _, _ = submit_generation_job(
                project_id=self.project.pk,
                requester=self.owner,
                prompt_revision_id=self.prompt.pk,
            )
            claim_next_generation_job()

        fake_result = InferenceResult(
            file_bytes=b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nCancel\n",
            filename="cancel.vtt",
            kind="subtitle",
            content_type="text/vtt",
        )
        original_persist = __import__("assets.services", fromlist=["persist_generated_asset"]).persist_generated_asset

        def persist_and_cancel(*args, **kwargs):
            asset = original_persist(*args, **kwargs)
            cancel_job(job.pk, self.owner)
            return asset

        with patch("inference.adapters.shutil.which", return_value="ffmpeg"), patch(
            "inference.adapters.LocalFFmpegPreviewAdapter.execute",
            return_value=fake_result,
        ), patch("generation.services.persist_generated_asset", side_effect=persist_and_cancel):
            final_job = execute_generation_job(job.pk)

        self.assertEqual(final_job.status, PipelineJob.Status.CANCELLED)
        self.assertEqual(final_job.generation_details.clips.count(), 0)
        self.assertFalse(AssetDeletionRequest.objects.exists())

    def test_image_generation_persistence_failure_does_not_succeed(self):
        import struct
        import zlib

        from generation.services import (
            claim_next_generation_job,
            execute_generation_job,
            submit_generation_job,
        )
        from inference.adapters import InferenceResult

        def png_chunk(chunk_type, data):
            checksum = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
            return (
                struct.pack(">I", len(data))
                + chunk_type
                + data
                + struct.pack(">I", checksum)
            )

        width = height = 512
        png_bytes = (
            b"\x89PNG\r\n\x1a\n"
            + png_chunk(
                b"IHDR",
                struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0),
            )
            + png_chunk(b"IDAT", zlib.compress((b"\x00" + bytes(width)) * height))
            + png_chunk(b"IEND", b"")
        )

        self.model_version.supported_tasks = [
            *self.model_version.supported_tasks,
            "image_generation",
        ]
        self.model_version.save()
        self.provider.adapter_key = "local_stable_diffusion_cpp"
        self.provider.save()

        class FakeImageAdapter:
            def execute(self, **_kwargs):
                return InferenceResult(
                    file_bytes=png_bytes,
                    filename="generated.png",
                    kind="image",
                    content_type="image/png",
                    width=width,
                    height=height,
                )

        with patch(
            "generation.services.check_deployment_availability",
            return_value=(True, ""),
        ), patch(
            "generation.services.get_deployment_availability",
            return_value=(True, "", ""),
        ), patch(
            "generation.services.get_local_adapter",
            return_value=FakeImageAdapter(),
        ), patch(
            "generation.services.persist_generated_asset",
            side_effect=OSError("storage unavailable"),
        ) as persist_generated_asset:
            job, _, replayed = submit_generation_job(
                project_id=self.project.pk,
                requester=self.owner,
                prompt_revision_id=self.prompt.pk,
                provider_model_id=self.deployment.pk,
                mode=GenerationJob.Mode.IMAGE_GENERATION,
                settings_snapshot={"width": 512, "height": 512, "steps": 1},
                idempotency_key="image-gen-once",
            )
            replay, _, was_replayed = submit_generation_job(
                project_id=self.project.pk,
                requester=self.owner,
                prompt_revision_id=self.prompt.pk,
                provider_model_id=self.deployment.pk,
                mode=GenerationJob.Mode.IMAGE_GENERATION,
                settings_snapshot={"width": 512, "height": 512, "steps": 1},
                idempotency_key="image-gen-once",
            )
            self.assertFalse(replayed)
            self.assertTrue(was_replayed)
            self.assertEqual(replay.pk, job.pk)
            with self.assertRaises(ValidationError):
                submit_generation_job(
                    project_id=self.project.pk,
                    requester=self.owner,
                    prompt_revision_id=self.prompt.pk,
                    provider_model_id=self.deployment.pk,
                    mode=GenerationJob.Mode.IMAGE_GENERATION,
                    settings_snapshot={"width": 448, "height": 512, "steps": 1},
                    idempotency_key="image-gen-once",
                )
            claimed = claim_next_generation_job()
            self.assertEqual(claimed.pk, job.pk)
            completed = execute_generation_job(job.pk)

        self.assertEqual(completed.status, PipelineJob.Status.FAILED)
        self.assertEqual(completed.error_code, "output_persistence_failed")
        self.assertEqual(persist_generated_asset.call_count, 1)
        self.assertEqual(completed.generation_details.clips.count(), 0)

    def test_reconcile_completes_running_job_with_published_clip(self):
        from assets.models import GeneratedClip, MediaAsset
        from generation.services import (
            claim_next_generation_job,
            reconcile_interrupted_jobs,
            submit_generation_job,
        )

        with patch("inference.adapters.shutil.which", return_value="ffmpeg"):
            job, details, _ = submit_generation_job(
                project_id=self.project.pk,
                requester=self.owner,
                prompt_revision_id=self.prompt.pk,
            )
            claim_next_generation_job()

        asset = MediaAsset.objects.create(
            project=self.project,
            uploaded_by=self.owner,
            original_filename="done.mp4",
            kind=MediaAsset.Kind.VIDEO,
            origin=MediaAsset.Origin.GENERATED,
            status=MediaAsset.Status.QUARANTINED,
            size_bytes=128,
        )
        MediaAsset.objects.filter(pk=asset.pk).update(
            status=MediaAsset.Status.PUBLISHED,
            verified_mime_type="video/mp4",
            sha256="a" * 64,
            published_at=timezone.now(),
        )
        asset.refresh_from_db()
        GeneratedClip.objects.create(
            generation_job=details,
            scene=self.scene,
            asset=asset,
            take_number=1,
        )
        PipelineJob.objects.filter(pk=job.pk).update(
            updated_at=timezone.now() - timedelta(minutes=10)
        )
        self.assertEqual(reconcile_interrupted_jobs(stale_after_seconds=300), 1)
        job.refresh_from_db()
        self.assertEqual(job.status, PipelineJob.Status.SUCCEEDED)
        self.assertEqual(job.progress, 100)

    def test_reconcile_recovers_published_correlated_asset_without_clip(self):
        from assets.models import GeneratedClip, MediaAsset
        from generation.services import (
            claim_next_generation_job,
            reconcile_interrupted_jobs,
            submit_generation_job,
        )

        with patch("inference.adapters.shutil.which", return_value="ffmpeg"):
            job, details, _ = submit_generation_job(
                project_id=self.project.pk,
                requester=self.owner,
                prompt_revision_id=self.prompt.pk,
            )
            claim_next_generation_job()

        asset = MediaAsset.objects.create(
            project=self.project,
            uploaded_by=self.owner,
            original_filename="crash-recovered.mp4",
            kind=MediaAsset.Kind.VIDEO,
            origin=MediaAsset.Origin.GENERATED,
            status=MediaAsset.Status.QUARANTINED,
            size_bytes=256,
            upload_idempotency_key=f"gen:{details.pk}",
        )
        MediaAsset.objects.filter(pk=asset.pk).update(
            status=MediaAsset.Status.PUBLISHED,
            verified_mime_type="video/mp4",
            sha256="b" * 64,
            published_at=timezone.now(),
        )
        PipelineJob.objects.filter(pk=job.pk).update(
            updated_at=timezone.now() - timedelta(minutes=10)
        )

        self.assertEqual(reconcile_interrupted_jobs(stale_after_seconds=300), 1)
        job.refresh_from_db()
        self.assertEqual(job.status, PipelineJob.Status.SUCCEEDED)
        self.assertEqual(GeneratedClip.objects.filter(generation_job=details, asset=asset).count(), 1)

    def test_retry_recovers_quarantined_asset_from_failed_parent_without_rerunning_inference(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from assets.models import GeneratedClip, MediaAsset
        from assets.services import create_quarantined_upload
        from generation.services import (
            claim_next_generation_job,
            execute_generation_job,
            reconcile_interrupted_jobs,
            retry_job,
            submit_generation_job,
        )

        with patch("inference.adapters.shutil.which", return_value="ffmpeg"):
            job, details, _ = submit_generation_job(
                project_id=self.project.pk,
                requester=self.owner,
                prompt_revision_id=self.prompt.pk,
            )
            claim_next_generation_job()

        # Simulate crash leaving a QUARANTINED generated asset for the failed parent job
        asset = create_quarantined_upload(
            self.project.pk,
            self.owner,
            SimpleUploadedFile(
                "prepub.vtt",
                b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nRecovered\n",
                content_type="text/vtt",
            ),
            MediaAsset.Kind.SUBTITLE,
        )
        MediaAsset.objects.filter(pk=asset.pk).update(
            origin=MediaAsset.Origin.GENERATED,
            upload_idempotency_key=f"gen:{details.pk}",
        )
        # Simulate failure before recovery (e.g., transient error)
        transition_job_status(
            job.pk,
            PipelineJob.Status.FAILED,
            message="Transient failure",
            error_code="worker_interrupted",
        )

        with patch("inference.adapters.shutil.which", return_value="ffmpeg"):
            retried = retry_job(job.pk, self.owner)
            claim_next_generation_job()

        with patch("inference.adapters.shutil.which", return_value="ffmpeg"), patch(
            "inference.adapters.LocalFFmpegPreviewAdapter.execute",
            side_effect=AssertionError("Inference adapter must not re-run when correlated asset exists"),
        ):
            completed = execute_generation_job(retried.pk)

        self.assertEqual(completed.status, PipelineJob.Status.SUCCEEDED)
        asset.refresh_from_db()
        self.assertEqual(asset.status, MediaAsset.Status.PUBLISHED)
        self.assertEqual(GeneratedClip.objects.filter(generation_job=completed.generation_details, asset=asset).count(), 1)
