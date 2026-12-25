from django.urls import include, path

from .views import HealthCheckView

urlpatterns = [
    path("health/", HealthCheckView.as_view(), name="health"),
    path("auth/", include("accounts.auth_urls")),
    path("accounts/", include("accounts.urls")),
    path("", include("assets.urls")),
    path("projects/", include("projects.urls")),
    path("projects/", include("generation.project_urls")),
    path("generation-jobs/", include("generation.urls")),
    path("inference/", include("inference.urls")),
    path("storyboards/", include("projects.storyboard_urls")),
    path("scenes/", include("projects.scene_urls")),
    path("prompts/", include("projects.prompt_urls")),
]
