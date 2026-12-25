from django.urls import path

from .views import LocalDeploymentListView, LocalProviderListView

urlpatterns = [
    path("providers/", LocalProviderListView.as_view(), name="inference-provider-list"),
    path("deployments/", LocalDeploymentListView.as_view(), name="inference-deployment-list"),
]
