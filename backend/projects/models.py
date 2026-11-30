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


class Scene(UUIDTimestampedModel):
    objects = SceneQuerySet.as_manager()
    storyboard = models.ForeignKey(
        Storyboard,
        on_delete=models.CASCADE,
        related_name="scenes",
    )
    position = models.PositiveIntegerField()
    title = models.CharField(max_length=160)
    visual_description = models.TextField(blank=True)
    narration_text = models.TextField(blank=True)
    planned_duration_ms = models.PositiveIntegerField(default=8000)
    settings = models.JSONField(default=dict, blank=True)
    settings_schema_version = models.PositiveSmallIntegerField(default=1)

    class Meta:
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
