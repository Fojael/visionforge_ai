from rest_framework import serializers

from .models import AIProvider, ProviderModel
from .services import get_deployment_availability


class AIProviderSerializer(serializers.ModelSerializer):
    class Meta:
        model = AIProvider
        fields = (
            "id",
            "name",
            "slug",
            "adapter_key",
            "execution_mode",
            "cost_policy",
            "is_active",
        )
        read_only_fields = fields


class ProviderModelSerializer(serializers.ModelSerializer):
    provider_slug = serializers.CharField(source="provider.slug", read_only=True)
    execution_mode = serializers.CharField(source="provider.execution_mode", read_only=True)
    cost_policy = serializers.CharField(source="provider.cost_policy", read_only=True)
    model_name = serializers.CharField(source="model_version.model.name", read_only=True)
    model_version = serializers.CharField(source="model_version.version", read_only=True)
    supported_tasks = serializers.JSONField(source="model_version.supported_tasks", read_only=True)
    minimum_vram_mb = serializers.IntegerField(source="model_version.minimum_vram_mb", read_only=True)
    available = serializers.SerializerMethodField()
    availability_code = serializers.SerializerMethodField()
    availability_reason = serializers.SerializerMethodField()

    class Meta:
        model = ProviderModel
        fields = (
            "id",
            "provider_slug",
            "execution_mode",
            "cost_policy",
            "model_name",
            "model_version",
            "external_model_id",
            "supported_tasks",
            "minimum_vram_mb",
            "is_enabled",
            "available",
            "availability_code",
            "availability_reason",
        )
        read_only_fields = fields

    def _availability(self, obj):
        cache = getattr(self, "_availability_cache", None)
        if cache is None:
            cache = self._availability_cache = {}
        if obj.pk not in cache:
            cache[obj.pk] = get_deployment_availability(obj)
        return cache[obj.pk]

    def get_available(self, obj):
        return self._availability(obj)[0]

    def get_availability_code(self, obj):
        return self._availability(obj)[1]

    def get_availability_reason(self, obj):
        return self._availability(obj)[2]
