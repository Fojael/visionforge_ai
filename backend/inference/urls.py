from django.urls import path

from .views import (
    LocalDeploymentListView,
    LocalImageAvailabilityView,
    LocalProviderListView,
)

urlpatterns = [
    path("providers/", LocalProviderListView.as_view(), name="inference-provider-list"),
    path("deployments/", LocalDeploymentListView.as_view(), name="inference-deployment-list"),
    path(
        "local-image/availability/",
        LocalImageAvailabilityView.as_view(),
        name="local-image-availability",
    ),
]
