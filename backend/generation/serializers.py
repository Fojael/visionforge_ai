from rest_framework import serializers

from assets.models import GeneratedClip
from .models import GenerationJob, JobEvent, PipelineJob
from projects.serializers import StrictProjectFieldsMixin


class JobEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = JobEvent
        fields = ("id", "event_type", "message", "level", "progress", "created_at")
        read_only_fields = fields


class GenerationJobSubmitSerializer(serializers.Serializer):
    prompt_revision_id = serializers.UUIDField()
    provider_model_id = serializers.UUIDField(required=False, allow_null=True)
    mode = serializers.ChoiceField(
        choices=GenerationJob.Mode.choices,
        default=GenerationJob.Mode.TEXT_TO_VIDEO,
    )
    scene_id = serializers.UUIDField(required=False, allow_null=True)
    settings_snapshot = serializers.JSONField(required=False, default=dict)
    paid_usage_authorized = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        unknown = set(self.initial_data.keys()) - set(self.fields.keys())
        if unknown:
            raise serializers.ValidationError(
                {field: "Unknown field." for field in sorted(unknown)}
            )
        return attrs


class SceneImageGenerationRequestSerializer(
    StrictProjectFieldsMixin,
    serializers.Serializer,
):
    prompt_revision_id = serializers.UUIDField()
    provider_model_id = serializers.UUIDField(required=False, allow_null=True)
    settings_snapshot = serializers.JSONField(required=False, default=dict)
    paid_usage_authorized = serializers.BooleanField(required=False, default=False)

    def validate_settings_snapshot(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("Must be a JSON object.")
        return value


class SceneImageBatchRequestSerializer(SceneImageGenerationRequestSerializer):
    scene_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        allow_empty=False,
        max_length=200,
    )

    def validate_scene_ids(self, value):
        if len(value) != len(set(value)):
            raise serializers.ValidationError("Scene IDs must be unique.")
        return value


class SceneImageReviewSerializer(
    StrictProjectFieldsMixin,
    serializers.Serializer,
):
    expected_version = serializers.IntegerField(min_value=1)
    decision = serializers.ChoiceField(choices=("approve", "reject"))


class GeneratedSceneImageSerializer(serializers.ModelSerializer):
    asset_id = serializers.UUIDField(read_only=True)
    asset_status = serializers.CharField(source="asset.status", read_only=True)
    generation_job_id = serializers.UUIDField(read_only=True)
    reviewed_by_id = serializers.UUIDField(read_only=True, allow_null=True)
    effective_prompt = serializers.SerializerMethodField()

    class Meta:
        model = GeneratedClip
        fields = (
            "id",
            "generation_job_id",
            "asset_id",
            "asset_status",
            "take_number",
            "width",
            "height",
            "review_status",
            "is_selected",
            "reviewed_by_id",
            "effective_prompt",
            "created_at",
            "reviewed_at",
        )
        read_only_fields = fields

    def get_effective_prompt(self, obj):
        details = obj.generation_job
        return details.resolved_prompt or details.prompt_revision.positive_text


class GenerationJobStatusSerializer(serializers.ModelSerializer):
    project_id = serializers.UUIDField(read_only=True)
    mode = serializers.CharField(source="generation_details.mode", read_only=True)
    prompt_revision_id = serializers.UUIDField(
        source="generation_details.prompt_revision_id", read_only=True
    )
    provider_model_id = serializers.UUIDField(
        source="generation_details.provider_model_id", read_only=True
    )
    scene_id = serializers.UUIDField(
        source="generation_details.scene_id", read_only=True
    )
    effective_prompt = serializers.SerializerMethodField()
    events = JobEventSerializer(many=True, read_only=True)
    output_asset_ids = serializers.SerializerMethodField()

    class Meta:
        model = PipelineJob
        fields = (
            "id",
            "project_id",
            "job_type",
            "status",
            "progress",
            "attempt_count",
            "error_code",
            "error_message",
            "mode",
            "prompt_revision_id",
            "provider_model_id",
            "scene_id",
            "effective_prompt",
            "output_asset_ids",
            "events",
            "started_at",
            "completed_at",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields

    def get_output_asset_ids(self, obj):
        details = getattr(obj, "generation_details", None)
        if details is None:
            return []
        return [str(asset_id) for asset_id in details.clips.values_list("asset_id", flat=True)]

    def get_effective_prompt(self, obj):
        details = getattr(obj, "generation_details", None)
        if details is None:
            return ""
        return details.resolved_prompt or details.prompt_revision.positive_text
