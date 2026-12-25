from django.urls import path

from .views import (
    GenerationJobCancelView,
    GenerationJobDetailView,
    GenerationJobRetryView,
)

urlpatterns = [
    path("<uuid:job_id>/", GenerationJobDetailView.as_view(), name="generation-job-detail"),
    path("<uuid:job_id>/cancel/", GenerationJobCancelView.as_view(), name="generation-job-cancel"),
    path("<uuid:job_id>/retry/", GenerationJobRetryView.as_view(), name="generation-job-retry"),
]
