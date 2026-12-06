from django.urls import path

from .views import SceneDetailView, ScenePromptRevisionListCreateView

urlpatterns = [
    path("<uuid:scene_id>/", SceneDetailView.as_view(), name="scene-detail"),
    path(
        "<uuid:scene_id>/prompts/",
        ScenePromptRevisionListCreateView.as_view(),
        name="scene-prompt-list-create",
    ),
]
