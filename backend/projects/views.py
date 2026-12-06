from django.core.exceptions import (
    PermissionDenied,
    ValidationError as DjangoValidationError,
)
from django.db import IntegrityError, transaction
from django.http import Http404
from rest_framework import serializers, status
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import PromptRevision, Scene, Storyboard, VideoProject
from .serializers import (
    PromptRevisionSerializer,
    PromptRevisionWriteSerializer,
    SceneSerializer,
    SceneWriteSerializer,
    StoryboardSerializer,
    StoryboardWriteSerializer,
    VideoProjectSerializer,
    VideoProjectWriteSerializer,
)
from .services import (
    create_prompt_revision,
    create_scene,
    create_storyboard,
    delete_scene,
    soft_delete_project,
    update_scene,
)


def _validation_detail(exc):
    if hasattr(exc, "message_dict"):
        return exc.message_dict
    return exc.messages


class ProjectPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class ProjectListCreateView(APIView):
    permission_classes = (IsAuthenticated,)

    def get(self, request):
        queryset = VideoProject.objects.filter(
            owner=request.user,
            deleted_at__isnull=True,
        ).order_by("-updated_at", "-created_at", "id")
        paginator = ProjectPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = VideoProjectSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    @transaction.atomic
    def post(self, request):
        serializer = VideoProjectWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            project = VideoProject.objects.create(
                owner=request.user,
                **serializer.validated_data,
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(_validation_detail(exc)) from exc
        except IntegrityError as exc:
            slug = serializer.validated_data.get("slug")
            if slug and VideoProject.objects.filter(
                owner=request.user, slug=slug
            ).exists():
                raise serializers.ValidationError(
                    {"slug": ["A project with this slug already exists."]}
                ) from exc
            raise
        return Response(
            VideoProjectSerializer(project).data,
            status=status.HTTP_201_CREATED,
        )


class ProjectDetailView(APIView):
    permission_classes = (IsAuthenticated,)

    def _get_owned_project(self, request, project_id, *, for_update=False):
        queryset = VideoProject.objects.filter(
            pk=project_id,
            owner=request.user,
            deleted_at__isnull=True,
        )
        if for_update:
            queryset = queryset.select_for_update()
        project = queryset.first()
        if project is None:
            raise Http404
        return project

    def get(self, request, project_id):
        project = self._get_owned_project(request, project_id)
        return Response(VideoProjectSerializer(project).data)

    @transaction.atomic
    def patch(self, request, project_id):
        project = self._get_owned_project(request, project_id, for_update=True)
        serializer = VideoProjectWriteSerializer(
            project,
            data=request.data,
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        for field, value in serializer.validated_data.items():
            setattr(project, field, value)
        try:
            project.save()
        except DjangoValidationError as exc:
            raise serializers.ValidationError(_validation_detail(exc)) from exc
        except IntegrityError as exc:
            slug = serializer.validated_data.get("slug")
            if slug and VideoProject.objects.filter(
                owner=request.user, slug=slug
            ).exclude(pk=project.pk).exists():
                raise serializers.ValidationError(
                    {"slug": ["A project with this slug already exists."]}
                ) from exc
            raise
        return Response(VideoProjectSerializer(project).data)

    @transaction.atomic
    def delete(self, request, project_id):
        project = self._get_owned_project(request, project_id, for_update=True)
        try:
            soft_delete_project(project.pk, request.user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(_validation_detail(exc)) from exc
        return Response(status=status.HTTP_204_NO_CONTENT)


class StoryboardListCreateView(APIView):
    permission_classes = (IsAuthenticated,)

    def _get_owned_project(self, request, project_id):
        project = VideoProject.objects.filter(
            pk=project_id,
            owner=request.user,
            deleted_at__isnull=True,
        ).first()
        if project is None:
            raise Http404
        return project

    def get(self, request, project_id):
        project = self._get_owned_project(request, project_id)
        queryset = Storyboard.objects.filter(project=project).order_by(
            "-revision", "id"
        )
        paginator = ProjectPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = StoryboardSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    def post(self, request, project_id):
        project = self._get_owned_project(request, project_id)
        serializer = StoryboardWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            storyboard = create_storyboard(
                project.pk,
                request.user,
                title=serializer.validated_data["title"],
            )
        except VideoProject.DoesNotExist as exc:
            raise Http404 from exc
        except PermissionDenied as exc:
            raise Http404 from exc
        except DjangoValidationError as exc:
            raise serializers.ValidationError(_validation_detail(exc)) from exc
        return Response(
            StoryboardSerializer(storyboard).data,
            status=status.HTTP_201_CREATED,
        )


class StoryboardDetailView(APIView):
    permission_classes = (IsAuthenticated,)

    def get(self, request, storyboard_id):
        storyboard = Storyboard.objects.filter(
            pk=storyboard_id,
            project__owner=request.user,
            project__deleted_at__isnull=True,
        ).first()
        if storyboard is None:
            raise Http404
        return Response(StoryboardSerializer(storyboard).data)


class SceneListCreateView(APIView):
    permission_classes = (IsAuthenticated,)

    def _get_owned_storyboard(self, request, storyboard_id):
        storyboard = Storyboard.objects.filter(
            pk=storyboard_id,
            project__owner=request.user,
            project__deleted_at__isnull=True,
        ).first()
        if storyboard is None:
            raise Http404
        return storyboard

    def get(self, request, storyboard_id):
        storyboard = self._get_owned_storyboard(request, storyboard_id)
        queryset = Scene.objects.filter(storyboard=storyboard).order_by(
            "position", "id"
        )
        paginator = ProjectPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = SceneSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    def post(self, request, storyboard_id):
        storyboard = self._get_owned_storyboard(request, storyboard_id)
        serializer = SceneWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            scene = create_scene(
                storyboard.pk,
                request.user,
                **serializer.validated_data,
            )
        except Storyboard.DoesNotExist as exc:
            raise Http404 from exc
        except PermissionDenied as exc:
            raise Http404 from exc
        except DjangoValidationError as exc:
            raise serializers.ValidationError(_validation_detail(exc)) from exc
        return Response(
            SceneSerializer(scene).data,
            status=status.HTTP_201_CREATED,
        )


class SceneDetailView(APIView):
    permission_classes = (IsAuthenticated,)

    def _get_owned_scene(self, request, scene_id):
        scene = Scene.objects.filter(
            pk=scene_id,
            storyboard__project__owner=request.user,
            storyboard__project__deleted_at__isnull=True,
        ).first()
        if scene is None:
            raise Http404
        return scene

    def get(self, request, scene_id):
        scene = self._get_owned_scene(request, scene_id)
        return Response(SceneSerializer(scene).data)

    def patch(self, request, scene_id):
        scene = self._get_owned_scene(request, scene_id)
        serializer = SceneWriteSerializer(
            scene,
            data=request.data,
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        try:
            updated = update_scene(
                scene.pk,
                request.user,
                serializer.validated_data,
            )
        except Scene.DoesNotExist as exc:
            raise Http404 from exc
        except PermissionDenied as exc:
            raise Http404 from exc
        except DjangoValidationError as exc:
            raise serializers.ValidationError(_validation_detail(exc)) from exc
        return Response(SceneSerializer(updated).data)

    def delete(self, request, scene_id):
        scene = self._get_owned_scene(request, scene_id)
        try:
            delete_scene(scene.pk, request.user)
        except Scene.DoesNotExist as exc:
            raise Http404 from exc
        except PermissionDenied as exc:
            raise Http404 from exc
        except DjangoValidationError as exc:
            raise serializers.ValidationError(_validation_detail(exc)) from exc
        return Response(status=status.HTTP_204_NO_CONTENT)


class ScenePromptRevisionListCreateView(APIView):
    permission_classes = (IsAuthenticated,)

    def _get_owned_scene(self, request, scene_id, *, for_update=False):
        queryset = Scene.objects.filter(
            pk=scene_id,
            storyboard__project__owner=request.user,
            storyboard__project__deleted_at__isnull=True,
        ).select_related("storyboard", "storyboard__project")
        if for_update:
            queryset = queryset.select_for_update()
        scene = queryset.first()
        if scene is None:
            raise Http404
        return scene

    def get(self, request, scene_id):
        scene = self._get_owned_scene(request, scene_id)
        queryset = PromptRevision.objects.filter(
            scene=scene,
            project_id=scene.storyboard.project_id,
        ).order_by("revision", "id")
        paginator = ProjectPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        serializer = PromptRevisionSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    @transaction.atomic
    def post(self, request, scene_id):
        scene = self._get_owned_scene(request, scene_id, for_update=True)
        if scene.storyboard.project.status == VideoProject.Status.ARCHIVED:
            raise serializers.ValidationError(
                {"project": ["Prompt revisions cannot be created for archived projects."]}
            )
        if scene.storyboard.status != Storyboard.Status.DRAFT:
            raise serializers.ValidationError(
                {"storyboard": ["Only draft storyboards can be modified."]}
            )

        serializer = PromptRevisionWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            prompt = create_prompt_revision(
                scene.storyboard.project_id,
                request.user,
                scene_id=scene.pk,
                positive_text=serializer.validated_data["positive_text"],
                negative_text=serializer.validated_data.get("negative_text", ""),
                parameters=serializer.validated_data.get("parameters", {}),
            )
        except Scene.DoesNotExist as exc:
            raise Http404 from exc
        except PermissionDenied as exc:
            raise Http404 from exc
        except DjangoValidationError as exc:
            raise serializers.ValidationError(_validation_detail(exc)) from exc
        except IntegrityError as exc:
            raise serializers.ValidationError(
                {"prompt": ["Could not create a unique prompt revision."]}
            ) from exc
        return Response(
            PromptRevisionSerializer(prompt).data,
            status=status.HTTP_201_CREATED,
        )


class PromptRevisionDetailView(APIView):
    permission_classes = (IsAuthenticated,)

    def get(self, request, prompt_id):
        prompt = PromptRevision.objects.filter(
            pk=prompt_id,
            project__owner=request.user,
            project__deleted_at__isnull=True,
        ).first()
        if prompt is None:
            raise Http404
        return Response(PromptRevisionSerializer(prompt).data)
