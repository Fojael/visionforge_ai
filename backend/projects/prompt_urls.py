from django.urls import path

from .views import PromptRevisionDetailView

urlpatterns = [
    path(
        "<uuid:prompt_id>/",
        PromptRevisionDetailView.as_view(),
        name="prompt-revision-detail",
    ),
]
