from django.urls import path

from .views import (
    ProjectDetailView,
    ProjectListCreateView,
    ProjectScenePlanningView,
    ProjectStoryboardCharacterDetailView,
    ProjectStoryboardDetailView,
    ProjectStoryboardSceneDetailView,
    ProjectStoryboardSceneOrderView,
    ProjectStoryboardImportView,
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
    path(
        "<uuid:project_id>/storyboards/import/",
        ProjectStoryboardImportView.as_view(),
        name="project-storyboard-import",
    ),
    path(
        "<uuid:project_id>/scene-plan/",
        ProjectScenePlanningView.as_view(),
        name="project-scene-plan",
    ),
    path(
        "<uuid:project_id>/storyboards/<uuid:storyboard_id>/",
        ProjectStoryboardDetailView.as_view(),
        name="project-storyboard-detail",
    ),
    path(
        "<uuid:project_id>/storyboards/<uuid:storyboard_id>/characters/<str:character_id>/",
        ProjectStoryboardCharacterDetailView.as_view(),
        name="project-storyboard-character-detail",
    ),
    path(
        "<uuid:project_id>/storyboards/<uuid:storyboard_id>/scenes/order/",
        ProjectStoryboardSceneOrderView.as_view(),
        name="project-storyboard-scene-order",
    ),
    path(
        "<uuid:project_id>/storyboards/<uuid:storyboard_id>/scenes/<uuid:scene_id>/",
        ProjectStoryboardSceneDetailView.as_view(),
        name="project-storyboard-scene-detail",
    ),
]
