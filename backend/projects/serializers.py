import math
from collections.abc import Mapping

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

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
from .validators import _is_int_in_range, validate_prompt_parameters
from .story_ingestion import MAX_UPLOAD_BYTES
from .visual_bible import validate_visual_bible

_PROJECT_SETTINGS_V1 = {
    "aspect_ratio": lambda item: isinstance(item, str)
    and item in {"16:9", "9:16", "1:1", "4:3", "3:4"},
    "target_duration_seconds": lambda item: _is_int_in_range(item, 1, 300),
    "width": lambda item: _is_int_in_range(item, 256, 3840),
    "height": lambda item: _is_int_in_range(item, 256, 2160),
    "frame_rate": lambda item: type(item) is int
    and item in {24, 25, 30, 50, 60},
    "visual_style": lambda item: isinstance(item, str) and len(item) <= 160,
}

_SCENE_SETTINGS_V1 = {
    "transition": lambda item: isinstance(item, str)
    and item in {"cut", "fade", "dissolve"},
    "transition_duration_ms": lambda item: _is_int_in_range(item, 0, 5000),
    "visual_style": lambda item: isinstance(item, str) and len(item) <= 120,
    "camera_framing": lambda item: isinstance(item, str)
    and item in {"wide", "medium", "close_up", "detail"},
    "camera_angle": lambda item: isinstance(item, str)
    and item in {"eye_level", "high_angle", "low_angle", "overhead"},
    "composition": lambda item: isinstance(item, str) and len(item) <= 200,
    "lighting": lambda item: isinstance(item, str) and len(item) <= 160,
}


class StrictProjectFieldsMixin:
    """Reject unknown or non-writable fields in client payloads."""

    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            writable_fields = {
                name for name, field in self.fields.items() if not field.read_only
            }
            unknown_fields = set(data) - writable_fields
            if unknown_fields:
                raise serializers.ValidationError(
                    {
                        field: "This field is not allowed."
                        for field in sorted(unknown_fields)
                    }
                )
        return super().to_internal_value(data)


class StoryPlanningInputSerializer(
    StrictProjectFieldsMixin,
    serializers.Serializer,
):
    story_text = serializers.CharField(allow_blank=False, trim_whitespace=False)
    scene_count = serializers.IntegerField(required=False, min_value=1)
    target_duration_seconds = serializers.FloatField(required=False, min_value=0)

    def validate_target_duration_seconds(self, value):
        if not math.isfinite(value) or value <= 0:
            raise serializers.ValidationError(
                "Target duration must be a positive finite number of seconds."
            )
        return value


class VideoProjectSerializer(serializers.ModelSerializer):
    """Read-only representation of a user's video project."""

    class Meta:
        model = VideoProject
        fields = (
            "id",
            "title",
            "slug",
            "description",
            "status",
            "settings",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields


class VideoProjectWriteSerializer(
    StrictProjectFieldsMixin,
    serializers.ModelSerializer,
):
    """Validated write serializer for creating and updating video projects."""

    class Meta:
        model = VideoProject
        fields = (
            "title",
            "slug",
            "description",
            "status",
            "settings",
        )

    def validate_settings(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("Must be a JSON object.")
        try:
            validate_json_object(value, "settings")
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc

        unknown_keys = set(value) - set(_PROJECT_SETTINGS_V1)
        if unknown_keys:
            raise serializers.ValidationError(
                f"Unsupported keys: {', '.join(sorted(unknown_keys))}."
            )

        errors = {
            key: "Invalid value."
            for key, validator in _PROJECT_SETTINGS_V1.items()
            if key in value and not validator(value[key])
        }
        if errors:
            raise serializers.ValidationError(errors)
        return value


class StoryboardSerializer(serializers.ModelSerializer):
    """Read-only representation of a project storyboard revision."""

    class Meta:
        model = Storyboard
        fields = (
            "id",
            "project",
            "revision",
            "title",
            "status",
            "is_current",
            "version",
            "requested_duration_seconds",
            "generation_status",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields


class StoryboardVersionSerializer(serializers.ModelSerializer):
    class Meta:
        model = StoryboardVersion
        fields = ("version", "snapshot", "created_at", "created_by")
        read_only_fields = fields


class CharacterReferenceSerializer(serializers.ModelSerializer):
    class Meta:
        model = CharacterReferenceModel
        fields = (
            "character_id",
            "name",
            "aliases",
            "description",
            "description_evidence",
            "relationships",
            "reference_asset",
            "approval_status",
        )
        read_only_fields = fields


class CharacterReferencePatchSerializer(
    StrictProjectFieldsMixin,
    serializers.Serializer,
):
    expected_version = serializers.IntegerField(min_value=1)
    name = serializers.CharField(required=False, max_length=160)
    aliases = serializers.ListField(
        child=serializers.CharField(max_length=160, allow_blank=False),
        required=False,
        allow_empty=True,
        max_length=30,
    )
    description = serializers.CharField(required=False, allow_blank=True)
    relationships = serializers.JSONField(required=False)
    reference_asset_id = serializers.UUIDField(required=False, allow_null=True)
    approval_status = serializers.ChoiceField(
        choices=Scene.ApprovalStatus.choices,
        required=False,
    )

    def validate_relationships(self, value):
        if not isinstance(value, list) or len(value) > 50:
            raise serializers.ValidationError(
                "Relationships must be a list of at most 50 entries."
            )
        for item in value:
            if (
                not isinstance(item, dict)
                or set(item) != {"character_id", "relationship", "evidence"}
                or not isinstance(item["character_id"], str)
                or not item["character_id"]
                or len(item["character_id"]) > 80
                or not isinstance(item["relationship"], str)
                or not item["relationship"].strip()
                or len(item["relationship"]) > 160
                or not isinstance(item["evidence"], str)
                or len(item["evidence"]) > 2000
            ):
                raise serializers.ValidationError(
                    "Each relationship needs a character_id, relationship, and evidence."
                )
        return value

    def validate(self, attrs):
        if not set(attrs) - {"expected_version"}:
            raise serializers.ValidationError(
                "Provide at least one character reference update."
            )
        return attrs


class SceneCharacterSerializer(serializers.ModelSerializer):
    character = CharacterReferenceSerializer(read_only=True)

    class Meta:
        model = SceneCharacter
        fields = ("character", "presence_status", "source_evidence")
        read_only_fields = fields


class DialogueSegmentSerializer(serializers.ModelSerializer):
    speaker_character_id = serializers.CharField(
        source="speaker.character_id",
        read_only=True,
        allow_null=True,
    )

    class Meta:
        model = DialogueSegment
        fields = (
            "position",
            "text",
            "speaker_character_id",
            "attribution_status",
            "candidate_speaker_ids",
        )
        read_only_fields = fields


class DialogueSegmentWriteSerializer(
    StrictProjectFieldsMixin,
    serializers.Serializer,
):
    text = serializers.CharField(max_length=5000, trim_whitespace=False)
    speaker_character_id = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=80,
    )
    attribution_status = serializers.ChoiceField(
        choices=DialogueSegment.AttributionStatus.choices,
        required=False,
        default=DialogueSegment.AttributionStatus.UNATTRIBUTED,
    )
    candidate_speaker_ids = serializers.ListField(
        child=serializers.CharField(max_length=80),
        required=False,
        allow_empty=True,
        max_length=20,
    )


class SceneContinuitySerializer(serializers.ModelSerializer):
    class Meta:
        model = SceneContinuity
        fields = (
            "transition_from_previous",
            "location",
            "location_source",
            "time_context",
            "atmosphere_cues",
            "continuity_character_ids",
            "uncertain_character_ids",
            "source_provenance",
        )
        read_only_fields = fields


class StoryboardWriteSerializer(
    StrictProjectFieldsMixin,
    serializers.Serializer,
):
    """Validated write serializer for creating an empty or planned storyboard."""

    title = serializers.CharField(required=False, max_length=160)
    story_text = serializers.CharField(
        required=False,
        allow_blank=False,
        trim_whitespace=False,
        write_only=True,
    )
    scene_count = serializers.IntegerField(required=False, min_value=1)
    target_duration_seconds = serializers.FloatField(
        required=False,
        min_value=0,
    )
    source_reference = serializers.JSONField(required=False)

    def validate_target_duration_seconds(self, value):
        if not math.isfinite(value) or value <= 0:
            raise serializers.ValidationError(
                "Target duration must be a positive finite number of seconds."
            )
        return value

    def validate_source_reference(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("Must be a JSON object.")
        try:
            validate_json_object(value, "source_reference")
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return value

    def validate(self, attrs):
        if "story_text" not in attrs and "title" not in attrs:
            raise serializers.ValidationError(
                {"story_text": "Provide story text or a storyboard title."}
            )
        if "story_text" not in attrs and any(
            field in attrs
            for field in ("scene_count", "target_duration_seconds", "source_reference")
        ):
            raise serializers.ValidationError(
                {"story_text": "These fields require story text."}
            )
        return attrs


class StoryboardImportSerializer(StrictProjectFieldsMixin, serializers.Serializer):
    file = serializers.FileField()
    title = serializers.CharField(required=False, max_length=160)
    scene_count = serializers.IntegerField(required=False, min_value=1)
    target_duration_seconds = serializers.FloatField(required=False, min_value=0)

    def validate_file(self, value):
        max_bytes = min(
            MAX_UPLOAD_BYTES,
            settings.VISIONFORGE_MAX_ASSET_BYTES,
        )
        if value.size <= 0:
            raise serializers.ValidationError("The uploaded file is empty.")
        if value.size > max_bytes:
            raise serializers.ValidationError(
                f"The uploaded file exceeds the {max_bytes} byte limit."
            )
        return value

    def validate_target_duration_seconds(self, value):
        if not math.isfinite(value) or value <= 0:
            raise serializers.ValidationError(
                "Target duration must be a positive finite number of seconds."
            )
        return value


class StoryboardPatchSerializer(StrictProjectFieldsMixin, serializers.Serializer):
    expected_version = serializers.IntegerField(min_value=1)
    title = serializers.CharField(required=False, max_length=160)
    source_reference = serializers.JSONField(required=False)
    requested_duration_seconds = serializers.FloatField(required=False, min_value=0)
    visual_bible = serializers.JSONField(required=False)

    def validate_visual_bible(self, value):
        try:
            validate_json_object(value, "visual_bible")
            return validate_visual_bible(value)
        except (DjangoValidationError, ValueError) as exc:
            if isinstance(exc, DjangoValidationError):
                detail = exc.messages
            else:
                detail = str(exc)
            raise serializers.ValidationError(detail) from exc

    def validate_source_reference(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("Must be a JSON object.")
        try:
            validate_json_object(value, "source_reference")
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return value

    def validate_requested_duration_seconds(self, value):
        if not math.isfinite(value) or value <= 0:
            raise serializers.ValidationError(
                "Duration must be a positive finite number of seconds."
            )
        return value


class SceneSerializer(serializers.ModelSerializer):
    """Read-only representation of a storyboard scene."""

    character_links = SceneCharacterSerializer(many=True, read_only=True)
    dialogue_segments = DialogueSegmentSerializer(many=True, read_only=True)
    continuity = SceneContinuitySerializer(read_only=True)

    class Meta:
        model = Scene
        fields = (
            "id",
            "storyboard",
            "position",
            "title",
            "original_excerpt",
            "visual_description",
            "scene_description",
            "image_prompt",
            "narration_text",
            "planned_duration_ms",
            "approval_status",
            "generation_status",
            "image_asset",
            "settings",
            "character_links",
            "dialogue_segments",
            "continuity",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields


class SceneWriteSerializer(
    StrictProjectFieldsMixin,
    serializers.ModelSerializer,
):
    """Validated write serializer for creating and updating scenes."""

    planned_duration_ms = serializers.IntegerField(min_value=1, required=False)
    approval_status = serializers.ChoiceField(
        choices=Scene.ApprovalStatus.choices,
        required=False,
    )

    class Meta:
        model = Scene
        fields = (
            "title",
            "visual_description",
            "scene_description",
            "image_prompt",
            "narration_text",
            "planned_duration_ms",
            "approval_status",
            "settings",
        )

    def validate_settings(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("Must be a JSON object.")
        try:
            validate_json_object(value, "settings")
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc

        unknown_keys = set(value) - set(_SCENE_SETTINGS_V1)
        if unknown_keys:
            raise serializers.ValidationError(
                f"Unsupported keys: {', '.join(sorted(unknown_keys))}."
            )

        errors = {
            key: "Invalid value."
            for key, validator in _SCENE_SETTINGS_V1.items()
            if key in value and not validator(value[key])
        }
        if errors:
            raise serializers.ValidationError(errors)
        return value


class ScenePatchSerializer(SceneWriteSerializer):
    expected_version = serializers.IntegerField(min_value=1, write_only=True)
    dialogue_segments = DialogueSegmentWriteSerializer(
        many=True,
        required=False,
        max_length=300,
    )

    class Meta(SceneWriteSerializer.Meta):
        fields = SceneWriteSerializer.Meta.fields + (
            "expected_version",
            "dialogue_segments",
        )


class StoryboardSceneOrderSerializer(StrictProjectFieldsMixin, serializers.Serializer):
    expected_version = serializers.IntegerField(min_value=1)
    scene_ids = serializers.ListField(
        child=serializers.UUIDField(),
        allow_empty=True,
    )


class StoryboardDetailSerializer(StoryboardSerializer):
    scenes = SceneSerializer(many=True, read_only=True)
    character_references = CharacterReferenceSerializer(many=True, read_only=True)
    versions = StoryboardVersionSerializer(many=True, read_only=True)

    class Meta(StoryboardSerializer.Meta):
        fields = StoryboardSerializer.Meta.fields + (
            "story_text",
            "source_reference",
            "metadata",
            "approved_at",
            "scenes",
            "character_references",
            "versions",
        )
        read_only_fields = fields


class PromptRevisionWriteSerializer(StrictProjectFieldsMixin, serializers.ModelSerializer):
    positive_text = serializers.CharField(trim_whitespace=False)
    negative_text = serializers.CharField(
        required=False,
        allow_blank=True,
        trim_whitespace=False,
    )

    class Meta:
        model = PromptRevision
        fields = (
            "positive_text",
            "negative_text",
            "parameters",
            "parameters_schema_version",
        )
        read_only_fields = ("parameters_schema_version",)

    def validate_parameters(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("Must be a JSON object.")
        try:
            validate_prompt_parameters(value, 1)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        except AttributeError as exc:
            raise serializers.ValidationError(
                {"parameters": ["Invalid parameters."]}
            ) from exc
        return value


class PromptRevisionSerializer(serializers.ModelSerializer):
    class Meta:
        model = PromptRevision
        fields = (
            "id",
            "revision",
            "positive_text",
            "negative_text",
            "parameters",
            "parameters_schema_version",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields
