from datetime import timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
import re

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from common.models import validate_json_object
from .models import (
    CharacterReference as CharacterReferenceModel,
    DialogueSegment,
    PromptRevision,
    Scene,
    SceneCharacter,
    SceneContinuity,
    Storyboard,
    StoryboardVersion,
    VideoProject,
)
from .story_planning import plan_story_to_scenes
from .visual_bible import build_visual_bible, validate_visual_bible


_MAX_SCENE_DURATION_MS = 9_223_372_036_854_775_807
_UNSAFE_SOURCE_KEYS = {
    "path",
    "file_path",
    "filepath",
    "absolute_path",
    "local_path",
    "storage_path",
}


def _validate_source_reference(source_reference):
    if source_reference is None:
        return {}
    if not isinstance(source_reference, dict):
        raise ValidationError({"source_reference": "Must be a JSON object."})
    try:
        validate_json_object(source_reference, "source_reference")
    except ValidationError as exc:
        raise ValidationError({"source_reference": exc.messages}) from exc

    def reject_paths(value):
        if isinstance(value, dict):
            for key, nested in value.items():
                normalized_key = str(key).casefold()
                if (
                    normalized_key in _UNSAFE_SOURCE_KEYS
                    or normalized_key.endswith("_path")
                ):
                    raise ValidationError(
                        {"source_reference": "Filesystem paths are not accepted."}
                    )
                if normalized_key in {"filename", "original_filename"} and (
                    isinstance(nested, str) and ("/" in nested or "\\" in nested)
                ):
                    raise ValidationError(
                        {"source_reference": "Filenames must not contain paths."}
                    )
                reject_paths(nested)
        elif isinstance(value, list):
            for nested in value:
                reject_paths(nested)
        elif isinstance(value, str) and re.match(
            r"^(?:[A-Za-z]:[\\/]|\\\\|/|\.{1,2}[\\/])",
            value,
        ):
            raise ValidationError(
                {"source_reference": "Filesystem paths are not accepted."}
            )

    reject_paths(source_reference)
    return source_reference


def _validate_source_provenance(source_reference, story_text):
    if "provenance" not in source_reference:
        return
    provenance = source_reference["provenance"]
    if not isinstance(provenance, list) or len(provenance) > 20_000:
        raise ValidationError(
            {"source_reference": "Provenance must be a bounded list of source spans."}
        )
    for span in provenance:
        if not isinstance(span, dict):
            raise ValidationError(
                {"source_reference": "Each provenance span must be an object."}
            )
        start = span.get("text_start")
        end = span.get("text_end")
        if (
            type(start) is not int
            or type(end) is not int
            or start < 0
            or end <= start
            or end > len(story_text)
        ):
            raise ValidationError(
                {"source_reference": "Provenance offsets are outside the story text."}
            )


def _request_fingerprint(
    *,
    story_text,
    title,
    scene_count,
    target_duration_seconds,
    source_reference,
):
    payload = {
        "story_text": story_text,
        "title": title,
        "scene_count": scene_count,
        "target_duration_seconds": target_duration_seconds,
        "source_reference": source_reference,
    }
    try:
        encoded = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            {"request": "Request fields must contain finite JSON values."}
        ) from exc
    return hashlib.sha256(encoded).hexdigest()


def _storyboard_snapshot(storyboard):
    scenes = []
    for scene in storyboard.scenes.order_by("position", "id"):
        try:
            continuity = scene.continuity
        except SceneContinuity.DoesNotExist:
            continuity = None
        scenes.append(
            {
                "id": str(scene.pk),
                "position": scene.position,
                "title": scene.title,
                "original_excerpt": scene.original_excerpt,
                "scene_description": scene.scene_description,
                "visual_description": scene.visual_description,
                "image_prompt": scene.image_prompt,
                "narration_text": scene.narration_text,
                "planned_duration_ms": scene.planned_duration_ms,
                "approval_status": scene.approval_status,
                "generation_status": scene.generation_status,
                "image_asset_id": (
                    str(scene.image_asset_id) if scene.image_asset_id else None
                ),
                "characters": [
                    {
                        "character_id": link.character.character_id,
                        "presence_status": link.presence_status,
                        "source_evidence": link.source_evidence,
                    }
                    for link in scene.character_links.select_related("character").order_by(
                        "character__character_id"
                    )
                ],
                "dialogue": [
                    {
                        "position": segment.position,
                        "text": segment.text,
                        "speaker_character_id": (
                            segment.speaker.character_id
                            if segment.speaker_id
                            else None
                        ),
                        "attribution_status": segment.attribution_status,
                        "candidate_speaker_ids": segment.candidate_speaker_ids,
                    }
                    for segment in scene.dialogue_segments.select_related("speaker")
                ],
                "continuity": (
                    {
                        "transition_from_previous": continuity.transition_from_previous,
                        "location": continuity.location,
                        "location_source": continuity.location_source,
                        "time_context": continuity.time_context,
                        "atmosphere_cues": continuity.atmosphere_cues,
                        "continuity_character_ids": continuity.continuity_character_ids,
                        "uncertain_character_ids": continuity.uncertain_character_ids,
                        "source_provenance": continuity.source_provenance,
                    }
                    if continuity
                    else None
                ),
            }
        )
    return {
        "version": storyboard.version,
        "revision": storyboard.revision,
        "title": storyboard.title,
        "story_text": storyboard.story_text,
        "requested_duration_seconds": storyboard.requested_duration_seconds,
        "source_reference": storyboard.source_reference,
        "metadata": storyboard.metadata,
        "status": storyboard.status,
        "generation_status": storyboard.generation_status,
        "characters": [
            {
                "character_id": character.character_id,
                "name": character.name,
                "aliases": character.aliases,
                "description": character.description,
                "description_evidence": character.description_evidence,
                "relationships": character.relationships,
                "reference_asset_id": (
                    str(character.reference_asset_id)
                    if character.reference_asset_id
                    else None
                ),
                "approval_status": character.approval_status,
            }
            for character in storyboard.character_references.order_by(
                "character_id"
            )
        ],
        "scenes": scenes,
    }


def _record_storyboard_version(storyboard, actor):
    return StoryboardVersion.objects.create(
        storyboard=storyboard,
        version=storyboard.version,
        snapshot=_storyboard_snapshot(storyboard),
        created_by=actor,
    )


def _source_provenance_for_excerpt(story_text, excerpt, source_spans, start_at=0):
    excerpt_start = story_text.find(excerpt, start_at)
    if excerpt_start < 0:
        excerpt_start = story_text.find(excerpt)
    if excerpt_start < 0:
        return [], start_at
    excerpt_end = excerpt_start + len(excerpt)
    references = [
        {
            key: value
            for key, value in source_span.items()
            if key not in {"text_start", "text_end"}
        }
        for source_span in source_spans
        if (
            isinstance(source_span, dict)
            and type(source_span.get("text_start")) is int
            and type(source_span.get("text_end")) is int
            and source_span["text_start"] < excerpt_end
            and source_span["text_end"] > excerpt_start
        )
    ]
    return references, excerpt_end


def _check_expected_version(storyboard, expected_version):
    if expected_version is not None and (
        type(expected_version) is not int
        or expected_version != storyboard.version
    ):
        raise ValidationError(
            {
                "expected_version": [
                    "This storyboard has changed. Reload it before applying updates."
                ]
            }
        )


def _bump_storyboard_version(storyboard, actor):
    storyboard.version += 1
    storyboard.save(update_fields=["version", "updated_at"])
    _record_storyboard_version(storyboard, actor)


def _duration_to_milliseconds(seconds):
    try:
        milliseconds = int(Decimal(str(seconds)) * 1000)
    except (InvalidOperation, TypeError, ValueError, OverflowError) as exc:
        raise ValidationError(
            {"target_duration_seconds": "Scene duration cannot be stored."}
        ) from exc
    if milliseconds < 1 or milliseconds > _MAX_SCENE_DURATION_MS:
        raise ValidationError(
            {
                "target_duration_seconds": (
                    "A planned scene duration is outside the database integer range."
                )
            }
        )
    return milliseconds


def _redistribute_scene_durations(storyboard, target_duration_seconds):
    scenes = list(
        Scene.objects.select_for_update()
        .filter(storyboard=storyboard)
        .order_by("position", "id")
    )
    if not scenes:
        return
    total_milliseconds = _duration_to_milliseconds(target_duration_seconds)
    if total_milliseconds < len(scenes):
        raise ValidationError(
            {
                "requested_duration_seconds": (
                    "The duration is too short to assign positive time to each scene."
                )
            }
        )
    weights = [max(scene.planned_duration_ms, 1) for scene in scenes]
    total_weight = sum(weights)
    proportional_milliseconds = total_milliseconds - len(scenes)
    assigned = 0
    for index, scene in enumerate(scenes):
        if index == len(scenes) - 1:
            scene.planned_duration_ms = total_milliseconds - assigned
        else:
            scene.planned_duration_ms = 1 + (
                proportional_milliseconds * weights[index] // total_weight
            )
            assigned += scene.planned_duration_ms
    Scene.objects.bulk_update(scenes, ["planned_duration_ms"])


def _ordered_scenes(scenes, scene_ids):
    if len(scene_ids) != len(set(scene_ids)):
        raise ValidationError({"scene_ids": "Scene IDs must be unique."})
    by_id = {scene.pk: scene for scene in scenes}
    if set(scene_ids) != set(by_id):
        raise ValidationError(
            {"scene_ids": "The order must include every scene exactly once."}
        )
    return [by_id[scene_id] for scene_id in scene_ids]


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
def create_storyboard(project_id, actor, *, title, idempotency_key=None):
    project = VideoProject.objects.select_for_update().get(pk=project_id)
    if project.owner_id != actor.pk:
        raise PermissionDenied("You do not own this project.")
    if project.deleted_at is not None:
        raise ValidationError("Storyboards cannot be created for deleted projects.")

    request_fingerprint = ""
    if idempotency_key is not None:
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValidationError({"idempotency_key": "The key cannot be empty."})
        idempotency_key = idempotency_key.strip()
        if len(idempotency_key) > 128:
            raise ValidationError(
                {"idempotency_key": "The key cannot exceed 128 characters."}
            )
        request_fingerprint = _request_fingerprint(
            story_text="",
            title=title,
            scene_count=None,
            target_duration_seconds=None,
            source_reference={},
        )
        existing = Storyboard.objects.filter(
            project=project,
            idempotency_key=idempotency_key,
        ).first()
        if existing is not None:
            if existing.request_fingerprint != request_fingerprint:
                raise ValidationError(
                    {"idempotency_key": "This key was already used for another request."}
                )
            return existing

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
    storyboard = Storyboard.objects.create(
        project=project,
        revision=latest_revision + 1,
        title=title,
        status=Storyboard.Status.DRAFT,
        is_current=True,
        created_by=actor,
        idempotency_key=idempotency_key,
        request_fingerprint=request_fingerprint,
    )
    _record_storyboard_version(storyboard, actor)
    return storyboard


def _create_storyboard_from_plan(
    project,
    actor,
    *,
    story_text,
    title,
    source_reference,
    idempotency_key,
    request_fingerprint,
    plan,
):
    Storyboard.objects.filter(project=project, is_current=True).update(
        is_current=False,
        updated_at=timezone.now(),
    )
    latest_revision = (
        Storyboard.objects.filter(project=project).aggregate(max_rev=Max("revision"))[
            "max_rev"
        ]
        or 0
    )
    storyboard = Storyboard.objects.create(
        project=project,
        revision=latest_revision + 1,
        title=title,
        status=Storyboard.Status.DRAFT,
        is_current=True,
        version=1,
        story_text=story_text,
        requested_duration_seconds=float(plan.target_duration_seconds),
        source_reference=source_reference,
        metadata={
            "planning_method": plan.planning_method,
            "fallback_reason": plan.fallback_reason,
            "scene_count": plan.scene_count,
            "schema_version": 1,
            "visual_bible": build_visual_bible(plan),
        },
        idempotency_key=idempotency_key,
        request_fingerprint=request_fingerprint,
        created_by=actor,
    )

    characters_by_id = {}
    for character in plan.character_references:
        record = CharacterReferenceModel.objects.create(
            storyboard=storyboard,
            character_id=character.character_id,
            name=character.name,
            aliases=list(character.aliases),
            description="; ".join(character.descriptions),
            description_evidence=list(character.source_evidence),
            relationships=[
                {
                    "character_id": relationship.character_id,
                    "relationship": relationship.relationship,
                    "evidence": relationship.evidence,
                }
                for relationship in character.relationships
            ],
        )
        characters_by_id[record.character_id] = record

    source_spans = source_reference.get("provenance", [])
    if not isinstance(source_spans, list):
        source_spans = []
    source_search_position = 0
    for planned_scene in plan.scenes:
        excerpt = planned_scene.original_story_excerpt
        scene_source_provenance, source_search_position = (
            _source_provenance_for_excerpt(
                story_text,
                excerpt,
                source_spans,
                source_search_position,
            )
        )
        scene = Scene.objects.create(
            storyboard=storyboard,
            position=planned_scene.scene_number - 1,
            title=planned_scene.title,
            original_excerpt=planned_scene.original_story_excerpt,
            visual_description=planned_scene.scene_description,
            scene_description=planned_scene.scene_description,
            image_prompt=planned_scene.image_generation_prompt,
            narration_text=planned_scene.suggested_narration,
            planned_duration_ms=_duration_to_milliseconds(
                planned_scene.planned_duration_seconds
            ),
        )
        SceneCharacter.objects.bulk_create(
            [
                SceneCharacter(
                    scene=scene,
                    character=characters_by_id[character_id],
                    presence_status=SceneCharacter.PresenceStatus.CONFIRMED,
                    source_evidence=planned_scene.original_story_excerpt,
                )
                for character_id in planned_scene.character_ids
                if character_id in characters_by_id
            ]
        )
        DialogueSegment.objects.bulk_create(
            [
                DialogueSegment(
                    scene=scene,
                    position=position,
                    text=attribution.dialogue,
                    speaker=characters_by_id.get(
                        attribution.speaker_character_id
                    ),
                    attribution_status=attribution.attribution,
                    candidate_speaker_ids=list(
                        attribution.candidate_character_ids
                    ),
                )
                for position, attribution in enumerate(
                    planned_scene.dialogue_attributions
                )
            ]
        )
        uncertain_character_ids = set(planned_scene.continuity_character_ids)
        for attribution in planned_scene.dialogue_attributions:
            if attribution.attribution == "uncertain":
                uncertain_character_ids.update(
                    attribution.candidate_character_ids
                )
        SceneContinuity.objects.create(
            scene=scene,
            transition_from_previous=planned_scene.transition_from_previous,
            location=(
                ""
                if planned_scene.location == "Not explicitly stated"
                else planned_scene.location
            ),
            location_source=planned_scene.location_source,
            time_context=(
                ""
                if planned_scene.time_context == "Not explicitly stated"
                else planned_scene.time_context
            ),
            atmosphere_cues=list(planned_scene.atmosphere_cues),
            continuity_character_ids=list(
                planned_scene.continuity_character_ids
            ),
            uncertain_character_ids=sorted(uncertain_character_ids),
            source_provenance=scene_source_provenance,
        )

    _record_storyboard_version(storyboard, actor)
    return storyboard


def create_storyboard_from_story(
    project_id,
    actor,
    *,
    story_text,
    title=None,
    scene_count=None,
    target_duration_seconds=None,
    source_reference=None,
    idempotency_key,
):
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise ValidationError(
            {"idempotency_key": "An Idempotency-Key header is required."}
        )
    idempotency_key = idempotency_key.strip()
    if len(idempotency_key) > 128:
        raise ValidationError(
            {"idempotency_key": "The idempotency key cannot exceed 128 characters."}
        )
    source_reference = _validate_source_reference(source_reference)
    _validate_source_provenance(source_reference, story_text)
    title = (title or "").strip()
    if not title:
        first_line = next(
            (line.strip() for line in story_text.splitlines() if line.strip()),
            "Untitled Story",
        )
        title = first_line[:160]
    request_fingerprint = _request_fingerprint(
        story_text=story_text,
        title=title,
        scene_count=scene_count,
        target_duration_seconds=target_duration_seconds,
        source_reference=source_reference,
    )

    project = VideoProject.objects.filter(pk=project_id).first()
    if project is None:
        raise VideoProject.DoesNotExist
    if project.owner_id != actor.pk:
        raise PermissionDenied("You do not own this project.")
    if project.deleted_at is not None:
        raise ValidationError("Storyboards cannot be created for deleted projects.")

    existing = Storyboard.objects.filter(
        project=project,
        idempotency_key=idempotency_key,
    ).first()
    if existing is not None:
        if existing.request_fingerprint != request_fingerprint:
            raise ValidationError(
                {"idempotency_key": "This key was already used for another request."}
            )
        return existing, False

    plan = plan_story_to_scenes(
        story_text,
        scene_count=scene_count,
        target_duration_seconds=target_duration_seconds,
    )
    with transaction.atomic():
        project = VideoProject.objects.select_for_update().get(pk=project_id)
        if project.owner_id != actor.pk:
            raise PermissionDenied("You do not own this project.")
        if project.deleted_at is not None:
            raise ValidationError(
                "Storyboards cannot be created for deleted projects."
            )
        existing = Storyboard.objects.filter(
            project=project,
            idempotency_key=idempotency_key,
        ).first()
        if existing is not None:
            if existing.request_fingerprint != request_fingerprint:
                raise ValidationError(
                    {
                        "idempotency_key": (
                            "This key was already used for another request."
                        )
                    }
                )
            return existing, False
        storyboard = _create_storyboard_from_plan(
            project,
            actor,
            story_text=story_text,
            title=title,
            source_reference=source_reference,
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
            plan=plan,
        )
    return storyboard, True


@transaction.atomic
def update_storyboard(storyboard_id, actor, *, expected_version, changes):
    allowed_fields = {
        "title",
        "source_reference",
        "metadata",
        "visual_bible",
        "requested_duration_seconds",
    }
    if set(changes) - allowed_fields:
        raise ValidationError({"storyboard": "Unsupported storyboard fields."})
    storyboard = (
        Storyboard.objects.select_for_update()
        .select_related("project")
        .get(pk=storyboard_id)
    )
    if storyboard.project.owner_id != actor.pk:
        raise PermissionDenied("You do not own this storyboard.")
    if storyboard.project.deleted_at is not None:
        raise ValidationError("Storyboards cannot be modified for deleted projects.")
    if storyboard.status != Storyboard.Status.DRAFT:
        raise ValidationError("Only draft storyboards can be modified.")
    _check_expected_version(storyboard, expected_version)

    if "source_reference" in changes:
        changes["source_reference"] = _validate_source_reference(
            changes["source_reference"]
        )
        _validate_source_provenance(
            changes["source_reference"],
            storyboard.story_text,
        )
    if "visual_bible" in changes:
        try:
            visual_bible = validate_visual_bible(
                changes["visual_bible"]
            )
        except ValueError as exc:
            raise ValidationError({"visual_bible": str(exc)}) from exc
        scene_count = Scene.objects.filter(storyboard=storyboard).count()
        if any(
            scene_number > scene_count
            for category in ("locations", "objects")
            for reference in visual_bible[category]
            for scene_number in reference["scene_numbers"]
        ):
            raise ValidationError(
                {"visual_bible": "References must use existing storyboard scenes."}
            )
        changes["visual_bible"] = visual_bible
    if "requested_duration_seconds" in changes:
        duration = changes["requested_duration_seconds"]
        if (
            isinstance(duration, bool)
            or not isinstance(duration, (int, float))
            or not math.isfinite(duration)
            or duration <= 0
        ):
            raise ValidationError(
                {"requested_duration_seconds": "Must be a positive finite number."}
            )
    if changes:
        update_duration = "requested_duration_seconds" in changes
        if "visual_bible" in changes:
            metadata = dict(changes.get("metadata", storyboard.metadata))
            metadata["visual_bible"] = changes.pop("visual_bible")
            changes["metadata"] = metadata
        for field, value in changes.items():
            setattr(storyboard, field, value)
        storyboard.save()
        if update_duration:
            _redistribute_scene_durations(
                storyboard,
                storyboard.requested_duration_seconds,
            )
        _bump_storyboard_version(storyboard, actor)
    return storyboard


@transaction.atomic
def update_character_reference(
    storyboard_id,
    character_id,
    actor,
    *,
    expected_version,
    changes,
):
    allowed_fields = {
        "name",
        "aliases",
        "description",
        "relationships",
        "reference_asset_id",
        "approval_status",
    }
    if set(changes) - allowed_fields:
        raise ValidationError({"character": "Unsupported character fields."})
    storyboard = (
        Storyboard.objects.select_for_update()
        .select_related("project")
        .get(pk=storyboard_id)
    )
    if storyboard.project.owner_id != actor.pk:
        raise PermissionDenied("You do not own this storyboard.")
    if storyboard.project.deleted_at is not None:
        raise ValidationError("Characters cannot be modified for deleted projects.")
    if storyboard.status != Storyboard.Status.DRAFT:
        raise ValidationError("Only draft storyboards can be modified.")
    _check_expected_version(storyboard, expected_version)

    character = CharacterReferenceModel.objects.select_for_update().get(
        storyboard=storyboard,
        character_id=character_id,
    )
    if "relationships" in changes:
        relationships = changes["relationships"]
        if not isinstance(relationships, list) or len(relationships) > 50:
            raise ValidationError(
                {"relationships": "Must be a list of at most 50 relationships."}
            )
        related_ids = set()
        for relationship in relationships:
            if (
                not isinstance(relationship, dict)
                or set(relationship)
                != {"character_id", "relationship", "evidence"}
                or not all(
                    isinstance(relationship.get(field), str)
                    for field in ("character_id", "relationship", "evidence")
                )
            ):
                raise ValidationError(
                    {"relationships": "Each relationship must be a valid reference."}
                )
            related_id = relationship["character_id"]
            if (
                not related_id
                or len(related_id) > 80
                or not relationship["relationship"].strip()
                or len(relationship["relationship"]) > 160
                or len(relationship["evidence"]) > 2000
            ):
                raise ValidationError(
                    {"relationships": "Each relationship must be a valid reference."}
                )
            if related_id == character_id:
                raise ValidationError(
                    {"relationships": "A character cannot be related to itself."}
                )
            related_ids.add(related_id)
        if len(related_ids) != len(relationships):
            raise ValidationError(
                {"relationships": "Relationship character IDs must be unique."}
            )
        if related_ids and CharacterReferenceModel.objects.filter(
            storyboard=storyboard,
            character_id__in=related_ids,
        ).count() != len(related_ids):
            raise ValidationError(
                {"relationships": "Relationships must reference this storyboard."}
            )

    if "reference_asset_id" in changes:
        from assets.models import MediaAsset

        asset_id = changes.pop("reference_asset_id")
        if asset_id is None:
            character.reference_asset = None
        else:
            asset = MediaAsset.objects.filter(
                pk=asset_id,
                project_id=storyboard.project_id,
                status=MediaAsset.Status.PUBLISHED,
                kind=MediaAsset.Kind.IMAGE,
            ).first()
            if asset is None:
                raise ValidationError(
                    {
                        "reference_asset_id": (
                            "Reference assets must be published images from this project."
                        )
                    }
                )
            character.reference_asset = asset

    for field, value in changes.items():
        setattr(character, field, value)
    character.save()
    _bump_storyboard_version(storyboard, actor)
    return character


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
    scene = Scene.objects.create(
        storyboard=storyboard,
        position=next_position,
        title=title,
        visual_description=visual_description,
        narration_text=narration_text,
        planned_duration_ms=planned_duration_ms,
        settings={} if settings is None else settings,
    )
    SceneContinuity.objects.create(scene=scene)
    _bump_storyboard_version(storyboard, actor)
    return scene


@transaction.atomic
def update_scene(scene_id, actor, changes, *, expected_version=None):
    allowed_fields = {
        "title",
        "visual_description",
        "scene_description",
        "image_prompt",
        "narration_text",
        "planned_duration_ms",
        "settings",
        "approval_status",
        "dialogue_segments",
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
    _check_expected_version(storyboard, expected_version)

    dialogue_segments = changes.pop("dialogue_segments", None)
    if dialogue_segments is not None:
        if not isinstance(dialogue_segments, list) or len(dialogue_segments) > 300:
            raise ValidationError(
                {"dialogue_segments": "Must contain at most 300 dialogue segments."}
            )
        character_ids = set()
        for segment in dialogue_segments:
            if not isinstance(segment, dict):
                raise ValidationError(
                    {"dialogue_segments": "Each dialogue segment must be an object."}
                )
            speaker_id = segment.get("speaker_character_id")
            if speaker_id is not None:
                character_ids.add(speaker_id)
            character_ids.update(segment.get("candidate_speaker_ids", []))
        characters = {
            character.character_id: character
            for character in CharacterReferenceModel.objects.filter(
                storyboard=storyboard,
                character_id__in=character_ids,
            )
        }
        if set(characters) != character_ids:
            raise ValidationError(
                {
                    "dialogue_segments": (
                        "Speaker references must belong to this storyboard."
                    )
                }
            )

    scene_changes = bool(changes)
    for field, value in changes.items():
        setattr(scene, field, value)
    if scene_changes:
        scene.save()
    if dialogue_segments is not None:
        DialogueSegment.objects.filter(scene=scene).delete()
        DialogueSegment.objects.bulk_create(
            [
                DialogueSegment(
                    scene=scene,
                    position=position,
                    text=segment["text"],
                    speaker=characters.get(segment.get("speaker_character_id")),
                    attribution_status=segment["attribution_status"],
                    candidate_speaker_ids=segment.get(
                        "candidate_speaker_ids",
                        [],
                    ),
                )
                for position, segment in enumerate(dialogue_segments)
            ]
        )
    if scene_changes or dialogue_segments is not None:
        _bump_storyboard_version(storyboard, actor)
    return scene


@transaction.atomic
def reorder_storyboard_scenes(
    storyboard_id,
    actor,
    *,
    scene_ids,
    expected_version,
):
    storyboard = (
        Storyboard.objects.select_for_update()
        .select_related("project")
        .get(pk=storyboard_id)
    )
    if storyboard.project.owner_id != actor.pk:
        raise PermissionDenied("You do not own this storyboard.")
    if storyboard.project.deleted_at is not None:
        raise ValidationError("Scenes cannot be reordered for deleted projects.")
    if storyboard.status != Storyboard.Status.DRAFT:
        raise ValidationError("Only draft storyboards can be modified.")
    _check_expected_version(storyboard, expected_version)

    scenes = list(
        Scene.objects.select_for_update()
        .filter(storyboard=storyboard)
        .order_by("position", "id")
    )
    ordered_scenes = _ordered_scenes(scenes, scene_ids)
    if all(scene.position == index for index, scene in enumerate(ordered_scenes)):
        return scenes

    offset = max(scene.position for scene in scenes) + len(scenes) + 1
    for scene in scenes:
        scene.position += offset
    Scene.objects.bulk_update(scenes, ["position"])
    for position, scene in enumerate(ordered_scenes):
        scene.position = position
    Scene.objects.bulk_update(ordered_scenes, ["position"])
    _bump_storyboard_version(storyboard, actor)
    return ordered_scenes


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
    _bump_storyboard_version(storyboard, actor)
