from datetime import timedelta

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from .models import PromptRevision, Scene, Storyboard, VideoProject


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


@transaction.atomic
def create_storyboard(project_id, actor, *, title):
    project = VideoProject.objects.select_for_update().get(pk=project_id)
    if project.owner_id != actor.pk:
        raise PermissionDenied("You do not own this project.")
    if project.deleted_at is not None:
        raise ValidationError("Storyboards cannot be created for deleted projects.")

    now = timezone.now()
    Storyboard.objects.filter(project=project, is_current=True).update(
        is_current=False,
        updated_at=now,
    )
    latest_revision = (
        Storyboard.objects.filter(project=project).aggregate(max_rev=Max("revision"))[
            "max_rev"
        ]
        or 0
    )
    return Storyboard.objects.create(
        project=project,
        revision=latest_revision + 1,
        title=title,
        status=Storyboard.Status.DRAFT,
        is_current=True,
        created_by=actor,
    )


@transaction.atomic
def create_scene(
    storyboard_id,
    actor,
    *,
    title,
    visual_description="",
    narration_text="",
    planned_duration_ms=8000,
    settings=None,
):
    storyboard = (
        Storyboard.objects.select_for_update()
        .select_related("project")
        .get(pk=storyboard_id)
    )
    if storyboard.project.owner_id != actor.pk:
        raise PermissionDenied("You do not own this storyboard.")
    if storyboard.project.deleted_at is not None:
        raise ValidationError("Scenes cannot be created for deleted projects.")
    if storyboard.status != Storyboard.Status.DRAFT:
        raise ValidationError("Only draft storyboards can be modified.")

    max_pos = Scene.objects.filter(storyboard=storyboard).aggregate(
        max_pos=Max("position")
    )["max_pos"]
    next_position = 0 if max_pos is None else max_pos + 1
    return Scene.objects.create(
        storyboard=storyboard,
        position=next_position,
        title=title,
        visual_description=visual_description,
        narration_text=narration_text,
        planned_duration_ms=planned_duration_ms,
        settings={} if settings is None else settings,
    )


@transaction.atomic
def update_scene(scene_id, actor, changes):
    allowed_fields = {
        "title",
        "visual_description",
        "narration_text",
        "planned_duration_ms",
        "settings",
    }
    if set(changes) - allowed_fields:
        raise ValidationError({"scene": "Unsupported scene fields."})

    scene = (
        Scene.objects.select_for_update()
        .select_related("storyboard__project")
        .get(pk=scene_id)
    )
    storyboard = Storyboard.objects.select_for_update().get(pk=scene.storyboard_id)
    if storyboard.project.owner_id != actor.pk:
        raise PermissionDenied("You do not own this scene.")
    if storyboard.project.deleted_at is not None:
        raise ValidationError("Scenes cannot be modified for deleted projects.")
    if storyboard.status != Storyboard.Status.DRAFT:
        raise ValidationError("Only draft storyboards can be modified.")

    if changes:
        for field, value in changes.items():
            setattr(scene, field, value)
        scene.save()
    return scene


@transaction.atomic
def delete_scene(scene_id, actor):
    scene = (
        Scene.objects.select_for_update()
        .select_related("storyboard__project")
        .get(pk=scene_id)
    )
    storyboard = Storyboard.objects.select_for_update().get(pk=scene.storyboard_id)
    if storyboard.project.owner_id != actor.pk:
        raise PermissionDenied("You do not own this scene.")
    if storyboard.project.deleted_at is not None:
        raise ValidationError("Scenes cannot be deleted for deleted projects.")
    if storyboard.status != Storyboard.Status.DRAFT:
        raise ValidationError("Only draft storyboards can be modified.")

    scene.delete()
