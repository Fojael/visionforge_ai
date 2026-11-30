from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, models, transaction
from django.utils import timezone

from accounts.models import User
from common.testing import DatabaseTestCase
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


class GenerationJobTests(DatabaseTestCase):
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
