from pathlib import PurePosixPath

from rest_framework import serializers

from django.conf import settings

from .models import MediaAsset
from .services import UPLOAD_KIND_MAX_BYTES


class MediaAssetUploadSerializer(serializers.Serializer):
    file = serializers.FileField()
    kind = serializers.ChoiceField(choices=MediaAsset.Kind.values)

    def validate(self, attrs):
        uploaded_file = attrs["file"]
        kind = attrs["kind"]
        size_bytes = getattr(uploaded_file, "size", 0)
        effective_limit = min(
            UPLOAD_KIND_MAX_BYTES[kind],
            settings.VISIONFORGE_MAX_ASSET_BYTES,
        )
        if not size_bytes:
            raise serializers.ValidationError({"file": "Upload is empty."})
        if size_bytes > effective_limit:
            raise serializers.ValidationError(
                {"file": "Upload exceeds the size limit for this asset kind."}
            )

        filename = str(getattr(uploaded_file, "name", "")).replace("\\", "/").rsplit("/", 1)[-1]
        allowed_extensions = {
            MediaAsset.Kind.IMAGE: {".jpg", ".jpeg", ".png", ".webp"},
            MediaAsset.Kind.VIDEO: {".mp4", ".mov", ".webm", ".mkv"},
            MediaAsset.Kind.AUDIO: {".mp3", ".wav", ".ogg", ".flac", ".m4a"},
            MediaAsset.Kind.SUBTITLE: {".srt", ".vtt"},
            MediaAsset.Kind.DOCUMENT: {".txt", ".epub", ".pdf", ".cbz"},
        }
        if PurePosixPath(filename).suffix.lower() not in allowed_extensions[kind]:
            raise serializers.ValidationError(
                {"file": "File extension is not allowed for this asset kind."}
            )
        return attrs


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
            "published_at",
        )
        read_only_fields = fields

    def to_representation(self, instance):
        representation = super().to_representation(instance)
        if not instance.verified_mime_type:
            representation.pop("verified_mime_type")
        if instance.published_at is None:
            representation.pop("published_at")
        return representation
