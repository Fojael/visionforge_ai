from collections.abc import Mapping

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from common.models import validate_json_object
from .models import PromptRevision, Scene, Storyboard, VideoProject
from .validators import _is_int_in_range, validate_prompt_parameters

_PROJECT_SETTINGS_V1 = {
    "aspect_ratio": lambda item: isinstance(item, str)
    and item in {"16:9", "9:16", "1:1", "4:3", "3:4"},
    "target_duration_seconds": lambda item: _is_int_in_range(item, 1, 300),
    "width": lambda item: _is_int_in_range(item, 256, 3840),
    "height": lambda item: _is_int_in_range(item, 256, 2160),
    "frame_rate": lambda item: type(item) is int
    and item in {24, 25, 30, 50, 60},
}

_SCENE_SETTINGS_V1 = {
    "transition": lambda item: isinstance(item, str)
    and item in {"cut", "fade", "dissolve"},
    "transition_duration_ms": lambda item: _is_int_in_range(item, 0, 5000),
    "visual_style": lambda item: isinstance(item, str) and len(item) <= 120,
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
            "created_at",
            "updated_at",
        )
        read_only_fields = fields


class StoryboardWriteSerializer(
    StrictProjectFieldsMixin,
    serializers.ModelSerializer,
):
    """Validated write serializer for creating a storyboard revision."""

    class Meta:
        model = Storyboard
        fields = ("title",)


class SceneSerializer(serializers.ModelSerializer):
    """Read-only representation of a storyboard scene."""

    class Meta:
        model = Scene
        fields = (
            "id",
            "storyboard",
            "position",
            "title",
            "visual_description",
            "narration_text",
            "planned_duration_ms",
            "settings",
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

    class Meta:
        model = Scene
        fields = (
            "title",
            "visual_description",
            "narration_text",
            "planned_duration_ms",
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
