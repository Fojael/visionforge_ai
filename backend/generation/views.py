import hashlib

from django.core.exceptions import PermissionDenied, ValidationError as DjangoValidationError
from django.http import Http404
from rest_framework import serializers, status
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from inference.models import ProviderModel
from projects.models import PromptRevision, Scene, Storyboard, VideoProject
from assets.models import GeneratedClip

from .models import PipelineJob
from .serializers import (
    GeneratedSceneImageSerializer,
    GenerationJobStatusSerializer,
    GenerationJobSubmitSerializer,
    SceneImageBatchRequestSerializer,
    SceneImageGenerationRequestSerializer,
    SceneImageReviewSerializer,
)
from .services import (
    SceneImageGenerationConflict,
    cancel_job,
    retry_job,
    review_scene_generated_image,
    submit_generation_job,
)


class GenerationJobPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


def _raise_drf_validation(exc):
    if hasattr(exc, "message_dict"):
        raise serializers.ValidationError(exc.message_dict) from exc
    raise serializers.ValidationError(exc.messages) from exc


def _image_idempotency_key(user, value, scene_id=None):
    value = value.strip() if isinstance(value, str) else ""
    if not value or len(value) > 100:
        raise serializers.ValidationError(
            {
                "Idempotency-Key": (
                    "A 1-100 character Idempotency-Key header is required."
                )
            }
        )
    material = f"{user.pk}:{value}:{scene_id or 'batch'}"
    return "scene-image-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:64]


def _generation_job_response(job):
    job = (
        PipelineJob.objects.select_related(
            "generation_details",
            "generation_details__prompt_revision",
        )
        .prefetch_related("events", "generation_details__clips")
        .get(pk=job.pk)
    )
    return GenerationJobStatusSerializer(job).data


def _scene_generation_settings(scene, request_settings):
    settings_snapshot = dict(request_settings)
    project_settings = scene.storyboard.project.settings
    for dimension in ("width", "height"):
        if dimension not in settings_snapshot and dimension in project_settings:
            settings_snapshot[dimension] = project_settings[dimension]
    return settings_snapshot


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
            .select_related("generation_details", "generation_details__prompt_revision")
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
        except SceneImageGenerationConflict as exc:
            return Response(
                {"code": "scene_image_generation_in_progress", "detail": str(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        except DjangoValidationError as exc:
            _raise_drf_validation(exc)

        job = (
            PipelineJob.objects.select_related(
                "generation_details",
                "generation_details__prompt_revision",
            )
            .prefetch_related("events", "generation_details__clips")
            .get(pk=job.pk)
        )
        return Response(
            GenerationJobStatusSerializer(job).data,
            status=status.HTTP_200_OK if replay else status.HTTP_201_CREATED,
        )


class SceneImageGenerationView(APIView):
    permission_classes = (IsAuthenticated,)

    def post(self, request, project_id, storyboard_id, scene_id):
        scene = Scene.objects.filter(
            pk=scene_id,
            storyboard_id=storyboard_id,
            storyboard__project_id=project_id,
            storyboard__project__owner=request.user,
            storyboard__project__deleted_at__isnull=True,
        ).select_related("storyboard", "storyboard__project").first()
        if scene is None:
            raise Http404

        payload = SceneImageGenerationRequestSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        idempotency_key = _image_idempotency_key(
            request.user,
            request.headers.get("Idempotency-Key", ""),
            scene.pk,
        )
        data = payload.validated_data
        try:
            job, _details, replay = submit_generation_job(
                project_id=project_id,
                requester=request.user,
                prompt_revision_id=data["prompt_revision_id"],
                provider_model_id=data.get("provider_model_id"),
                mode="image_generation",
                scene_id=scene.pk,
                settings_snapshot=_scene_generation_settings(
                    scene,
                    data["settings_snapshot"],
                ),
                paid_usage_authorized=data["paid_usage_authorized"],
                idempotency_key=idempotency_key,
            )
        except SceneImageGenerationConflict as exc:
            return Response(
                {"code": "scene_image_generation_in_progress", "detail": str(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        except (
            PromptRevision.DoesNotExist,
            ProviderModel.DoesNotExist,
        ) as exc:
            raise serializers.ValidationError(
                {"detail": "Referenced resource was not found."}
            ) from exc
        except PermissionDenied as exc:
            raise Http404 from exc
        except DjangoValidationError as exc:
            if "provider_model_id" in getattr(exc, "message_dict", {}):
                return Response(
                    {
                        "code": "local_image_unavailable",
                        "detail": exc.messages,
                    },
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            _raise_drf_validation(exc)

        return Response(
            _generation_job_response(job),
            status=status.HTTP_200_OK if replay else status.HTTP_202_ACCEPTED,
        )


class SceneImageBatchGenerationView(APIView):
    permission_classes = (IsAuthenticated,)

    def post(self, request, project_id, storyboard_id):
        storyboard = Storyboard.objects.filter(
            pk=storyboard_id,
            project_id=project_id,
            project__owner=request.user,
            project__deleted_at__isnull=True,
        ).select_related("project").first()
        if storyboard is None:
            raise Http404

        payload = SceneImageBatchRequestSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        batch_key = _image_idempotency_key(
            request.user,
            request.headers.get("Idempotency-Key", ""),
        )
        scenes = Scene.objects.filter(storyboard=storyboard)
        requested_ids = data.get("scene_ids")
        if requested_ids is not None:
            scenes = scenes.filter(pk__in=requested_ids)
            if scenes.count() != len(requested_ids):
                raise serializers.ValidationError(
                    {"scene_ids": "Every scene must belong to this storyboard."}
                )
        scenes = list(
            scenes.select_related("storyboard", "storyboard__project").order_by(
                "position",
                "id",
            )
        )
        results = []
        deployment_unavailable = None
        deployment_id = data.get("provider_model_id")
        availability_checked = False
        for scene in scenes:
            if scene.approval_status != Scene.ApprovalStatus.APPROVED:
                results.append(
                    {
                        "scene_id": str(scene.pk),
                        "status": "skipped",
                        "code": "scene_not_approved",
                    }
                )
                continue
            data_key = _image_idempotency_key(
                request.user,
                batch_key,
                scene.pk,
            )
            try:
                job, details, replay = submit_generation_job(
                    project_id=project_id,
                    requester=request.user,
                    prompt_revision_id=data["prompt_revision_id"],
                    provider_model_id=deployment_id,
                    mode="image_generation",
                    scene_id=scene.pk,
                    settings_snapshot=_scene_generation_settings(
                        scene,
                        data["settings_snapshot"],
                    ),
                    paid_usage_authorized=data["paid_usage_authorized"],
                    idempotency_key=data_key,
                    _availability_checked=availability_checked,
                )
            except SceneImageGenerationConflict as exc:
                results.append(
                    {
                        "scene_id": str(scene.pk),
                        "status": "conflict",
                        "code": "scene_image_generation_in_progress",
                        "detail": str(exc),
                    }
                )
                continue
            except DjangoValidationError as exc:
                if "provider_model_id" in getattr(exc, "message_dict", {}):
                    deployment_unavailable = exc.messages
                    results.append(
                        {
                            "scene_id": str(scene.pk),
                            "status": "unavailable",
                            "code": "local_image_unavailable",
                            "detail": exc.messages,
                        }
                    )
                    break
                results.append(
                    {
                        "scene_id": str(scene.pk),
                        "status": "failed",
                        "code": "invalid_generation_request",
                        "detail": exc.messages,
                    }
                )
                continue
            except (PromptRevision.DoesNotExist, ProviderModel.DoesNotExist):
                raise serializers.ValidationError(
                    {"detail": "Referenced resource was not found."}
                )
            results.append(
                {
                    "scene_id": str(scene.pk),
                    "status": "replayed" if replay else "queued",
                    "job": _generation_job_response(job),
                }
            )
            deployment_id = details.provider_model_id
            if not replay:
                availability_checked = True

        if deployment_unavailable is not None:
            return Response(
                {
                    "code": "local_image_unavailable",
                    "detail": deployment_unavailable,
                    "results": results,
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response(
            {
                "storyboard_id": str(storyboard.pk),
                "results": results,
            },
            status=status.HTTP_202_ACCEPTED,
        )


class SceneGeneratedImageHistoryView(APIView):
    permission_classes = (IsAuthenticated,)

    def get(self, request, project_id, storyboard_id, scene_id):
        scene = Scene.objects.filter(
            pk=scene_id,
            storyboard_id=storyboard_id,
            storyboard__project_id=project_id,
            storyboard__project__owner=request.user,
            storyboard__project__deleted_at__isnull=True,
        ).first()
        if scene is None:
            raise Http404
        queryset = (
            GeneratedClip.objects.filter(
                scene=scene,
                generation_job__mode="image_generation",
            )
            .select_related("asset", "generation_job", "generation_job__prompt_revision")
            .order_by("-created_at", "id")
        )
        paginator = GenerationJobPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        return paginator.get_paginated_response(
            GeneratedSceneImageSerializer(page, many=True).data
        )


class SceneGeneratedImageReviewView(APIView):
    permission_classes = (IsAuthenticated,)

    def patch(self, request, project_id, storyboard_id, scene_id, clip_id):
        payload = SceneImageReviewSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            clip = review_scene_generated_image(
                project_id,
                storyboard_id,
                scene_id,
                clip_id,
                request.user,
                decision=payload.validated_data["decision"],
                expected_version=payload.validated_data["expected_version"],
            )
        except PermissionDenied as exc:
            raise Http404 from exc
        except DjangoValidationError as exc:
            _raise_drf_validation(exc)
        clip = (
            GeneratedClip.objects.select_related(
                "asset",
                "generation_job",
                "generation_job__prompt_revision",
            )
            .get(pk=clip.pk)
        )
        return Response(GeneratedSceneImageSerializer(clip).data)


class GenerationJobDetailView(APIView):
    permission_classes = (IsAuthenticated,)

    def get(self, request, job_id):
        job = (
            PipelineJob.objects.select_related(
                "generation_details",
                "generation_details__prompt_revision",
                "project",
            )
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
            PipelineJob.objects.select_related(
                "generation_details",
                "generation_details__prompt_revision",
            )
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
            PipelineJob.objects.select_related(
                "generation_details",
                "generation_details__prompt_revision",
            )
            .prefetch_related("events", "generation_details__clips")
            .get(pk=retried.pk)
        )
        return Response(
            GenerationJobStatusSerializer(retried).data,
            status=status.HTTP_201_CREATED,
        )
