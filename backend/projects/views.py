import hashlib
import re

from django.core.exceptions import (
    PermissionDenied,
    ValidationError as DjangoValidationError,
)
from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.http import Http404
from rest_framework import serializers, status
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from assets.models import MediaAsset
from assets.services import (
    create_quarantined_upload,
    inspect_quarantined_asset,
    publish_ready_asset,
)
from .models import (
    CharacterReference as CharacterReferenceModel,
    PromptRevision,
    Scene,
    Storyboard,
    VideoProject,
)
from .serializers import (
    CharacterReferencePatchSerializer,
    CharacterReferenceSerializer,
    PromptRevisionSerializer,
    PromptRevisionWriteSerializer,
    ScenePatchSerializer,
    SceneSerializer,
    SceneWriteSerializer,
    StoryPlanningInputSerializer,
    StoryboardSerializer,
    StoryboardDetailSerializer,
    StoryboardImportSerializer,
    StoryboardPatchSerializer,
    StoryboardSceneOrderSerializer,
    StoryboardWriteSerializer,
    VideoProjectSerializer,
    VideoProjectWriteSerializer,
)
from .services import (
    update_character_reference,
    create_prompt_revision,
    create_scene,
    create_storyboard,
    create_storyboard_from_story,
    delete_scene,
    reorder_storyboard_scenes,
    soft_delete_project,
    update_scene,
    update_storyboard,
)
from .story_planning import (
    ScenePlanningBackendError,
    StoryPlanningInputError,
    plan_story_to_scenes,
)
from .story_ingestion import (
    MAX_UPLOAD_BYTES,
    StoryImportError,
    extract_story,
)


def _validation_detail(exc):
    if hasattr(exc, "message_dict"):
        return exc.message_dict
    return exc.messages


def _publish_import_asset(asset):
    if asset.status == MediaAsset.Status.QUARANTINED:
        asset = inspect_quarantined_asset(asset.pk)
    if asset.status == MediaAsset.Status.READY:
        asset = publish_ready_asset(asset.pk)
    if asset.status != MediaAsset.Status.PUBLISHED:
        raise DjangoValidationError("The uploaded asset could not be published.")
    return asset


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


class ProjectScenePlanningView(APIView):
    permission_classes = (IsAuthenticated,)

    def post(self, request, project_id):
        project = VideoProject.objects.filter(
            pk=project_id,
            owner=request.user,
            deleted_at__isnull=True,
        ).first()
        if project is None:
            raise Http404

        serializer = StoryPlanningInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            plan = plan_story_to_scenes(**serializer.validated_data)
        except StoryPlanningInputError as exc:
            raise serializers.ValidationError({exc.field: [str(exc)]}) from exc
        except ScenePlanningBackendError:
            return Response(
                {
                    "code": "local_scene_planner_failed",
                    "detail": "The local scene planner could not complete this request.",
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response(plan.to_dict(), status=status.HTTP_200_OK)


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
        if "story_text" in serializer.validated_data:
            try:
                storyboard, created = create_storyboard_from_story(
                    project.pk,
                    request.user,
                    story_text=serializer.validated_data["story_text"],
                    title=serializer.validated_data.get("title"),
                    scene_count=serializer.validated_data.get("scene_count"),
                    target_duration_seconds=serializer.validated_data.get(
                        "target_duration_seconds"
                    ),
                    source_reference=serializer.validated_data.get(
                        "source_reference"
                    ),
                    idempotency_key=request.headers.get("Idempotency-Key"),
                )
            except VideoProject.DoesNotExist as exc:
                raise Http404 from exc
            except PermissionDenied as exc:
                raise Http404 from exc
            except StoryPlanningInputError as exc:
                raise serializers.ValidationError(
                    {exc.field: [str(exc)]}
                ) from exc
            except ScenePlanningBackendError:
                return Response(
                    {
                        "code": "local_scene_planner_failed",
                        "detail": (
                            "The local scene planner could not complete this request."
                        ),
                    },
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            except DjangoValidationError as exc:
                raise serializers.ValidationError(
                    _validation_detail(exc)
                ) from exc
            return Response(
                StoryboardSerializer(storyboard).data,
                status=(
                    status.HTTP_201_CREATED
                    if created
                    else status.HTTP_200_OK
                ),
            )
        try:
            storyboard = create_storyboard(
                project.pk,
                request.user,
                title=serializer.validated_data["title"],
                idempotency_key=request.headers.get("Idempotency-Key"),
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


class ProjectStoryboardImportView(APIView):
    permission_classes = (IsAuthenticated,)

    def post(self, request, project_id):
        project = VideoProject.objects.filter(
            pk=project_id,
            owner=request.user,
            deleted_at__isnull=True,
        ).first()
        if project is None:
            raise Http404

        serializer = StoryboardImportSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        uploaded_file = serializer.validated_data["file"]
        idempotency_key = request.headers.get("Idempotency-Key")
        if not isinstance(idempotency_key, str) or re.fullmatch(
            r"[A-Za-z0-9_-]{1,128}",
            idempotency_key.strip(),
        ) is None:
            raise serializers.ValidationError(
                {
                    "Idempotency-Key": (
                        "A 1-128 character alphanumeric, underscore, or hyphen key is required."
                    )
                }
            )
        try:
            payload = uploaded_file.read(MAX_UPLOAD_BYTES + 1)
            extracted = extract_story(
                uploaded_file.name,
                payload,
            )
        except StoryImportError as exc:
            response_status = {
                "unsupported_story_format": status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                "story_file_too_large": status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            }.get(exc.code, status.HTTP_400_BAD_REQUEST)
            return Response(
                {
                    "code": exc.code,
                    "detail": str(exc),
                    "provenance": list(exc.provenance),
                },
                status=response_status,
            )

        source_upload_key = "story-source-" + hashlib.sha256(
            idempotency_key.strip().encode("utf-8")
        ).hexdigest()[:52]
        uploaded_file.seek(0)
        try:
            source_asset = create_quarantined_upload(
                project.pk,
                request.user,
                uploaded_file,
                MediaAsset.Kind.DOCUMENT,
                idempotency_key=source_upload_key,
            )
            source_asset = _publish_import_asset(source_asset)
        except DjangoValidationError as exc:
            if "Idempotency-Key" in getattr(exc, "message_dict", {}):
                return Response(
                    {
                        "code": "idempotency_conflict",
                        "detail": (
                            "This import key was already used for a different file."
                        ),
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            return Response(
                {
                    "code": "source_asset_persistence_failed",
                    "detail": "The original source file could not be preserved.",
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        page_assets = []
        for page in extracted.pages:
            page_digest = hashlib.sha256(page.data).hexdigest()
            page_key_material = (
                f"{idempotency_key.strip()}:{page.page_number}:{page_digest}"
            )
            page_upload_key = "comic-page-" + hashlib.sha256(
                page_key_material.encode("utf-8")
            ).hexdigest()[:52]
            try:
                page_asset = create_quarantined_upload(
                    project.pk,
                    request.user,
                    ContentFile(page.data, name=page.filename),
                    MediaAsset.Kind.IMAGE,
                    idempotency_key=page_upload_key,
                )
                page_asset = _publish_import_asset(page_asset)
            except DjangoValidationError:
                return Response(
                    {
                        "code": "comic_page_persistence_failed",
                        "detail": "A comic page could not be safely preserved.",
                        "page_number": page.page_number,
                    },
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            page_assets.append(
                {
                    "page_number": page.page_number,
                    "asset_id": str(page_asset.pk),
                    "archive_entry": page.archive_entry,
                    "sha256": page_digest,
                }
            )

        if extracted.requires_ocr:
            provenance = []
            page_assets_by_number = {
                item["page_number"]: item for item in page_assets
            }
            for item in extracted.provenance:
                enriched = dict(item)
                page_asset = page_assets_by_number.get(item.get("page_number"))
                if page_asset is not None:
                    enriched["asset_id"] = page_asset["asset_id"]
                provenance.append(enriched)
            return Response(
                {
                    "code": "ocr_required",
                    "detail": (
                        "The source contains pages that require local OCR. "
                        "No storyboard was created."
                    ),
                    "source_asset_id": str(source_asset.pk),
                    "source_format": extracted.source_type,
                    "provenance": provenance,
                    "page_assets": page_assets,
                    "warnings": list(extracted.warnings),
                },
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        title = (
            serializer.validated_data.get("title")
            or extracted.title
            or extracted.filename.rsplit(".", 1)[0]
        )
        source_reference = {
            "filename": extracted.filename,
            "sha256": extracted.sha256,
            "source_type": extracted.source_type,
            "asset_id": str(source_asset.pk),
            "provenance": list(extracted.provenance),
            "page_assets": page_assets,
        }
        try:
            storyboard, created = create_storyboard_from_story(
                project.pk,
                request.user,
                story_text=extracted.text,
                title=title[:160],
                scene_count=serializer.validated_data.get("scene_count"),
                target_duration_seconds=serializer.validated_data.get(
                    "target_duration_seconds"
                ),
                source_reference=source_reference,
                idempotency_key=idempotency_key,
            )
        except StoryPlanningInputError as exc:
            raise serializers.ValidationError({exc.field: [str(exc)]}) from exc
        except ScenePlanningBackendError:
            return Response(
                {
                    "code": "local_scene_planner_failed",
                    "detail": (
                        "The local scene planner could not complete this request."
                    ),
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(_validation_detail(exc)) from exc
        except VideoProject.DoesNotExist as exc:
            raise Http404 from exc
        except PermissionDenied as exc:
            raise Http404 from exc

        return Response(
            StoryboardSerializer(storyboard).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class ProjectStoryboardDetailView(APIView):
    permission_classes = (IsAuthenticated,)

    def _get_owned_storyboard(
        self,
        request,
        project_id,
        storyboard_id,
        *,
        include_details=True,
    ):
        queryset = Storyboard.objects.filter(
            pk=storyboard_id,
            project_id=project_id,
            project__owner=request.user,
            project__deleted_at__isnull=True,
        )
        if include_details:
            queryset = queryset.prefetch_related(
                "scenes__character_links__character",
                "scenes__dialogue_segments__speaker",
                "scenes__continuity",
                "character_references",
                "versions",
            )
        storyboard = queryset.first()
        if storyboard is None:
            raise Http404
        return storyboard

    def get(self, request, project_id, storyboard_id):
        storyboard = self._get_owned_storyboard(
            request,
            project_id,
            storyboard_id,
        )
        return Response(StoryboardDetailSerializer(storyboard).data)

    def patch(self, request, project_id, storyboard_id):
        self._get_owned_storyboard(
            request,
            project_id,
            storyboard_id,
            include_details=False,
        )
        serializer = StoryboardPatchSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        changes = dict(serializer.validated_data)
        expected_version = changes.pop("expected_version")
        try:
            updated = update_storyboard(
                storyboard_id,
                request.user,
                expected_version=expected_version,
                changes=changes,
            )
        except Storyboard.DoesNotExist as exc:
            raise Http404 from exc
        except PermissionDenied as exc:
            raise Http404 from exc
        except DjangoValidationError as exc:
            raise serializers.ValidationError(_validation_detail(exc)) from exc
        updated = self._get_owned_storyboard(
            request,
            project_id,
            storyboard_id,
        )
        return Response(StoryboardDetailSerializer(updated).data)


class ProjectStoryboardCharacterDetailView(APIView):
    permission_classes = (IsAuthenticated,)

    def patch(self, request, project_id, storyboard_id, character_id):
        storyboard = Storyboard.objects.filter(
            pk=storyboard_id,
            project_id=project_id,
            project__owner=request.user,
            project__deleted_at__isnull=True,
        ).first()
        if storyboard is None:
            raise Http404

        serializer = CharacterReferencePatchSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        changes = dict(serializer.validated_data)
        expected_version = changes.pop("expected_version")
        try:
            character = update_character_reference(
                storyboard.pk,
                character_id,
                request.user,
                expected_version=expected_version,
                changes=changes,
            )
        except Storyboard.DoesNotExist as exc:
            raise Http404 from exc
        except CharacterReferenceModel.DoesNotExist as exc:
            raise Http404 from exc
        except PermissionDenied as exc:
            raise Http404 from exc
        except DjangoValidationError as exc:
            raise serializers.ValidationError(_validation_detail(exc)) from exc
        return Response(CharacterReferenceSerializer(character).data)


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


class ProjectStoryboardSceneDetailView(APIView):
    permission_classes = (IsAuthenticated,)

    def _get_owned_scene(self, request, project_id, storyboard_id, scene_id):
        scene = Scene.objects.filter(
            pk=scene_id,
            storyboard_id=storyboard_id,
            storyboard__project_id=project_id,
            storyboard__project__owner=request.user,
            storyboard__project__deleted_at__isnull=True,
        ).first()
        if scene is None:
            raise Http404
        return scene

    def patch(self, request, project_id, storyboard_id, scene_id):
        scene = self._get_owned_scene(
            request,
            project_id,
            storyboard_id,
            scene_id,
        )
        serializer = ScenePatchSerializer(
            scene,
            data=request.data,
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        changes = dict(serializer.validated_data)
        expected_version = changes.pop("expected_version", None)
        if expected_version is None:
            raise serializers.ValidationError(
                {"expected_version": ["This field is required."]}
            )
        try:
            updated = update_scene(
                scene.pk,
                request.user,
                changes,
                expected_version=expected_version,
            )
        except Scene.DoesNotExist as exc:
            raise Http404 from exc
        except PermissionDenied as exc:
            raise Http404 from exc
        except DjangoValidationError as exc:
            raise serializers.ValidationError(_validation_detail(exc)) from exc
        return Response(SceneSerializer(updated).data)


class ProjectStoryboardSceneOrderView(APIView):
    permission_classes = (IsAuthenticated,)

    def patch(self, request, project_id, storyboard_id):
        storyboard = Storyboard.objects.filter(
            pk=storyboard_id,
            project_id=project_id,
            project__owner=request.user,
            project__deleted_at__isnull=True,
        ).first()
        if storyboard is None:
            raise Http404
        serializer = StoryboardSceneOrderSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            scenes = reorder_storyboard_scenes(
                storyboard.pk,
                request.user,
                scene_ids=serializer.validated_data["scene_ids"],
                expected_version=serializer.validated_data["expected_version"],
            )
        except Storyboard.DoesNotExist as exc:
            raise Http404 from exc
        except PermissionDenied as exc:
            raise Http404 from exc
        except DjangoValidationError as exc:
            raise serializers.ValidationError(_validation_detail(exc)) from exc
        return Response(SceneSerializer(scenes, many=True).data)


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
