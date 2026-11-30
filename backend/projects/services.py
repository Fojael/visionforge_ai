from datetime import timedelta

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from .models import PromptRevision, Scene, VideoProject


@transaction.atomic
def soft_delete_project(project_id, actor):
    project = VideoProject.objects.select_for_update().get(pk=project_id)
    if project.owner_id != actor.pk:
        raise PermissionDenied("You do not own this project.")
    if project.deleted_at is None:
        now = timezone.now()
        project.deleted_at = now
        project.retention_until = now + timedelta(
            days=settings.VISIONFORGE_PROJECT_RETENTION_DAYS
        )
        project.save(update_fields=["deleted_at", "retention_until", "updated_at"])
    return project


@transaction.atomic
def create_prompt_revision(
    project_id,
    actor,
    *,
    positive_text,
    negative_text="",
    scene_id=None,
    parameters=None,
    parameters_schema_version=1,
):
    project = VideoProject.objects.select_for_update().get(pk=project_id)
    if project.owner_id != actor.pk:
        raise PermissionDenied("You do not own this project.")
    if project.deleted_at is not None:
        raise ValidationError("Prompt revisions cannot be created for deleted projects.")
    scene = Scene.objects.select_related("storyboard").get(pk=scene_id) if scene_id else None
    if scene is not None and scene.storyboard.project_id != project.pk:
        raise ValidationError({"scene": "The scene must belong to this prompt's project."})

    latest_revision = (
        PromptRevision.objects.filter(project=project, scene=scene).aggregate(
            max_rev=Max("revision")
        )["max_rev"]
        or 0
    )
    return PromptRevision.objects.create(
        project=project,
        scene=scene,
        revision=latest_revision + 1,
        positive_text=positive_text,
        negative_text=negative_text,
        parameters={} if parameters is None else parameters,
        parameters_schema_version=parameters_schema_version,
        created_by=actor,
    )
