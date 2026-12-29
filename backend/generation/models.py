from contextlib import contextmanager
from contextvars import ContextVar

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone

from common.models import (
    BigIntEventModel,
    ProtectedWriteQuerySet,
    UUIDTimestampedModel,
    validate_json_object,
    validate_safe_log_details,
    validate_safe_log_message,
)
from inference.models import AIProvider, ProviderModel
from projects.models import PromptRevision, Scene, Storyboard
from projects.validators import validate_prompt_parameters, validate_render_settings


LIFECYCLE_FIELDS = frozenset(
    {
        "status",
        "progress",
        "started_at",
        "completed_at",
        "attempt_count",
        "error_code",
        "error_message",
    }
)
_LIFECYCLE_SERVICE_ACTIVE = ContextVar("_lifecycle_service_active", default=False)
_CONSENT_REVOCATION_ACTIVE = ContextVar("_consent_revocation_active", default=False)


@contextmanager
def _authorize_lifecycle_write():
    token = _LIFECYCLE_SERVICE_ACTIVE.set(True)
    try:
        yield
    finally:
        _LIFECYCLE_SERVICE_ACTIVE.reset(token)


@contextmanager
def _authorize_consent_revocation():
    token = _CONSENT_REVOCATION_ACTIVE.set(True)
    try:
        yield
    finally:
        _CONSENT_REVOCATION_ACTIVE.reset(token)


class PipelineJobQuerySet(ProtectedWriteQuerySet):
    protected_update_fields = LIFECYCLE_FIELDS | frozenset(
        {
            "project",
            "project_id",
            "requested_by",
            "requested_by_id",
            "retry_of",
            "retry_of_id",
            "job_type",
        }
    )
    protected_update_message = (
        "Job lifecycle and ownership fields cannot be modified via bulk update."
    )


class GenerationJobQuerySet(ProtectedWriteQuerySet):
    protected_update_fields = frozenset(
        {
            "pipeline_job",
            "pipeline_job_id",
            "scene",
            "scene_id",
            "prompt_revision",
            "prompt_revision_id",
            "provider_model",
            "provider_model_id",
            "settings_snapshot",
            "resolved_prompt",
            "deployment_snapshot",
            "paid_usage_authorized_at",
        }
    )
    protected_update_message = (
        "Generation job relationships and snapshots cannot be modified via bulk update."
    )


class RenderJobQuerySet(ProtectedWriteQuerySet):
    protected_update_fields = frozenset(
        {
            "pipeline_job",
            "pipeline_job_id",
            "storyboard",
            "storyboard_id",
            "settings_snapshot",
        }
    )
    protected_update_message = (
        "Render job relationships and snapshots cannot be modified via bulk update."
    )


class GenerationHistoryQuerySet(ProtectedWriteQuerySet):
    allow_bulk_delete = False
    protected_delete_message = "Generation history is append-only."

    def update(self, **kwargs):
        raise ValidationError("Generation history is append-only.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValidationError("Generation history is append-only.")


class ComputeUsageQuerySet(ProtectedWriteQuerySet):
    protected_update_fields = frozenset(
        {"job", "job_id", "resource", "resource_id"}
    )
    protected_update_message = (
        "Compute usage job and resource links cannot be modified via bulk update."
    )


class PipelineJob(UUIDTimestampedModel):
    objects = PipelineJobQuerySet.as_manager()
    class Type(models.TextChoices):
        GENERATION = "generation", "Generation"
        RENDER = "render", "Render"

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        VALIDATING = "validating", "Validating"
        RUNNING = "running", "Running"
        RETRY_WAIT = "retry_wait", "Waiting to retry"
        CANCEL_REQUESTED = "cancel_requested", "Cancellation requested"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    TERMINAL_STATUSES = {Status.SUCCEEDED, Status.FAILED, Status.CANCELLED}
    TRANSITIONS = {
        Status.QUEUED: {Status.VALIDATING, Status.CANCELLED},
        Status.VALIDATING: {
            Status.RUNNING,
            Status.RETRY_WAIT,
            Status.FAILED,
            Status.CANCELLED,
        },
        Status.RUNNING: {
            Status.RETRY_WAIT,
            Status.CANCEL_REQUESTED,
            Status.SUCCEEDED,
            Status.FAILED,
        },
        Status.RETRY_WAIT: {
            Status.QUEUED,
            Status.CANCELLED,
            Status.FAILED,
        },
        Status.CANCEL_REQUESTED: {
            Status.CANCELLED,
            Status.SUCCEEDED,
            Status.FAILED,
        },
        Status.SUCCEEDED: set(),
        Status.FAILED: set(),
        Status.CANCELLED: set(),
    }

    project = models.ForeignKey(
        "projects.VideoProject",
        on_delete=models.CASCADE,
        related_name="jobs",
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="pipeline_jobs",
    )
    retry_of = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="retries",
    )
    job_type = models.CharField(max_length=16, choices=Type.choices)
    status = models.CharField(
        max_length=24,
        choices=Status.choices,
        default=Status.QUEUED,
    )
    progress = models.PositiveSmallIntegerField(default=0)
    idempotency_key = models.CharField(max_length=100, null=True, blank=True)
    attempt_count = models.PositiveSmallIntegerField(default=0)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    error_code = models.CharField(max_length=80, blank=True)
    error_message = models.CharField(max_length=500, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(progress__gte=0, progress__lte=100),
                name="pipeline_job_progress_range_ck",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        status__in=["succeeded", "failed", "cancelled"],
                        completed_at__isnull=False,
                    )
                    | (
                        ~Q(status__in=["succeeded", "failed", "cancelled"])
                        & Q(completed_at__isnull=True)
                    )
                ),
                name="pipeline_job_completion_state_ck",
            ),
            models.UniqueConstraint(
                fields=["project", "idempotency_key"],
                condition=Q(idempotency_key__isnull=False),
                name="pipeline_project_idempotency_uniq",
            ),
            models.UniqueConstraint(
                fields=["retry_of"],
                condition=Q(retry_of__isnull=False),
                name="pipeline_retry_of_uniq",
            ),
            models.CheckConstraint(
                condition=Q(status__in=["queued", "validating", "running", "retry_wait", "cancel_requested", "succeeded", "failed", "cancelled"]),
                name="pipeline_job_status_valid_ck",
            ),
            models.CheckConstraint(
                condition=Q(job_type__in=["generation", "render"]),
                name="pipeline_job_type_valid_ck",
            ),
            models.CheckConstraint(
                condition=~Q(status="running") | Q(started_at__isnull=False),
                name="pipeline_job_running_started_ck",
            ),
            models.CheckConstraint(
                condition=~Q(status="succeeded") | Q(progress=100),
                name="pipeline_job_succeeded_progress_ck",
            ),
        ]
        indexes = [
            models.Index(
                fields=["status", "created_at"],
                name="pipeline_status_created_idx",
            ),
            models.Index(
                fields=["project", "-created_at"],
                name="pipeline_project_created_idx",
            ),
            models.Index(
                fields=["requested_by", "-created_at"],
                name="pipeline_user_created_idx",
            ),
            models.Index(fields=["retry_of"], name="pipeline_retry_of_idx"),
        ]

    def clean(self):
        if self.requested_by_id and self.project_id:
            if self.requested_by_id != self.project.owner_id:
                raise ValidationError(
                    {"requested_by": "The requester must own this project."}
                )
        if self.retry_of_id:
            if self.retry_of.project_id != self.project_id:
                raise ValidationError(
                    {"retry_of": "A retry must belong to the same project."}
                )
            if self.retry_of.job_type != self.job_type:
                raise ValidationError(
                    {"retry_of": "A retry must use the same job type."}
                )
            if self.retry_of.status != self.Status.FAILED:
                raise ValidationError(
                    {"retry_of": "Only failed jobs can be retried."}
                )
        if self.error_message:
            validate_safe_log_message(self.error_message, "error_message")

    def save(self, *args, **kwargs):
        if not _LIFECYCLE_SERVICE_ACTIVE.get():
            if self._state.adding or not type(self).objects.filter(pk=self.pk).exists():
                if (
                    self.status != self.Status.QUEUED
                    or self.progress != 0
                    or self.started_at is not None
                    or self.completed_at is not None
                    or self.attempt_count != 0
                ):
                    raise ValidationError(
                        "New jobs must start in the queued state with zero progress."
                    )
            else:
                current = type(self).objects.only(*LIFECYCLE_FIELDS).get(pk=self.pk)
                if any(
                    getattr(current, field) != getattr(self, field)
                    for field in LIFECYCLE_FIELDS
                ):
                    raise ValidationError(
                        "Job lifecycle fields can only be modified through the job lifecycle service."
                    )
        return super().save(*args, **kwargs)

    def transition_to(self, new_status, *, message="", error_code=""):
        from .services import transition_job_status

        updated = transition_job_status(
            self.pk,
            new_status,
            message=message,
            error_code=error_code,
        )
        self.refresh_from_db()
        return updated

    def update_progress(self, progress, *, message=""):
        from .services import update_job_progress

        updated = update_job_progress(self.pk, progress, message=message)
        self.refresh_from_db()
        return updated

    def retry(self, requester, *, paid_usage_authorized=False, idempotency_key=None):
        from .services import retry_job

        return retry_job(
            self.pk,
            requester,
            paid_usage_authorized=paid_usage_authorized,
            idempotency_key=idempotency_key,
        )


class GenerationJob(UUIDTimestampedModel):
    objects = GenerationJobQuerySet.as_manager()

    class Mode(models.TextChoices):
        TEXT_TO_VIDEO = "text_to_video", "Text to video"
        IMAGE_TO_VIDEO = "image_to_video", "Image to video"
        VIDEO_TO_VIDEO = "video_to_video", "Video to video"
        ANIMATION = "animation", "Animation"
        IMAGE_GENERATION = "image_generation", "Image generation"
        TEXT_TO_AUDIO = "text_to_audio", "Text to audio"

    pipeline_job = models.OneToOneField(
        PipelineJob,
        on_delete=models.CASCADE,
        related_name="generation_details",
    )
    mode = models.CharField(
        max_length=20,
        choices=Mode.choices,
        default=Mode.TEXT_TO_VIDEO,
    )
    scene = models.ForeignKey(
        Scene,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="generation_jobs",
    )
    prompt_revision = models.ForeignKey(
        PromptRevision,
        on_delete=models.PROTECT,
        related_name="generation_jobs",
    )
    provider_model = models.ForeignKey(
        ProviderModel,
        on_delete=models.PROTECT,
        related_name="generation_jobs",
    )
    settings_snapshot = models.JSONField(default=dict, blank=True)
    settings_schema_version = models.PositiveSmallIntegerField(default=1)
    resolved_prompt = models.TextField(blank=True, default="")
    deployment_snapshot = models.JSONField(default=dict)
    deployment_schema_version = models.PositiveSmallIntegerField(default=1)
    paid_usage_authorized_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["provider_model", "created_at"],
                name="generation_model_created_idx",
            ),
            models.Index(
                fields=["scene", "created_at"],
                name="generation_scene_created_idx",
            ),
        ]

    def clean(self):
        if self.pipeline_job_id and self.pipeline_job.job_type != PipelineJob.Type.GENERATION:
            raise ValidationError(
                {"pipeline_job": "Generation details require a generation job."}
            )
        if self.scene_id and self.pipeline_job_id:
            scene_project_id = self.scene.storyboard.project_id
            if scene_project_id != self.pipeline_job.project_id:
                raise ValidationError(
                    {"scene": "The scene must belong to the job's project."}
                )
        if (
            self.prompt_revision_id
            and self.pipeline_job_id
            and self.prompt_revision.project_id != self.pipeline_job.project_id
        ):
            raise ValidationError(
                {"prompt_revision": "The prompt must belong to the job's project."}
            )
        if (
            self.scene_id
            and self.prompt_revision_id
            and self.prompt_revision.scene_id
            and self.prompt_revision.scene_id != self.scene_id
        ):
            raise ValidationError(
                {"scene": "The prompt revision belongs to a different scene."}
            )
        if self.provider_model_id:
            provider = self.provider_model.provider
            supported_tasks = self.provider_model.model_version.supported_tasks
            required_tasks = {
                self.Mode.TEXT_TO_VIDEO: {"text_to_video"},
                self.Mode.IMAGE_TO_VIDEO: {"image_to_video"},
                self.Mode.VIDEO_TO_VIDEO: {"video_to_video"},
                self.Mode.ANIMATION: {"animation"},
                self.Mode.IMAGE_GENERATION: {"image_generation"},
                self.Mode.TEXT_TO_AUDIO: {"audio_generation", "narration"},
            }.get(self.mode)
            if required_tasks is None or not required_tasks.intersection(
                supported_tasks
            ):
                raise ValidationError(
                    {
                        "mode": (
                            "The selected model version does not declare support "
                            "for this generation mode."
                        )
                    }
                )
            if (
                not self.provider_model.is_enabled
                or not self.provider_model.model_version.is_active
                or not provider.permits_execution(
                    paid_usage_authorized=(
                        self.paid_usage_authorized_at is not None
                        or _CONSENT_REVOCATION_ACTIVE.get()
                    )
                )
            ):
                raise ValidationError(
                    {
                        "provider_model": (
                            "Provider deployment is unavailable or requires explicit "
                            "paid-use consent."
                        )
                    }
                )
            if (
                provider.cost_policy == AIProvider.CostPolicy.PAID_OPT_IN
                and not self.paid_usage_authorized_at
                and not _CONSENT_REVOCATION_ACTIVE.get()
            ):
                raise ValidationError(
                    {
                        "paid_usage_authorized_at": (
                            "Explicit paid-usage consent is required."
                        )
                    }
                )
        validate_prompt_parameters(
            self.settings_snapshot,
            self.settings_schema_version,
        )
        validate_json_object(self.deployment_snapshot, "deployment_snapshot")
        if self.deployment_schema_version != 1:
            raise ValidationError(
                {"deployment_schema_version": "Unsupported deployment snapshot schema."}
            )

    @transaction.atomic
    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            current = type(self).objects.get(pk=self.pk)
            job = PipelineJob.objects.select_for_update().get(
                pk=current.pipeline_job_id
            )
            current = type(self).objects.get(pk=self.pk)
            if job.started_at is not None:
                locked_fields = (
                    "scene_id",
                    "mode",
                    "prompt_revision_id",
                    "provider_model_id",
                    "settings_snapshot",
                    "resolved_prompt",
                    "deployment_snapshot",
                    "paid_usage_authorized_at",
                )
                if any(getattr(current, field) != getattr(self, field) for field in locked_fields):
                    raise ValidationError(
                        "Generation configuration cannot change after execution starts."
                    )
        if self.provider_model_id and not self.deployment_snapshot:
            self.deployment_snapshot = build_deployment_snapshot(
                self.provider_model
            )
        return super().save(*args, **kwargs)


class RenderJob(UUIDTimestampedModel):
    objects = RenderJobQuerySet.as_manager()

    pipeline_job = models.OneToOneField(
        PipelineJob,
        on_delete=models.CASCADE,
        related_name="render_details",
    )
    storyboard = models.ForeignKey(
        Storyboard,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="render_jobs",
    )
    settings_snapshot = models.JSONField(default=dict, blank=True)
    settings_schema_version = models.PositiveSmallIntegerField(default=1)

    class Meta:
        indexes = [
            models.Index(
                fields=["storyboard", "created_at"],
                name="render_storyboard_created_idx",
            ),
        ]

    def clean(self):
        if self.pipeline_job_id and self.pipeline_job.job_type != PipelineJob.Type.RENDER:
            raise ValidationError(
                {"pipeline_job": "Render details require a render job."}
            )
        if (
            self.storyboard_id
            and self.pipeline_job_id
            and self.storyboard.project_id != self.pipeline_job.project_id
        ):
            raise ValidationError(
                {"storyboard": "The storyboard must belong to the job's project."}
            )
        validate_render_settings(
            self.settings_snapshot,
            self.settings_schema_version,
        )

    @transaction.atomic
    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            current = type(self).objects.get(pk=self.pk)
            job = PipelineJob.objects.select_for_update().get(
                pk=current.pipeline_job_id
            )
            current = type(self).objects.get(pk=self.pk)
            if job.started_at is not None and (
                    current.storyboard_id != self.storyboard_id
                    or current.settings_snapshot != self.settings_snapshot
                ):
                raise ValidationError(
                    "Render configuration cannot change after execution starts."
                )
        return super().save(*args, **kwargs)


class JobEvent(BigIntEventModel):
    class Level(models.TextChoices):
        INFO = "info", "Info"
        WARNING = "warning", "Warning"
        ERROR = "error", "Error"

    job = models.ForeignKey(
        PipelineJob,
        on_delete=models.CASCADE,
        related_name="events",
    )
    event_type = models.CharField(max_length=40)
    level = models.CharField(max_length=12, choices=Level.choices, default=Level.INFO)
    progress = models.PositiveSmallIntegerField(null=True, blank=True)
    message = models.CharField(max_length=1000, blank=True)
    details = models.JSONField(default=dict, blank=True)
    details_schema_version = models.PositiveSmallIntegerField(default=1)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(progress__isnull=True)
                | Q(progress__gte=0, progress__lte=100),
                name="job_event_progress_range_ck",
            ),
        ]
        indexes = [
            models.Index(
                fields=["job", "created_at"],
                name="job_event_created_idx",
            ),
            models.Index(
                fields=["level", "created_at"],
                name="job_event_level_created_idx",
            ),
        ]

    def clean(self):
        validate_safe_log_details(self.details, "details")
        if self.details_schema_version != 1:
            raise ValidationError(
                {"details_schema_version": "Unsupported event schema version."}
            )
        validate_safe_log_message(self.message)

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Job events are append-only.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Job events are append-only.")


class GenerationHistory(UUIDTimestampedModel):
    objects = GenerationHistoryQuerySet.as_manager()

    class Action(models.TextChoices):
        REQUESTED = "requested", "Requested"
        RETRIED = "retried", "Retried"
        CANCELLED = "cancelled", "Cancelled"
        COMPLETED = "completed", "Completed"
        OUTPUT_SELECTED = "output_selected", "Output selected"
        PROMPT_REVISED = "prompt_revised", "Prompt revised"

    project = models.ForeignKey(
        "projects.VideoProject",
        on_delete=models.CASCADE,
        related_name="generation_history",
    )
    job = models.ForeignKey(
        PipelineJob,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="history_entries",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="generation_history",
    )
    action = models.CharField(max_length=24, choices=Action.choices)
    snapshot = models.JSONField(default=dict, blank=True)
    snapshot_schema_version = models.PositiveSmallIntegerField(default=1)

    class Meta:
        indexes = [
            models.Index(
                fields=["project", "-created_at"],
                name="history_project_created_idx",
            ),
            models.Index(
                fields=["actor", "-created_at"],
                name="history_actor_created_idx",
            ),
        ]

    def clean(self):
        if self.job_id and self.job.project_id != self.project_id:
            raise ValidationError({"job": "The job must belong to this project."})
        if self.actor_id and self.actor_id != self.project.owner_id:
            raise ValidationError({"actor": "The actor must own this project."})
        validate_json_object(self.snapshot, "snapshot")
        if self.snapshot_schema_version != 1:
            raise ValidationError(
                {"snapshot_schema_version": "Unsupported history schema version."}
            )

    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            raise ValidationError("Generation history is append-only.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Generation history is append-only.")


class ComputeUsage(UUIDTimestampedModel):
    objects = ComputeUsageQuerySet.as_manager()

    job = models.ForeignKey(
        PipelineJob,
        on_delete=models.CASCADE,
        related_name="compute_usage",
    )
    resource = models.ForeignKey(
        "inference.ComputeResource",
        on_delete=models.PROTECT,
        related_name="usage_records",
    )
    estimated_compute_seconds = models.DecimalField(
        max_digits=12,
        decimal_places=3,
        null=True,
        blank=True,
    )
    actual_compute_seconds = models.DecimalField(
        max_digits=12,
        decimal_places=3,
        null=True,
        blank=True,
    )
    estimated_cost = models.DecimalField(
        max_digits=12,
        decimal_places=6,
        null=True,
        blank=True,
    )
    actual_cost = models.DecimalField(
        max_digits=12,
        decimal_places=6,
        null=True,
        blank=True,
    )
    currency = models.CharField(max_length=3, blank=True)
    estimated_units = models.JSONField(default=dict, blank=True)
    actual_units = models.JSONField(default=dict, blank=True)
    provider_request_id = models.CharField(max_length=180, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(estimated_compute_seconds__isnull=True)
                    | Q(estimated_compute_seconds__gte=0)
                ),
                name="usage_estimated_seconds_nonnegative_ck",
            ),
            models.CheckConstraint(
                condition=(
                    Q(actual_compute_seconds__isnull=True)
                    | Q(actual_compute_seconds__gte=0)
                ),
                name="usage_actual_seconds_nonnegative_ck",
            ),
            models.CheckConstraint(
                condition=Q(estimated_cost__isnull=True) | Q(estimated_cost__gte=0),
                name="usage_estimated_cost_nonnegative_ck",
            ),
            models.CheckConstraint(
                condition=Q(actual_cost__isnull=True) | Q(actual_cost__gte=0),
                name="usage_actual_cost_nonnegative_ck",
            ),
        ]
        indexes = [
            models.Index(
                fields=["job", "created_at"],
                name="usage_job_created_idx",
            ),
            models.Index(
                fields=["resource", "created_at"],
                name="usage_resource_created_idx",
            ),
        ]

    def clean(self):
        validate_json_object(self.estimated_units, "estimated_units")
        validate_json_object(self.actual_units, "actual_units")
        if (self.estimated_cost is not None or self.actual_cost is not None) and not self.currency:
            raise ValidationError(
                {"currency": "Currency is required when a cost is recorded."}
            )
        if self.currency and (
            len(self.currency) != 3 or not self.currency.isalpha()
        ):
            raise ValidationError({"currency": "Use a three-letter currency code."})
        if self.job_id and self.resource_id:
            if self.resource.owner_id and self.resource.owner_id != self.job.project.owner_id:
                raise ValidationError(
                    {"resource": "The resource belongs to another project owner."}
                )


def build_deployment_snapshot(provider_model):
    provider = provider_model.provider
    version = provider_model.model_version
    return {
        "provider_id": str(provider.pk),
        "provider": provider.slug,
        "adapter_key": provider.adapter_key,
        "execution_mode": provider.execution_mode,
        "cost_policy": provider.cost_policy,
        "endpoint_url": provider.endpoint_url,
        "terms_url": provider.terms_url,
        "free_quota": provider.free_quota,
        "free_quota_schema_version": provider.free_quota_schema_version,
        "last_terms_verified_at": (
            provider.last_terms_verified_at.isoformat()
            if provider.last_terms_verified_at
            else None
        ),
        "deployment_id": str(provider_model.pk),
        "deployment_limits": provider_model.limits,
        "deployment_limits_schema_version": provider_model.limits_schema_version,
        "model": version.model.name,
        "model_version": version.version,
        "license": version.license_name,
        "license_url": version.license_url,
        "model_card_url": version.model_card_url,
        "checksum_sha256": version.checksum_sha256,
        "supported_tasks": version.supported_tasks,
        "external_model_id": provider_model.external_model_id,
    }
