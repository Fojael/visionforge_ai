from django.urls import path

from .views import ProjectGenerationJobListCreateView

urlpatterns = [
    path(
        "<uuid:project_id>/generation-jobs/",
        ProjectGenerationJobListCreateView.as_view(),
        name="project-generation-job-list-create",
    ),
]
