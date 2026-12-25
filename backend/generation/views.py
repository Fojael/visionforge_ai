from django.core.exceptions import PermissionDenied, ValidationError as DjangoValidationError
from django.http import Http404
from rest_framework import serializers, status
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from inference.models import ProviderModel
from projects.models import PromptRevision, Scene, VideoProject

from .models import PipelineJob
from .serializers import GenerationJobStatusSerializer, GenerationJobSubmitSerializer
from .services import cancel_job, retry_job, submit_generation_job


class GenerationJobPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


def _raise_drf_validation(exc):
    if hasattr(exc, "message_dict"):
        raise serializers.ValidationError(exc.message_dict) from exc
    raise serializers.ValidationError(exc.messages) from exc


class ProjectGenerationJobListCreateView(APIView):
    permission_classes = (IsAuthenticated,)

    def get(self, request, project_id):
        project = VideoProject.objects.filter(
            pk=project_id,
            owner=request.user,
            deleted_at__isnull=True,
        ).first()
        if project is None:
            raise Http404

        queryset = (
            PipelineJob.objects.filter(
                project=project,
                job_type=PipelineJob.Type.GENERATION,
            )
            .select_related("generation_details")
            .prefetch_related("events", "generation_details__clips")
            .order_by("-created_at", "id")
        )
        paginator = GenerationJobPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        return paginator.get_paginated_response(
            GenerationJobStatusSerializer(page, many=True).data
        )

    def post(self, request, project_id):
        project = VideoProject.objects.filter(
            pk=project_id,
            owner=request.user,
            deleted_at__isnull=True,
        ).first()
        if project is None:
            raise Http404

        serializer = GenerationJobSubmitSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            job, _details, replay = submit_generation_job(
                project_id=project.pk,
                requester=request.user,
                prompt_revision_id=data["prompt_revision_id"],
                provider_model_id=data.get("provider_model_id"),
                mode=data["mode"],
                scene_id=data.get("scene_id"),
                settings_snapshot=data.get("settings_snapshot"),
                paid_usage_authorized=data.get("paid_usage_authorized", False),
                idempotency_key=request.headers.get("Idempotency-Key"),
            )
        except PermissionDenied as exc:
            raise Http404 from exc
        except (
            PromptRevision.DoesNotExist,
            ProviderModel.DoesNotExist,
            Scene.DoesNotExist,
        ) as exc:
            raise serializers.ValidationError({"detail": "Referenced resource was not found."}) from exc
        except DjangoValidationError as exc:
            _raise_drf_validation(exc)

        job = (
            PipelineJob.objects.select_related("generation_details")
            .prefetch_related("events", "generation_details__clips")
            .get(pk=job.pk)
        )
        return Response(
            GenerationJobStatusSerializer(job).data,
            status=status.HTTP_200_OK if replay else status.HTTP_201_CREATED,
        )


class GenerationJobDetailView(APIView):
    permission_classes = (IsAuthenticated,)

    def get(self, request, job_id):
        job = (
            PipelineJob.objects.select_related("generation_details", "project")
            .prefetch_related("events", "generation_details__clips")
            .filter(
                pk=job_id,
                job_type=PipelineJob.Type.GENERATION,
                project__owner=request.user,
                project__deleted_at__isnull=True,
            )
            .first()
        )
        if job is None:
            raise Http404
        return Response(GenerationJobStatusSerializer(job).data)


class GenerationJobCancelView(APIView):
    permission_classes = (IsAuthenticated,)

    def post(self, request, job_id):
        job = PipelineJob.objects.filter(
            pk=job_id,
            job_type=PipelineJob.Type.GENERATION,
            project__owner=request.user,
            project__deleted_at__isnull=True,
        ).first()
        if job is None:
            raise Http404
        try:
            cancel_job(job.pk, request.user)
        except PermissionDenied as exc:
            raise Http404 from exc
        except DjangoValidationError as exc:
            _raise_drf_validation(exc)

        job = (
            PipelineJob.objects.select_related("generation_details")
            .prefetch_related("events", "generation_details__clips")
            .get(pk=job.pk)
        )
        return Response(GenerationJobStatusSerializer(job).data)


class GenerationJobRetryView(APIView):
    permission_classes = (IsAuthenticated,)

    def post(self, request, job_id):
        job = PipelineJob.objects.filter(
            pk=job_id,
            job_type=PipelineJob.Type.GENERATION,
            project__owner=request.user,
            project__deleted_at__isnull=True,
        ).first()
        if job is None:
            raise Http404
        paid_usage_authorized = request.data.get("paid_usage_authorized", False)
        try:
            retried = retry_job(
                job.pk,
                request.user,
                paid_usage_authorized=paid_usage_authorized,
                idempotency_key=request.headers.get("Idempotency-Key"),
            )
        except PermissionDenied as exc:
            raise Http404 from exc
        except DjangoValidationError as exc:
            _raise_drf_validation(exc)

        retried = (
            PipelineJob.objects.select_related("generation_details")
            .prefetch_related("events", "generation_details__clips")
            .get(pk=retried.pk)
        )
        return Response(
            GenerationJobStatusSerializer(retried).data,
            status=status.HTTP_201_CREATED,
        )
