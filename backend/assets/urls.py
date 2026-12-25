from django.urls import path

from .views import (
    AssetDetailView,
    AssetPublicationView,
    AssetVerificationView,
    ProjectAssetListView,
)

urlpatterns = [
    path(
        "projects/<uuid:project_id>/assets/",
        ProjectAssetListView.as_view(),
        name="project-asset-list",
    ),
    path(
        "assets/<uuid:asset_id>/",
        AssetDetailView.as_view(),
        name="asset-detail",
    ),
    path(
        "assets/<uuid:asset_id>/verify/",
        AssetVerificationView.as_view(),
        name="asset-verify",
    ),
    path(
        "assets/<uuid:asset_id>/publish/",
        AssetPublicationView.as_view(),
        name="asset-publish",
    ),
]
