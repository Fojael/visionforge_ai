import math

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone

from common.models import ProtectedWriteQuerySet, UUIDTimestampedModel
from .validators import (
    validate_project_settings,
    validate_prompt_parameters,
    validate_scene_settings,
)


class VideoProjectQuerySet(ProtectedWriteQuerySet):
    protected_update_fields = frozenset({"owner", "owner_id"})
    protected_update_message = "Project ownership cannot be changed via bulk update."

    def update(self, **kwargs):
        if "deleted_at" in kwargs or "retention_until" in kwargs:
            deleted_at = kwargs.get("deleted_at")
            retention_until = kwargs.get("retention_until")
            if "deleted_at" in kwargs and "retention_until" in kwargs:
                if (deleted_at is None) != (retention_until is None):
                    raise ValidationError(
                        "deleted_at and retention_until must both be set or both be null."
                    )
                if deleted_at is not None and retention_until < deleted_at:
                    raise ValidationError(
                        {"retention_until": "retention_until must be on or after deleted_at."}
                    )
        return super().update(**kwargs)

    def delete(self, allow_purge=False):
        if not allow_purge:
            raise ValidationError(
                "Projects must be soft-deleted and purged after retention."
            )
        now = timezone.now()
        if self.filter(
            Q(deleted_at__isnull=True)
            | Q(retention_until__isnull=True)
            | Q(retention_until__gt=now)
        ).exists():
            raise ValidationError("Project retention has not expired.")
        return super().delete()


class StoryboardQuerySet(ProtectedWriteQuerySet):
    protected_update_fields = frozenset(
        {"project", "project_id", "created_by", "created_by_id"}
    )
    protected_update_message = (
        "Storyboard ownership and project links cannot be changed via bulk update."
    )


class StoryboardVersionQuerySet(ProtectedWriteQuerySet):
    allow_bulk_delete = False
    protected_delete_message = "Storyboard versions are immutable."

    def update(self, **kwargs):
        raise ValidationError("Storyboard versions are immutable.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValidationError("Storyboard versions are immutable.")


class SceneQuerySet(ProtectedWriteQuerySet):
    protected_update_fields = frozenset({"storyboard", "storyboard_id"})
    protected_update_message = (
        "Scene storyboard links cannot be changed via bulk update."
    )


class PromptRevisionQuerySet(ProtectedWriteQuerySet):
    allow_bulk_delete = False
    protected_delete_message = "Prompt revisions are immutable and cannot be deleted."

    def update(self, **kwargs):
        raise ValidationError("Prompt revisions are immutable; create a new revision.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValidationError("Prompt revisions are immutable; create a new revision.")


class VideoProject(UUIDTimestampedModel):
    objects = VideoProjectQuerySet.as_manager()
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        ACTIVE = "active", "Active"
        ARCHIVED = "archived", "Archived"

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="video_projects",
    )
    title = models.CharField(max_length=160)
    slug = models.SlugField(max_length=180)
    description = models.TextField(blank=True)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.DRAFT,
    )
    settings = models.JSONField(default=dict, blank=True)
    settings_schema_version = models.PositiveSmallIntegerField(default=1)
    deleted_at = models.DateTimeField(null=True, blank=True)
    retention_until = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["owner", "slug"],
                name="project_owner_slug_uniq",
            ),
            models.CheckConstraint(
                condition=(
                    Q(deleted_at__isnull=True, retention_until__isnull=True)
                    | Q(
                        deleted_at__isnull=False,
                        retention_until__isnull=False,
                    )
                ),
                name="project_retention_pair_ck",
            ),
            models.CheckConstraint(
                condition=(
                    Q(retention_until__isnull=True)
                    | Q(retention_until__gte=models.F("deleted_at"))
                ),
                name="project_retention_after_delete_ck",
            ),
        ]
        indexes = [
            models.Index(
                fields=["owner", "-updated_at"],
                name="project_owner_updated_idx",
            ),
            models.Index(
                fields=["status", "updated_at"],
                name="project_status_updated_idx",
            ),
        ]

    def clean(self):
        if (self.deleted_at is None) != (self.retention_until is None):
            raise ValidationError(
                "deleted_at and retention_until must both be set or both be null."
            )
        if self.deleted_at is not None and self.retention_until < self.deleted_at:
            raise ValidationError(
                {"retention_until": "retention_until must be on or after deleted_at."}
            )
        validate_project_settings(self.settings, self.settings_schema_version)

    def delete(self, *args, **kwargs):
        allow_purge = kwargs.pop("allow_purge", False)
        if not allow_purge:
            raise ValidationError(
                "Projects must be soft-deleted and purged after retention."
            )
        if (
            self.deleted_at is None
            or self.retention_until is None
            or self.retention_until > timezone.now()
        ):
            raise ValidationError("Project retention has not expired.")
        return super().delete(*args, **kwargs)


class Storyboard(UUIDTimestampedModel):
    objects = StoryboardQuerySet.as_manager()

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        APPROVED = "approved", "Approved"
        ARCHIVED = "archived", "Archived"

    class GenerationStatus(models.TextChoices):
        IDLE = "idle", "Idle"
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        COMPLETE = "complete", "Complete"
        FAILED = "failed", "Failed"

    project = models.ForeignKey(
        VideoProject,
        on_delete=models.CASCADE,
        related_name="storyboards",
    )
    revision = models.PositiveIntegerField()
    title = models.CharField(max_length=160)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.DRAFT,
    )
    is_current = models.BooleanField(default=False)
    version = models.PositiveIntegerField(default=1)
    story_text = models.TextField(blank=True)
    requested_duration_seconds = models.FloatField(null=True, blank=True)
    source_reference = models.JSONField(default=dict, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    idempotency_key = models.CharField(max_length=128, null=True, blank=True)
    request_fingerprint = models.CharField(max_length=64, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    generation_status = models.CharField(
        max_length=16,
        choices=GenerationStatus.choices,
        default=GenerationStatus.IDLE,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_storyboards",
    )
    generation_snapshot = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["project", "revision"],
                name="storyboard_project_revision_uniq",
            ),
            models.UniqueConstraint(
                fields=["project"],
                condition=Q(is_current=True),
                name="storyboard_current_project_uniq",
            ),
            models.UniqueConstraint(
                fields=["project", "idempotency_key"],
                condition=Q(idempotency_key__isnull=False),
                name="storyboard_project_idempotency_uniq",
            ),
            models.CheckConstraint(
                condition=Q(version__gt=0),
                name="storyboard_version_positive_ck",
            ),
        ]
        indexes = [
            models.Index(
                fields=["project", "status"],
                name="storyboard_project_status_idx",
            ),
        ]

    def clean(self):
        from common.models import validate_json_object

        if self.created_by_id and self.project_id:
            if self.created_by_id != self.project.owner_id:
                raise ValidationError(
                    {"created_by": "The creator must own this project."}
                )
        validate_json_object(self.generation_snapshot, "generation_snapshot")
        validate_json_object(self.source_reference, "source_reference")
        validate_json_object(self.metadata, "metadata")
        if self.requested_duration_seconds is not None and (
            not isinstance(self.requested_duration_seconds, (int, float))
            or isinstance(self.requested_duration_seconds, bool)
            or not math.isfinite(self.requested_duration_seconds)
            or self.requested_duration_seconds <= 0
        ):
            raise ValidationError(
                {"requested_duration_seconds": "Must be a positive number."}
            )


class StoryboardVersion(UUIDTimestampedModel):
    objects = StoryboardVersionQuerySet.as_manager()

    storyboard = models.ForeignKey(
        Storyboard,
        on_delete=models.CASCADE,
        related_name="versions",
    )
    version = models.PositiveIntegerField()
    snapshot = models.JSONField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="storyboard_versions",
    )

    class Meta:
        ordering = ["version"]
        constraints = [
            models.UniqueConstraint(
                fields=["storyboard", "version"],
                name="storyboard_version_number_uniq",
            ),
            models.CheckConstraint(
                condition=Q(version__gt=0),
                name="storyboard_version_number_positive_ck",
            ),
        ]
        indexes = [
            models.Index(
                fields=["storyboard", "-version"],
                name="storyboard_version_latest_idx",
            ),
        ]

    def clean(self):
        validate_json_object(self.snapshot, "snapshot")

    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            raise ValidationError("Storyboard versions are immutable.")
        return super().save(*args, **kwargs)


class Scene(UUIDTimestampedModel):
    objects = SceneQuerySet.as_manager()

    class ApprovalStatus(models.TextChoices):
        DRAFT = "draft", "Draft"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    class GenerationStatus(models.TextChoices):
        IDLE = "idle", "Idle"
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        COMPLETE = "complete", "Complete"
        FAILED = "failed", "Failed"

    storyboard = models.ForeignKey(
        Storyboard,
        on_delete=models.CASCADE,
        related_name="scenes",
    )
    position = models.PositiveIntegerField()
    title = models.CharField(max_length=160)
    original_excerpt = models.TextField(blank=True)
    visual_description = models.TextField(blank=True)
    scene_description = models.TextField(blank=True)
    image_prompt = models.TextField(blank=True)
    narration_text = models.TextField(blank=True)
    planned_duration_ms = models.PositiveBigIntegerField(default=8000)
    approval_status = models.CharField(
        max_length=16,
        choices=ApprovalStatus.choices,
        default=ApprovalStatus.DRAFT,
    )
    generation_status = models.CharField(
        max_length=16,
        choices=GenerationStatus.choices,
        default=GenerationStatus.IDLE,
    )
    image_asset = models.ForeignKey(
        "assets.MediaAsset",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="storyboard_scenes",
    )
    settings = models.JSONField(default=dict, blank=True)
    settings_schema_version = models.PositiveSmallIntegerField(default=1)

    class Meta:
        ordering = ["position", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["storyboard", "position"],
                name="scene_storyboard_position_uniq",
            ),
            models.CheckConstraint(
                condition=Q(planned_duration_ms__gt=0),
                name="scene_duration_positive_ck",
            ),
        ]
        indexes = [
            models.Index(
                fields=["storyboard", "position"],
                name="scene_storyboard_order_idx",
            ),
        ]

    def clean(self):
        validate_scene_settings(self.settings, self.settings_schema_version)
        if self.image_asset_id and self.storyboard_id:
            if self.image_asset.project_id != self.storyboard.project_id:
                raise ValidationError(
                    {"image_asset": "The asset must belong to this project."}
                )


class CharacterReference(UUIDTimestampedModel):
    storyboard = models.ForeignKey(
        Storyboard,
        on_delete=models.CASCADE,
        related_name="character_references",
    )
    character_id = models.CharField(max_length=80)
    name = models.CharField(max_length=160)
    aliases = models.JSONField(default=list, blank=True)
    description = models.TextField(blank=True)
    description_evidence = models.JSONField(default=list, blank=True)
    relationships = models.JSONField(default=list, blank=True)
    reference_asset = models.ForeignKey(
        "assets.MediaAsset",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="character_references",
    )
    approval_status = models.CharField(
        max_length=16,
        choices=Scene.ApprovalStatus.choices,
        default=Scene.ApprovalStatus.DRAFT,
    )

    class Meta:
        ordering = ["character_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["storyboard", "character_id"],
                name="storyboard_character_id_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["storyboard", "name"],
                name="storyboard_character_name_idx",
            ),
        ]

    def clean(self):
        if not isinstance(self.aliases, list) or not all(
            isinstance(alias, str) for alias in self.aliases
        ):
            raise ValidationError({"aliases": "Must be a list of strings."})
        if not isinstance(self.description_evidence, list) or not all(
            isinstance(item, str) for item in self.description_evidence
        ):
            raise ValidationError(
                {"description_evidence": "Must be a list of strings."}
            )
        if not isinstance(self.relationships, list):
            raise ValidationError({"relationships": "Must be a list."})
        if self.reference_asset_id and self.storyboard_id:
            if self.reference_asset.project_id != self.storyboard.project_id:
                raise ValidationError(
                    {"reference_asset": "The asset must belong to this project."}
                )


class SceneCharacter(UUIDTimestampedModel):
    class PresenceStatus(models.TextChoices):
        CONFIRMED = "confirmed", "Confirmed"
        INFERRED = "inferred", "Inferred"
        UNCERTAIN = "uncertain", "Uncertain"

    scene = models.ForeignKey(
        Scene,
        on_delete=models.CASCADE,
        related_name="character_links",
    )
    character = models.ForeignKey(
        CharacterReference,
        on_delete=models.CASCADE,
        related_name="scene_links",
    )
    presence_status = models.CharField(
        max_length=16,
        choices=PresenceStatus.choices,
        default=PresenceStatus.CONFIRMED,
    )
    source_evidence = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["scene", "character"],
                name="scene_character_uniq",
            ),
        ]

    def clean(self):
        if (
            self.scene_id
            and self.character_id
            and self.scene.storyboard_id != self.character.storyboard_id
        ):
            raise ValidationError(
                "Scene and character must belong to the same storyboard."
            )


class DialogueSegment(UUIDTimestampedModel):
    class AttributionStatus(models.TextChoices):
        EXPLICIT = "explicit", "Explicit"
        UNCERTAIN = "uncertain", "Uncertain"
        UNATTRIBUTED = "unattributed", "Unattributed"

    scene = models.ForeignKey(
        Scene,
        on_delete=models.CASCADE,
        related_name="dialogue_segments",
    )
    position = models.PositiveIntegerField()
    text = models.TextField()
    speaker = models.ForeignKey(
        CharacterReference,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="dialogue_segments",
    )
    attribution_status = models.CharField(
        max_length=16,
        choices=AttributionStatus.choices,
        default=AttributionStatus.UNATTRIBUTED,
    )
    candidate_speaker_ids = models.JSONField(default=list, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["scene", "position"],
                name="dialogue_scene_position_uniq",
            ),
        ]
        ordering = ["position", "id"]

    def clean(self):
        if (
            self.speaker_id
            and self.scene_id
            and self.speaker.storyboard_id != self.scene.storyboard_id
        ):
            raise ValidationError(
                {"speaker": "The speaker must belong to this storyboard."}
            )
        if not isinstance(self.candidate_speaker_ids, list) or not all(
            isinstance(item, str) for item in self.candidate_speaker_ids
        ):
            raise ValidationError(
                {"candidate_speaker_ids": "Must be a list of character IDs."}
            )


class SceneContinuity(UUIDTimestampedModel):
    scene = models.OneToOneField(
        Scene,
        on_delete=models.CASCADE,
        related_name="continuity",
    )
    transition_from_previous = models.CharField(max_length=40, default="start")
    location = models.CharField(max_length=255, blank=True)
    location_source = models.CharField(max_length=24, default="unknown")
    time_context = models.CharField(max_length=120, blank=True)
    atmosphere_cues = models.JSONField(default=list, blank=True)
    continuity_character_ids = models.JSONField(default=list, blank=True)
    uncertain_character_ids = models.JSONField(default=list, blank=True)
    source_provenance = models.JSONField(default=list, blank=True)

    def clean(self):
        for field in (
            "atmosphere_cues",
            "continuity_character_ids",
            "uncertain_character_ids",
        ):
            value = getattr(self, field)
            if not isinstance(value, list) or not all(
                isinstance(item, str) for item in value
            ):
                raise ValidationError({field: "Must be a list of strings."})
        if not isinstance(self.source_provenance, list) or not all(
            isinstance(item, dict) for item in self.source_provenance
        ):
            raise ValidationError(
                {"source_provenance": "Must be a list of source-reference objects."}
            )


class PromptRevision(UUIDTimestampedModel):
    objects = PromptRevisionQuerySet.as_manager()

    project = models.ForeignKey(
        VideoProject,
        on_delete=models.CASCADE,
        related_name="prompt_revisions",
    )
    scene = models.ForeignKey(
        Scene,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="prompt_revisions",
    )
    revision = models.PositiveIntegerField()
    positive_text = models.TextField()
    negative_text = models.TextField(blank=True)
    parameters = models.JSONField(default=dict, blank=True)
    parameters_schema_version = models.PositiveSmallIntegerField(default=1)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="prompt_revisions",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["project", "scene", "revision"],
                nulls_distinct=False,
                name="prompt_scope_revision_uniq",
            ),
            models.CheckConstraint(
                condition=Q(revision__gt=0),
                name="prompt_revision_positive_ck",
            ),
        ]
        indexes = [
            models.Index(
                fields=["project", "created_at"],
                name="prompt_project_created_idx",
            ),
            models.Index(
                fields=["scene", "revision"],
                name="prompt_scene_revision_idx",
            ),
        ]

    def clean(self):
        if self.created_by_id and self.project_id:
            if self.created_by_id != self.project.owner_id:
                raise ValidationError(
                    {"created_by": "The creator must own this project."}
                )
        if self.scene_id and self.scene.storyboard.project_id != self.project_id:
            raise ValidationError(
                {"scene": "The scene must belong to this prompt's project."}
            )
        validate_prompt_parameters(
            self.parameters,
            self.parameters_schema_version,
        )

    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            raise ValidationError(
                "Prompt revisions are immutable; create a new revision."
            )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(
            "Prompt revisions are immutable and cannot be deleted."
        )
