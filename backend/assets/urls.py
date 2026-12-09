from django.urls import path

from .views import AssetDetailView, ProjectAssetListView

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
]
