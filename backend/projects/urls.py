from django.urls import path

from .views import (
    ProjectDetailView,
    ProjectListCreateView,
    StoryboardListCreateView,
)

urlpatterns = [
    path("", ProjectListCreateView.as_view(), name="project-list-create"),
    path("<uuid:project_id>/", ProjectDetailView.as_view(), name="project-detail"),
    path(
        "<uuid:project_id>/storyboards/",
        StoryboardListCreateView.as_view(),
        name="project-storyboard-list-create",
    ),
]
