from django.urls import path

from .views import SceneListCreateView, StoryboardDetailView

urlpatterns = [
    path(
        "<uuid:storyboard_id>/",
        StoryboardDetailView.as_view(),
        name="storyboard-detail",
    ),
    path(
        "<uuid:storyboard_id>/scenes/",
        SceneListCreateView.as_view(),
        name="storyboard-scene-list-create",
    ),
]
