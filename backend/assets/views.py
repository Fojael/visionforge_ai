from django.http import Http404
from rest_framework import serializers
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from projects.models import VideoProject

from .models import MediaAsset
from .serializers import MediaAssetMetadataSerializer


class AssetPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class ProjectAssetListView(APIView):
    permission_classes = (IsAuthenticated,)

    def get(self, request, project_id):
        project = VideoProject.objects.filter(
            pk=project_id,
            owner=request.user,
            deleted_at__isnull=True,
        ).first()
        if project is None:
            raise Http404

        queryset = MediaAsset.objects.filter(project=project)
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


class AssetDetailView(APIView):
    permission_classes = (IsAuthenticated,)

    def get(self, request, asset_id):
        asset = (
            MediaAsset.objects.select_related("project")
            .filter(
                pk=asset_id,
                project__owner=request.user,
                project__deleted_at__isnull=True,
            )
            .first()
        )
        if asset is None:
            raise Http404
        return Response(MediaAssetMetadataSerializer(asset).data)
