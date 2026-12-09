from rest_framework import serializers

from .models import MediaAsset


class MediaAssetMetadataSerializer(serializers.ModelSerializer):
    project_id = serializers.UUIDField(read_only=True)

    class Meta:
        model = MediaAsset
        fields = (
            "id",
            "project_id",
            "kind",
            "origin",
            "status",
            "original_filename",
            "size_bytes",
            "verified_mime_type",
            "created_at",
            "updated_at",
            "verified_at",
        )
        read_only_fields = fields

    def to_representation(self, instance):
        representation = super().to_representation(instance)
        if not instance.verified_mime_type:
            representation.pop("verified_mime_type")
        return representation
