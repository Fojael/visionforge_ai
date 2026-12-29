from django.urls import path

from .views import (
    ProjectGenerationJobListCreateView,
    SceneGeneratedImageHistoryView,
    SceneGeneratedImageReviewView,
    SceneImageBatchGenerationView,
    SceneImageGenerationView,
)

urlpatterns = [
    path(
        "<uuid:project_id>/storyboards/<uuid:storyboard_id>/image-jobs/batch/",
        SceneImageBatchGenerationView.as_view(),
        name="storyboard-scene-image-batch",
    ),
    path(
        "<uuid:project_id>/storyboards/<uuid:storyboard_id>/scenes/<uuid:scene_id>/image-jobs/",
        SceneImageGenerationView.as_view(),
        name="storyboard-scene-image-generate",
    ),
    path(
        "<uuid:project_id>/storyboards/<uuid:storyboard_id>/scenes/<uuid:scene_id>/images/",
        SceneGeneratedImageHistoryView.as_view(),
        name="storyboard-scene-image-history",
    ),
    path(
        "<uuid:project_id>/storyboards/<uuid:storyboard_id>/scenes/<uuid:scene_id>/images/<uuid:clip_id>/review/",
        SceneGeneratedImageReviewView.as_view(),
        name="storyboard-scene-image-review",
    ),
    path(
        "<uuid:project_id>/generation-jobs/",
        ProjectGenerationJobListCreateView.as_view(),
        name="project-generation-job-list-create",
    ),
]
