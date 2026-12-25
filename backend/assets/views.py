from django.core.exceptions import PermissionDenied, ValidationError as DjangoValidationError
from django.http import Http404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from projects.models import VideoProject

from .models import MediaAsset
from .serializers import MediaAssetMetadataSerializer, MediaAssetUploadSerializer
from .services import (
    create_quarantined_upload,
    inspect_quarantined_asset,
    publish_ready_asset,
)


class AssetPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class ProjectAssetListView(APIView):
    permission_classes = (IsAuthenticated,)
    parser_classes = (MultiPartParser,)

    def get(self, request, project_id):
        project = VideoProject.objects.filter(
            pk=project_id,
            owner=request.user,
            deleted_at__isnull=True,
        ).first()
        if project is None:
            raise Http404

        queryset = MediaAsset.objects.filter(
            project=project,
            deleted_at__isnull=True,
        ).exclude(status=MediaAsset.Status.DELETED)
        kind = request.query_params.get("kind")
        if kind is not None:
            if kind not in MediaAsset.Kind.values:
                raise serializers.ValidationError(
                    {"kind": "Invalid asset kind filter."}
                )
            queryset = queryset.filter(kind=kind)

        asset_status = request.query_params.get("status")
        if asset_status is not None:
            if asset_status not in MediaAsset.Status.values:
                raise serializers.ValidationError(
                    {"status": "Invalid asset status filter."}
                )
            queryset = queryset.filter(status=asset_status)

        queryset = queryset.order_by("-created_at", "id")
        paginator = AssetPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = MediaAssetMetadataSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    def post(self, request, project_id):
        data_keys = set(request.data.keys())
        file_keys = set(request.FILES.keys())
        unknown_fields = (data_keys | file_keys) - {"file", "kind"}
        if unknown_fields:
            raise serializers.ValidationError(
                {field: "Unknown field." for field in sorted(unknown_fields)}
            )
        if len(request.FILES.getlist("file")) != 1:
            raise serializers.ValidationError(
                {"file": "Exactly one file upload is required."}
            )
        if len(request.data.getlist("kind")) != 1:
            raise serializers.ValidationError(
                {"kind": "Exactly one kind value is required."}
            )
        if any(key != "file" for key in request.FILES.keys()):
            raise serializers.ValidationError(
                {"file": "Additional uploaded files are not allowed."}
            )

        project = VideoProject.objects.filter(
            pk=project_id,
            owner=request.user,
        ).first()
        if project is None:
            raise Http404
        if project.deleted_at is not None or (
            project.retention_until is not None
            and project.retention_until <= timezone.now()
        ):
            raise Http404
        if project.status == VideoProject.Status.ARCHIVED:
            return Response(
                {"project": "Uploads are not allowed for archived projects."},
                status=409,
            )
        if project.status not in {
            VideoProject.Status.DRAFT,
            VideoProject.Status.ACTIVE,
        }:
            raise serializers.ValidationError(
                {"project": "Uploads are not allowed for this project status."}
            )

        upload_serializer = MediaAssetUploadSerializer(data=request.data)
        upload_serializer.is_valid(raise_exception=True)

        try:
            asset = create_quarantined_upload(
                project_id,
                request.user,
                upload_serializer.validated_data["file"],
                upload_serializer.validated_data["kind"],
                idempotency_key=request.headers.get("Idempotency-Key"),
            )
        except PermissionDenied as exc:
            raise Http404 from exc
        except DjangoValidationError as exc:
            if hasattr(exc, "message_dict"):
                raise serializers.ValidationError(exc.message_dict) from exc
            raise serializers.ValidationError(exc.messages) from exc

        replay = getattr(asset, "_upload_replay", False)
        return Response(
            MediaAssetMetadataSerializer(asset).data,
            status=200 if replay else 201,
        )


class AssetDetailView(APIView):
    permission_classes = (IsAuthenticated,)

    def get(self, request, asset_id):
        asset = (
            MediaAsset.objects.select_related("project")
            .filter(
                pk=asset_id,
                project__owner=request.user,
                project__deleted_at__isnull=True,
                deleted_at__isnull=True,
            )
            .exclude(status=MediaAsset.Status.DELETED)
            .first()
        )
        if asset is None:
            raise Http404
        return Response(MediaAssetMetadataSerializer(asset).data)


class AssetVerificationView(APIView):
    permission_classes = (IsAuthenticated,)

    def post(self, request, asset_id):
        asset = MediaAsset.objects.filter(
            pk=asset_id,
            project__owner=request.user,
            project__deleted_at__isnull=True,
            deleted_at__isnull=True,
        ).first()
        if asset is None:
            raise Http404
        try:
            verified = inspect_quarantined_asset(asset.pk)
        except DjangoValidationError as exc:
            if hasattr(exc, "message_dict"):
                raise serializers.ValidationError(exc.message_dict) from exc
            raise serializers.ValidationError(exc.messages) from exc
        return Response(MediaAssetMetadataSerializer(verified).data)


class AssetPublicationView(APIView):
    permission_classes = (IsAuthenticated,)

    def post(self, request, asset_id):
        asset = MediaAsset.objects.filter(
            pk=asset_id,
            project__owner=request.user,
            project__deleted_at__isnull=True,
            deleted_at__isnull=True,
        ).first()
        if asset is None:
            raise Http404
        try:
            published = publish_ready_asset(asset.pk)
        except DjangoValidationError as exc:
            if hasattr(exc, "message_dict"):
                raise serializers.ValidationError(exc.message_dict) from exc
            raise serializers.ValidationError(exc.messages) from exc
        return Response(MediaAssetMetadataSerializer(published).data)
