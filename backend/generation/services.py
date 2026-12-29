from datetime import timedelta
import logging

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connections, transaction
from django.db.models import Max
from django.utils import timezone

from assets.models import GeneratedClip, MediaAsset
from assets.services import persist_generated_asset, request_asset_deletion
from inference.adapters import LOCAL_MAX_CONCURRENT_JOBS, get_local_adapter
from inference.local_image_runtime import (
    InvalidImageOutputError,
    LocalImageRuntimeError,
    LocalImageRuntimeTimeoutError,
    local_image_generation_limits,
    validate_image_generation_options,
    validate_generated_png,
    validate_local_image_prompt,
)
from inference.models import AIProvider, ProviderModel
from inference.services import (
    check_deployment_availability,
    get_deployment_availability,
    select_default_local_deployment,
)
from projects.models import (
    PromptRevision,
    Scene,
    SceneContinuity,
    Storyboard,
    VideoProject,
)
from projects.visual_bible import compose_scene_image_prompt
from .models import (
    GenerationHistory,
    GenerationJob,
    JobEvent,
    PipelineJob,
    RenderJob,
    _authorize_consent_revocation,
    _authorize_lifecycle_write,
)


class SceneImageGenerationConflict(Exception):
    """Raised when an image job is already active for the target scene."""


def _resolve_image_generation_prompt(prompt, scene, storyboard):
    resolved_prompt = prompt.positive_text
    if scene is not None:
        visual_bible = storyboard.metadata.get(
            "visual_bible",
            {
                "schema_version": 1,
                "locations": [],
                "objects": [],
                "style": None,
            },
        )
        try:
            continuity = scene.continuity
        except SceneContinuity.DoesNotExist:
            continuity = None
        try:
            resolved_prompt = compose_scene_image_prompt(
                prompt.positive_text,
                scene_prompt=scene.image_prompt,
                scene_number=scene.position + 1,
                character_references=scene.character_links.all(),
                visual_bible=visual_bible,
                scene_description=scene.scene_description,
                source_context=scene.original_excerpt,
                project_settings=storyboard.project.settings,
                scene_settings=scene.settings,
                atmosphere_cues=(
                    continuity.atmosphere_cues if continuity is not None else ()
                ),
            )
        except ValueError as exc:
            raise ValidationError({"visual_bible": str(exc)}) from exc
    return validate_local_image_prompt(
        resolved_prompt,
        "Prompt",
        required=True,
    )


def _next_generated_take_number(details):
    if details.scene_id is None:
        return details.clips.count() + 1
    latest = GeneratedClip.objects.filter(
        scene_id=details.scene_id,
        generation_job__mode=GenerationJob.Mode.IMAGE_GENERATION,
    ).aggregate(max_take=Max("take_number"))["max_take"]
    return (latest or 0) + 1


def _ensure_scene_image_generation_allowed(scene):
    if scene.approval_status != Scene.ApprovalStatus.APPROVED:
        raise ValidationError(
            {"scene": "Only approved scenes can receive generated images."}
        )
    if GenerationJob.objects.filter(
        scene=scene,
        mode=GenerationJob.Mode.IMAGE_GENERATION,
        pipeline_job__status__in=[
            PipelineJob.Status.QUEUED,
            PipelineJob.Status.VALIDATING,
            PipelineJob.Status.RUNNING,
            PipelineJob.Status.RETRY_WAIT,
            PipelineJob.Status.CANCEL_REQUESTED,
        ],
    ).exists():
        raise SceneImageGenerationConflict(
            "An image-generation job is already active for this scene."
        )


@transaction.atomic
def create_generation_job(
    *,
    project_id,
    requester,
    prompt_revision_id,
    provider_model_id,
    mode=GenerationJob.Mode.TEXT_TO_VIDEO,
    scene_id=None,
    settings_snapshot=None,
    paid_usage_authorized=False,
    idempotency_key=None,
):
    project = VideoProject.objects.select_for_update().get(pk=project_id)
    if project.owner_id != requester.pk:
        raise PermissionDenied("You do not own this project.")
    if project.deleted_at is not None:
        raise ValidationError("Generation is disabled for deleted projects.")
    if type(paid_usage_authorized) is not bool:
        raise ValidationError(
            {"paid_usage_authorized": "Paid-use consent must be an explicit boolean."}
        )

    prompt = PromptRevision.objects.get(pk=prompt_revision_id)
    deployment = ProviderModel.objects.select_related(
        "provider",
        "model_version__model",
    ).get(pk=provider_model_id)
    scene_query = Scene.objects.select_related("storyboard")
    if mode == GenerationJob.Mode.IMAGE_GENERATION:
        scene_query = scene_query.select_for_update()
    scene = scene_query.get(pk=scene_id) if scene_id else None
    if prompt.project_id != project.pk:
        raise ValidationError(
            {"prompt_revision": "The prompt must belong to this project."}
        )
    if scene is not None and scene.storyboard.project_id != project.pk:
        raise ValidationError({"scene": "The scene must belong to this project."})
    if (
        scene is not None
        and prompt.scene_id is not None
        and prompt.scene_id != scene.pk
    ):
        raise ValidationError({"scene": "The prompt revision belongs to another scene."})
    if (
        mode == GenerationJob.Mode.IMAGE_GENERATION
        and scene is not None
    ):
        _ensure_scene_image_generation_allowed(scene)
    provider = deployment.provider
    if provider.execution_mode != AIProvider.ExecutionMode.LOCAL:
        raise ValidationError("Remote inference is disabled; only local providers are permitted.")
    if not provider.permits_execution(
        paid_usage_authorized=paid_usage_authorized
    ):
        raise ValidationError(
            "Provider execution is disabled or requires explicit paid-use consent."
        )

    paid_authorized_at = (
        timezone.now()
        if (
            provider.cost_policy == AIProvider.CostPolicy.PAID_OPT_IN
            and paid_usage_authorized
        )
        else None
    )
    if mode == GenerationJob.Mode.IMAGE_GENERATION:
        prompt_parameters = prompt.parameters or {}
        request_settings = {} if settings_snapshot is None else settings_snapshot
        if not isinstance(prompt_parameters, dict) or not isinstance(request_settings, dict):
            raise ValidationError("Image-generation parameters must be JSON objects.")
        validate_local_image_prompt(
            prompt.positive_text,
            "Prompt",
            required=True,
        )
        validate_local_image_prompt(
            prompt.negative_text,
            "Negative prompt",
            required=False,
        )
        limits = local_image_generation_limits()
        validate_image_generation_options(
            {**prompt_parameters, **request_settings},
            max_dimension=limits[0],
            max_steps=limits[1],
        )
        storyboard = None
        if scene is not None:
            storyboard = Storyboard.objects.select_for_update().select_related(
                "project"
            ).get(
                pk=scene.storyboard_id,
                project=project,
            )
            scene = (
                Scene.objects.select_related("storyboard")
                .prefetch_related("character_links__character")
                .get(pk=scene.pk, storyboard=storyboard)
            )
        resolved_prompt = _resolve_image_generation_prompt(
            prompt,
            scene,
            storyboard,
        )
    else:
        resolved_prompt = ""
    job = PipelineJob.objects.create(
        project=project,
        requested_by=requester,
        job_type=PipelineJob.Type.GENERATION,
        idempotency_key=idempotency_key,
    )
    details = GenerationJob.objects.create(
        pipeline_job=job,
        mode=mode,
        scene=scene,
        prompt_revision=prompt,
        provider_model=deployment,
        settings_snapshot=(
            {} if settings_snapshot is None else settings_snapshot
        ),
        resolved_prompt=resolved_prompt,
        paid_usage_authorized_at=paid_authorized_at,
    )
    GenerationHistory.objects.create(
        project=project,
        job=job,
        actor=requester,
        action=GenerationHistory.Action.REQUESTED,
        snapshot={
            "prompt_revision": str(prompt.pk),
            "provider_model": str(deployment.pk),
            "job_type": job.job_type,
            "mode": details.mode,
        },
    )
    return job, details


@transaction.atomic
def create_render_job(
    *,
    project_id,
    requester,
    storyboard_id,
    settings_snapshot=None,
    idempotency_key=None,
):
    project = VideoProject.objects.select_for_update().get(pk=project_id)
    if project.owner_id != requester.pk:
        raise PermissionDenied("You do not own this project.")
    if project.deleted_at is not None:
        raise ValidationError("Rendering is disabled for deleted projects.")
    storyboard = Storyboard.objects.get(pk=storyboard_id)
    if storyboard.project_id != project.pk:
        raise ValidationError({"storyboard": "The storyboard must belong to this project."})
    _validate_storyboard_image_approvals(storyboard)

    job = PipelineJob.objects.create(
        project=project,
        requested_by=requester,
        job_type=PipelineJob.Type.RENDER,
        idempotency_key=idempotency_key,
    )
    details = RenderJob.objects.create(
        pipeline_job=job,
        storyboard=storyboard,
        settings_snapshot=(
            {} if settings_snapshot is None else settings_snapshot
        ),
    )
    return job, details


def _validate_storyboard_image_approvals(storyboard):
    scenes = list(
        Scene.objects.filter(storyboard=storyboard).order_by("position", "id")
    )
    if not scenes:
        raise ValidationError(
            {"storyboard": "A storyboard needs scenes before it can be rendered."}
        )
    for scene in scenes:
        if (
            scene.approval_status != Scene.ApprovalStatus.APPROVED
            or scene.image_asset_id is None
            or not GeneratedClip.objects.filter(
                scene=scene,
                asset_id=scene.image_asset_id,
                is_selected=True,
                review_status=GeneratedClip.ReviewStatus.APPROVED,
                asset__status=MediaAsset.Status.PUBLISHED,
            ).exists()
        ):
            raise ValidationError(
                {
                    "storyboard": (
                        "Every scene must have an approved, published image before rendering."
                    )
                }
            )


@transaction.atomic
def review_scene_generated_image(
    project_id,
    storyboard_id,
    scene_id,
    clip_id,
    actor,
    *,
    decision,
    expected_version,
):
    if decision not in {"approve", "reject"}:
        raise ValidationError({"decision": "Choose approve or reject."})
    scene = (
        Scene.objects.select_for_update()
        .select_related("storyboard__project")
        .filter(
            pk=scene_id,
            storyboard_id=storyboard_id,
            storyboard__project_id=project_id,
        )
        .first()
    )
    if scene is None or scene.storyboard.project.owner_id != actor.pk:
        raise PermissionDenied("You do not own this scene.")
    if scene.storyboard.project.deleted_at is not None:
        raise ValidationError("Images cannot be reviewed for deleted projects.")
    if scene.approval_status != Scene.ApprovalStatus.APPROVED:
        raise ValidationError(
            {"scene": "Only images for approved scenes can be reviewed."}
        )

    storyboard = Storyboard.objects.select_for_update().get(
        pk=scene.storyboard_id
    )
    from projects.services import _bump_storyboard_version, _check_expected_version

    _check_expected_version(storyboard, expected_version)
    clip = (
        GeneratedClip.objects.select_for_update()
        .select_related("asset", "generation_job__pipeline_job")
        .filter(
            pk=clip_id,
            scene=scene,
            generation_job__mode=GenerationJob.Mode.IMAGE_GENERATION,
        )
        .first()
    )
    if clip is None:
        raise ValidationError(
            {"image": "The generated image does not belong to this scene."}
        )
    if (
        clip.asset.status != MediaAsset.Status.PUBLISHED
        or clip.asset.kind != MediaAsset.Kind.IMAGE
    ):
        raise ValidationError(
            {"image": "Only published image assets can be reviewed."}
        )

    if decision == "approve":
        if (
            clip.review_status == GeneratedClip.ReviewStatus.APPROVED
            and clip.is_selected
            and scene.image_asset_id == clip.asset_id
        ):
            return clip
        current_selection = GeneratedClip.objects.select_for_update().filter(
            scene=scene,
            is_selected=True,
        ).exclude(pk=clip.pk)
        for selected in current_selection:
            selected.is_selected = False
            selected.save(update_fields=["is_selected", "updated_at"])
        clip.review_status = GeneratedClip.ReviewStatus.APPROVED
        clip.is_selected = True
        clip.reviewed_at = timezone.now()
        clip.reviewed_by = actor
        clip.save(
            update_fields=[
                "review_status",
                "is_selected",
                "reviewed_at",
                "reviewed_by",
                "updated_at",
            ]
        )
        scene.image_asset = clip.asset
        scene.save(update_fields=["image_asset", "updated_at"])
        GenerationHistory.objects.create(
            project_id=project_id,
            job=clip.generation_job.pipeline_job,
            actor=actor,
            action=GenerationHistory.Action.OUTPUT_SELECTED,
            snapshot={
                "generated_clip_id": str(clip.pk),
                "asset_id": str(clip.asset_id),
                "scene_id": str(scene.pk),
            },
        )
    else:
        if (
            clip.review_status == GeneratedClip.ReviewStatus.REJECTED
            and not clip.is_selected
            and scene.image_asset_id != clip.asset_id
        ):
            return clip
        clip.review_status = GeneratedClip.ReviewStatus.REJECTED
        clip.is_selected = False
        clip.reviewed_at = timezone.now()
        clip.reviewed_by = actor
        clip.save(
            update_fields=[
                "review_status",
                "is_selected",
                "reviewed_at",
                "reviewed_by",
                "updated_at",
            ]
        )
        if scene.image_asset_id == clip.asset_id:
            scene.image_asset = None
            scene.save(update_fields=["image_asset", "updated_at"])
        JobEvent.objects.create(
            job=clip.generation_job.pipeline_job,
            event_type="output_rejected",
            message="Generated scene image was rejected.",
            details={
                "generated_clip_id": str(clip.pk),
                "asset_id": str(clip.asset_id),
                "scene_id": str(scene.pk),
                "actor_id": str(actor.pk),
            },
        )

    _bump_storyboard_version(storyboard, actor)
    return clip


def _evaluate_dispatch_policy(job):
    """Recheck provider deployment policy and paid-usage consent before dispatch."""
    details = GenerationJob.objects.select_related(
        "provider_model__provider",
        "provider_model__model_version",
    ).get(pipeline_job=job)
    deployment = details.provider_model
    provider = deployment.provider
    version = deployment.model_version
    paid_authorized = details.paid_usage_authorized_at is not None

    policy_info = {
        "provider_id": str(provider.pk),
        "deployment_id": str(deployment.pk),
        "cost_policy": provider.cost_policy,
        "paid_usage_authorized": paid_authorized,
        "provider_active": provider.is_active,
        "deployment_enabled": deployment.is_enabled,
        "model_version_active": version.is_active,
    }

    if not deployment.is_enabled or not version.is_active:
        return False, "Provider deployment or model version is disabled.", policy_info
    if not provider.permits_execution(paid_usage_authorized=paid_authorized):
        return (
            False,
            "Provider execution is disabled or requires explicit paid-use consent.",
            policy_info,
        )
    if (
        provider.cost_policy == AIProvider.CostPolicy.PAID_OPT_IN
        and not paid_authorized
    ):
        return False, "Explicit paid-usage consent is required.", policy_info
    return True, "", policy_info


def _record_blocked_dispatch(job_id, previous_status, target_status, reason, policy_info):
    with transaction.atomic():
        job = PipelineJob.objects.get(pk=job_id)
        JobEvent.objects.create(
            job=job,
            event_type="dispatch_blocked",
            message=reason[:1000],
            level=JobEvent.Level.ERROR,
            progress=job.progress,
            details={
                "from": previous_status,
                "to": target_status,
                "policy_decision": "rejected",
                **policy_info,
            },
        )


def transition_job_status(job_id, new_status, *, message="", error_code=""):
    blocked_dispatch = None
    with transaction.atomic():
        job = PipelineJob.objects.select_for_update().get(pk=job_id)
        if new_status not in PipelineJob.TRANSITIONS[job.status]:
            raise ValidationError(
                f"Invalid job transition: {job.status} -> {new_status}."
            )

        previous_status = job.status
        event_details = {
            "from": previous_status,
            "to": new_status,
        }
        if (
            job.job_type == PipelineJob.Type.GENERATION
            and new_status
            in {PipelineJob.Status.VALIDATING, PipelineJob.Status.RUNNING}
        ):
            allowed, reason, policy_info = _evaluate_dispatch_policy(job)
            if not allowed:
                blocked_dispatch = (previous_status, new_status, reason, policy_info)
            else:
                event_details.update(
                    {
                        "policy_decision": "allowed",
                        **policy_info,
                    }
                )

        if blocked_dispatch is None:
            job.status = new_status
            now = timezone.now()
            if new_status == PipelineJob.Status.RUNNING and job.started_at is None:
                job.started_at = now
            if new_status in PipelineJob.TERMINAL_STATUSES:
                job.completed_at = now
            if new_status == PipelineJob.Status.SUCCEEDED:
                job.progress = 100
            if new_status == PipelineJob.Status.FAILED and message:
                job.error_message = message[:500]
            if new_status in {
                PipelineJob.Status.FAILED,
                PipelineJob.Status.CANCELLED,
            } and error_code:
                if not error_code.replace("_", "").replace("-", "").isalnum():
                    raise ValidationError({"error_code": "Invalid error code."})
                job.error_code = error_code[:80]
            if (
                previous_status == PipelineJob.Status.RETRY_WAIT
                and new_status == PipelineJob.Status.QUEUED
            ):
                job.attempt_count += 1

            with _authorize_lifecycle_write():
                job.save()
            JobEvent.objects.create(
                job=job,
                event_type="status_changed",
                message=message or f"{previous_status} -> {new_status}",
                level=(
                    JobEvent.Level.ERROR
                    if new_status == PipelineJob.Status.FAILED
                    else JobEvent.Level.INFO
                ),
                progress=job.progress,
                details=event_details,
            )

    if blocked_dispatch is not None:
        previous_status, target_status, reason, policy_info = blocked_dispatch
        _record_blocked_dispatch(
            job_id, previous_status, target_status, reason, policy_info
        )
        raise ValidationError(reason)

    return job


@transaction.atomic
def update_job_progress(job_id, progress, *, message=""):
    if type(progress) is not int or not 0 <= progress <= 100:
        raise ValidationError({"progress": "Progress must be an integer from 0 to 100."})
    job = PipelineJob.objects.select_for_update().get(pk=job_id)
    if job.status != PipelineJob.Status.RUNNING:
        raise ValidationError("Progress can only change while a job is running.")
    if progress < job.progress:
        raise ValidationError("Job progress cannot move backwards.")
    job.progress = progress
    with _authorize_lifecycle_write():
        job.save()
    JobEvent.objects.create(
        job=job,
        event_type="progress",
        message=message,
        progress=progress,
    )
    return job


@transaction.atomic
def revoke_paid_usage_consent(job_id, actor):
    job = PipelineJob.objects.select_for_update().select_related("project").get(pk=job_id)
    if job.project.owner_id != actor.pk:
        raise PermissionDenied("You do not own this project's job.")
    if job.job_type != PipelineJob.Type.GENERATION:
        raise ValidationError("Only generation jobs carry paid-usage consent.")
    if job.started_at is not None or job.status not in {
        PipelineJob.Status.QUEUED,
        PipelineJob.Status.VALIDATING,
        PipelineJob.Status.RETRY_WAIT,
    }:
        raise ValidationError("Paid-usage consent cannot be revoked after execution starts.")
    details = GenerationJob.objects.select_for_update().get(pipeline_job=job)
    details.paid_usage_authorized_at = None
    with _authorize_consent_revocation():
        details.save(update_fields=["paid_usage_authorized_at", "updated_at"])
    JobEvent.objects.create(
        job=job,
        event_type="paid_consent_revoked",
        message="Paid-usage consent was revoked by the project owner.",
        level=JobEvent.Level.WARNING,
        progress=job.progress,
        details={"actor_id": str(actor.pk)},
    )
    return job


def cancel_job(job_id, actor):
    with transaction.atomic():
        job = PipelineJob.objects.select_for_update().select_related("project").get(pk=job_id)
        if job.project.owner_id != actor.pk:
            raise PermissionDenied("You do not own this project's job.")
        if job.status in {
            PipelineJob.Status.QUEUED,
            PipelineJob.Status.VALIDATING,
            PipelineJob.Status.RETRY_WAIT,
        }:
            target = PipelineJob.Status.CANCELLED
        elif job.status == PipelineJob.Status.RUNNING:
            target = PipelineJob.Status.CANCEL_REQUESTED
        else:
            raise ValidationError("This job cannot be cancelled in its current state.")
    return transition_job_status(
        job_id,
        target,
        error_code=(
            "cancelled" if target == PipelineJob.Status.CANCELLED else ""
        ),
    )


def retry_job(job_id, actor, *, paid_usage_authorized=False, idempotency_key=None):
    if type(paid_usage_authorized) is not bool:
        raise ValidationError(
            {"paid_usage_authorized": "Paid-use consent must be an explicit boolean."}
        )
    if idempotency_key is not None and (
        not isinstance(idempotency_key, str) or not idempotency_key.strip()
    ):
        raise ValidationError({"idempotency_key": "Idempotency key must be a non-empty string."})

    with transaction.atomic():
        source = (
            PipelineJob.objects.select_for_update()
            .select_related("project")
            .get(pk=job_id)
        )
        if actor.pk != source.project.owner_id:
            raise PermissionDenied("You do not own this project's job.")
        if source.status != PipelineJob.Status.FAILED:
            raise ValidationError("Only failed jobs can be retried.")
        if source.project.deleted_at is not None:
            raise ValidationError("Retries are disabled for deleted projects.")

        if source.job_type == PipelineJob.Type.GENERATION:
            original = GenerationJob.objects.select_related(
                "provider_model__provider",
                "provider_model__model_version",
            ).get(pipeline_job=source)
            provider = original.provider_model.provider
            needs_consent = provider.cost_policy == AIProvider.CostPolicy.PAID_OPT_IN
            if needs_consent and not paid_usage_authorized:
                raise ValidationError(
                    "A paid retry requires fresh explicit user consent."
                )
            if (
                not original.provider_model.is_enabled
                or not original.provider_model.model_version.is_active
                or not provider.permits_execution(
                    paid_usage_authorized=paid_usage_authorized
                )
            ):
                raise ValidationError(
                    "Provider deployment is unavailable or requires explicit paid-use consent."
                )

        existing = PipelineJob.objects.filter(retry_of=source).first()
        if existing is not None:
            if idempotency_key is not None and existing.idempotency_key != idempotency_key:
                raise ValidationError("This failed job has already been retried.")
            return existing

        if (
            source.job_type == PipelineJob.Type.GENERATION
            and original.mode == GenerationJob.Mode.IMAGE_GENERATION
            and original.scene_id
        ):
            scene = Scene.objects.select_for_update().get(pk=original.scene_id)
            _ensure_scene_image_generation_allowed(scene)

        effective_key = idempotency_key or f"retry:{source.pk}"
        try:
            retry = PipelineJob.objects.create(
                project=source.project,
                requested_by=actor,
                retry_of=source,
                job_type=source.job_type,
                idempotency_key=effective_key,
            )
        except IntegrityError:
            existing = PipelineJob.objects.filter(retry_of=source).first()
            if existing is not None:
                if idempotency_key is not None and existing.idempotency_key != idempotency_key:
                    raise ValidationError("This failed job has already been retried.")
                return existing
            raise

        if source.job_type == PipelineJob.Type.GENERATION:
            GenerationJob.objects.create(
                pipeline_job=retry,
                mode=original.mode,
                scene=original.scene,
                prompt_revision=original.prompt_revision,
                provider_model=original.provider_model,
                settings_snapshot=original.settings_snapshot,
                settings_schema_version=original.settings_schema_version,
                resolved_prompt=original.resolved_prompt,
                deployment_snapshot=original.deployment_snapshot,
                deployment_schema_version=original.deployment_schema_version,
                paid_usage_authorized_at=(
                    timezone.now() if needs_consent else None
                ),
            )
        else:
            original = source.render_details
            RenderJob.objects.create(
                pipeline_job=retry,
                storyboard=original.storyboard,
                settings_snapshot=original.settings_snapshot,
                settings_schema_version=original.settings_schema_version,
            )

        JobEvent.objects.create(
            job=retry,
            event_type="retry_created",
            message="Created as a retry of a failed job.",
            details={"retry_of": str(source.pk)},
        )
        if source.job_type == PipelineJob.Type.GENERATION:
            GenerationHistory.objects.create(
                project=source.project,
                job=retry,
                actor=actor,
                action=GenerationHistory.Action.RETRIED,
                snapshot={"retry_of": str(source.pk)},
            )
    return retry


logger = logging.getLogger(__name__)


def _matching_idempotent_generation(details, *, prompt_revision_id, provider_model_id, mode, scene_id, settings_snapshot):
    normalized_settings = {} if settings_snapshot is None else settings_snapshot
    return (
        str(details.prompt_revision_id) == str(prompt_revision_id)
        and (provider_model_id is None or str(details.provider_model_id) == str(provider_model_id))
        and details.mode == mode
        and (str(details.scene_id) if details.scene_id else None) == (str(scene_id) if scene_id else None)
        and (details.settings_snapshot or {}) == normalized_settings
    )


def submit_generation_job(
    *,
    project_id,
    requester,
    prompt_revision_id,
    provider_model_id=None,
    mode=GenerationJob.Mode.TEXT_TO_VIDEO,
    scene_id=None,
    settings_snapshot=None,
    paid_usage_authorized=False,
    idempotency_key=None,
    _availability_checked=False,
):
    if idempotency_key is not None:
        idempotency_key = idempotency_key.strip()
        if not idempotency_key or len(idempotency_key) > 100:
            raise ValidationError({"Idempotency-Key": "Idempotency-Key must be 1..100 characters."})

    if idempotency_key:
        existing = (
            PipelineJob.objects.filter(project_id=project_id, idempotency_key=idempotency_key)
            .select_related("project")
            .first()
        )
        if existing is not None:
            if existing.project.owner_id != requester.pk:
                raise PermissionDenied("You do not own this project.")
            if existing.job_type != PipelineJob.Type.GENERATION:
                raise ValidationError({"Idempotency-Key": "Key already used for another job type."})
            details = GenerationJob.objects.select_related(
                "provider_model__provider"
            ).get(pipeline_job=existing)
            if (
                details.provider_model.provider.execution_mode
                != AIProvider.ExecutionMode.LOCAL
            ):
                raise ValidationError(
                    {"Idempotency-Key": "Only local generation jobs are supported."}
                )
            if not _matching_idempotent_generation(
                details,
                prompt_revision_id=prompt_revision_id,
                provider_model_id=provider_model_id,
                mode=mode,
                scene_id=scene_id,
                settings_snapshot=settings_snapshot,
            ):
                raise ValidationError({"Idempotency-Key": "Key already used for a different request."})
            return existing, details, True

    if provider_model_id is None:
        deployment = select_default_local_deployment(mode=mode)
        provider_model_id = deployment.pk
    else:
        deployment = ProviderModel.objects.select_related(
            "provider", "model_version__model"
        ).get(pk=provider_model_id)
        if deployment.provider.execution_mode != AIProvider.ExecutionMode.LOCAL:
            raise ValidationError(
                {"provider_model_id": "Only local inference providers are enabled."}
            )
        if not _availability_checked:
            available, reason = check_deployment_availability(deployment, mode=mode)
            if not available:
                raise ValidationError({"provider_model_id": reason})

    try:
        job, details = create_generation_job(
            project_id=project_id,
            requester=requester,
            prompt_revision_id=prompt_revision_id,
            provider_model_id=provider_model_id,
            mode=mode,
            scene_id=scene_id,
            settings_snapshot=settings_snapshot,
            paid_usage_authorized=paid_usage_authorized,
            idempotency_key=idempotency_key,
        )
        return job, details, False
    except IntegrityError:
        if idempotency_key:
            existing = PipelineJob.objects.filter(
                project_id=project_id, idempotency_key=idempotency_key
            ).first()
            if existing is not None:
                details = GenerationJob.objects.get(pipeline_job=existing)
                if not _matching_idempotent_generation(
                    details,
                    prompt_revision_id=prompt_revision_id,
                    provider_model_id=provider_model_id,
                    mode=mode,
                    scene_id=scene_id,
                    settings_snapshot=settings_snapshot,
                ):
                    raise ValidationError({"Idempotency-Key": "Key already used for a different request."})
                return existing, details, True
        raise


def claim_next_generation_job():
    """Claim the oldest QUEUED generation job (FIFO) respecting local concurrency."""
    with transaction.atomic():
        conn = connections["default"]
        if conn.vendor == "postgresql":
            with conn.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext('visionforge_local_generation_claim'))")

        running_count = PipelineJob.objects.filter(
            job_type=PipelineJob.Type.GENERATION,
            status__in=[PipelineJob.Status.VALIDATING, PipelineJob.Status.RUNNING],
        ).count()
        if running_count >= LOCAL_MAX_CONCURRENT_JOBS:
            return None

        job = (
            PipelineJob.objects.select_for_update(skip_locked=True)
            .filter(
                job_type=PipelineJob.Type.GENERATION,
                status=PipelineJob.Status.QUEUED,
                project__deleted_at__isnull=True,
            )
            .order_by("created_at", "id")
            .first()
        )
        if job is None:
            return None

        transition_job_status(
            job.pk,
            PipelineJob.Status.VALIDATING,
            message="Validating local provider.",
        )

    details = GenerationJob.objects.select_related(
        "provider_model__provider",
        "provider_model__model_version",
    ).get(pipeline_job=job)
    available, diagnostic_code, reason = get_deployment_availability(
        details.provider_model,
        mode=details.mode,
    )
    if not available:
        transition_job_status(
            job.pk,
            PipelineJob.Status.FAILED,
            message=reason,
            error_code=diagnostic_code,
        )
        return None

    transition_job_status(job.pk, PipelineJob.Status.RUNNING, message="Starting local inference.")
    return PipelineJob.objects.get(pk=job.pk)


def _generation_correlation_keys(job, details):
    """Return [root_key, ..., current_key] across the retry_of chain (oldest first)."""
    keys = [f"gen:{details.pk}"]
    seen = {job.pk}
    cursor = job
    for _ in range(50):
        if not cursor.retry_of_id or cursor.retry_of_id in seen:
            break
        seen.add(cursor.retry_of_id)
        parent = (
            PipelineJob.objects.select_related("generation_details")
            .filter(pk=cursor.retry_of_id, project_id=job.project_id)
            .first()
        )
        if parent is None:
            break
        parent_details = getattr(parent, "generation_details", None)
        if parent_details is not None:
            keys.append(f"gen:{parent_details.pk}")
        cursor = parent
    keys.reverse()
    return keys


def _find_recoverable_correlated_asset(job, details):
    """Find an unattached generated asset belonging to this job or its retry ancestors."""
    keys = _generation_correlation_keys(job, details)
    for key in keys:
        asset = MediaAsset.objects.filter(
            project_id=job.project_id,
            origin=MediaAsset.Origin.GENERATED,
            upload_idempotency_key=key,
            status__in=[
                MediaAsset.Status.QUARANTINED,
                MediaAsset.Status.READY,
                MediaAsset.Status.PUBLISHED,
            ],
        ).first()
        if asset is None:
            continue
        if GeneratedClip.objects.filter(asset=asset).exclude(generation_job=details).exists():
            continue
        return asset, key
    return None, keys[0]


def _validate_generation_output(details, result):
    if details.mode != GenerationJob.Mode.IMAGE_GENERATION:
        return
    if (
        result is None
        or getattr(result, "kind", None) != "image"
        or getattr(result, "content_type", None) != "image/png"
    ):
        raise InvalidImageOutputError()
    max_dimension = local_image_generation_limits()[0]
    validate_generated_png(
        result.file_bytes,
        expected_width=result.width,
        expected_height=result.height,
        max_dimension=max_dimension,
    )


def execute_generation_job(job_id):
    """Execute a RUNNING generation job and persist output before marking SUCCEEDED."""
    job = PipelineJob.objects.select_related("project", "requested_by").get(pk=job_id)
    if job.job_type != PipelineJob.Type.GENERATION:
        if job.status == PipelineJob.Status.QUEUED:
            job = transition_job_status(
                job.pk,
                PipelineJob.Status.VALIDATING,
                message="Rejecting unsupported job type.",
            )
        if job.status == PipelineJob.Status.CANCEL_REQUESTED:
            return transition_job_status(
                job.pk,
                PipelineJob.Status.CANCELLED,
                message="Unsupported job cancelled before execution.",
                error_code="cancelled",
            )
        if job.status in {
            PipelineJob.Status.VALIDATING,
            PipelineJob.Status.RUNNING,
        }:
            return transition_job_status(
                job.pk,
                PipelineJob.Status.FAILED,
                message="The local generation worker does not support this job type.",
                error_code="unsupported_job_type",
            )
        raise ValidationError(
            "The local generation worker cannot execute this job type."
        )
    if job.status == PipelineJob.Status.SUCCEEDED:
        return job
    if job.status == PipelineJob.Status.QUEUED:
        transition_job_status(job.pk, PipelineJob.Status.VALIDATING, message="Validating local provider.")
        transition_job_status(job.pk, PipelineJob.Status.RUNNING, message="Starting local inference.")
        job.refresh_from_db()
    if job.status != PipelineJob.Status.RUNNING:
        raise ValidationError(f"Job {job_id} is not in running state (status={job.status}).")

    details = GenerationJob.objects.select_related(
        "provider_model__provider",
        "provider_model__model_version",
        "scene",
    ).get(pipeline_job=job)
    deployment = details.provider_model
    available, diagnostic_code, reason = get_deployment_availability(
        deployment,
        mode=details.mode,
    )
    if not available:
        return transition_job_status(
            job.pk,
            PipelineJob.Status.FAILED,
            message=reason,
            error_code=diagnostic_code,
        )

    def _progress(pct, msg=""):
        current_status = PipelineJob.objects.values_list("status", flat=True).get(pk=job.pk)
        if current_status == PipelineJob.Status.RUNNING:
            update_job_progress(job.pk, pct, message=msg)

    def _is_cancelled():
        current_status = PipelineJob.objects.values_list("status", flat=True).get(pk=job.pk)
        return current_status in {
            PipelineJob.Status.CANCEL_REQUESTED,
            PipelineJob.Status.CANCELLED,
        }

    existing_asset, correlation_key = _find_recoverable_correlated_asset(job, details)
    if existing_asset is not None:
        if _is_cancelled():
            return transition_job_status(
                job.pk,
                PipelineJob.Status.CANCELLED,
                message="Generation cancelled before recovering existing output; asset retained.",
                error_code="cancelled",
            )
        if connections["default"].in_atomic_block:
            raise ValidationError("execute_generation_job() must run outside an atomic block for durable persistence.")
        try:
            asset = persist_generated_asset(
                job.project_id,
                job.requested_by or job.project.owner,
                SimpleUploadedFile("recovered.bin", b"x"),
                existing_asset.kind,
                correlation_key=correlation_key,
            )
            final_job = None
            with transaction.atomic():
                locked_job = PipelineJob.objects.select_for_update().get(pk=job.pk)
                if locked_job.status != PipelineJob.Status.RUNNING:
                    final_job = transition_job_status(
                        job.pk,
                        PipelineJob.Status.CANCELLED,
                        message="Generation cancelled before output commit; asset retained for explicit cleanup.",
                        error_code="cancelled",
                    )
                else:
                    if not GeneratedClip.objects.filter(generation_job=details, asset=asset).exists():
                        meta = asset.metadata or {}
                        streams = meta.get("streams") or []
                        first_stream = streams[0] if streams else {}
                        GeneratedClip.objects.create(
                            generation_job=details,
                            scene=details.scene,
                            asset=asset,
                            take_number=_next_generated_take_number(details),
                            duration_ms=meta.get("duration_ms"),
                            width=first_stream.get("width"),
                            height=first_stream.get("height"),
                        )
                        GenerationHistory.objects.create(
                            project=job.project,
                            job=locked_job,
                            actor=job.requested_by,
                            action=GenerationHistory.Action.COMPLETED,
                            snapshot={"asset_id": str(asset.pk), "recovered": True},
                        )
                    final_job = transition_job_status(
                        job.pk,
                        PipelineJob.Status.SUCCEEDED,
                        message="Generation completed by recovering existing correlated output.",
                    )
        except Exception:
            logger.exception("Correlated asset recovery failed for job_id=%s", job.pk)
            return transition_job_status(
                job.pk,
                PipelineJob.Status.FAILED,
                message="Recovered output could not be published.",
                error_code="output_persistence_failed",
            )
        return final_job

    adapter = get_local_adapter(deployment.provider.adapter_key)

    try:
        result = adapter.execute(
            job=job,
            details=details,
            progress_callback=_progress,
            cancel_check=_is_cancelled,
        )
        _validate_generation_output(details, result)
    except InterruptedError as exc:
        return transition_job_status(
            job.pk,
            PipelineJob.Status.CANCELLED,
            message=str(exc) or "Generation cancelled.",
            error_code="cancelled",
        )
    except LocalImageRuntimeTimeoutError as exc:
        return transition_job_status(
            job.pk,
            PipelineJob.Status.FAILED,
            message="Local image generation timed out.",
            error_code=exc.error_code,
        )
    except LocalImageRuntimeError as exc:
        logger.exception("Local image runtime failed for job_id=%s", job.pk)
        return transition_job_status(
            job.pk,
            PipelineJob.Status.FAILED,
            message=str(exc)[:500] or "Local image runtime failed.",
            error_code=exc.error_code,
        )
    except TimeoutError:
        return transition_job_status(
            job.pk,
            PipelineJob.Status.FAILED,
            message="Local inference exceeded its time limit.",
            error_code="inference_timeout",
        )
    except Exception:
        logger.exception("Local inference failed for job_id=%s", job.pk)
        return transition_job_status(
            job.pk,
            PipelineJob.Status.FAILED,
            message="Local inference failed.",
            error_code="inference_failed",
        )

    if _is_cancelled():
        return transition_job_status(
            job.pk,
            PipelineJob.Status.CANCELLED,
            message="Generation cancelled before output persistence.",
            error_code="cancelled",
        )

    if connections["default"].in_atomic_block:
        raise ValidationError("execute_generation_job() must run outside an atomic block for durable persistence.")

    asset = None
    cancelled_during_persist = False
    final_job = None
    try:
        uploaded = SimpleUploadedFile(
            result.filename,
            result.file_bytes,
            content_type=result.content_type,
        )
        asset = persist_generated_asset(
            job.project_id,
            job.requested_by or job.project.owner,
            uploaded,
            result.kind,
            correlation_key=correlation_key,
        )
        with transaction.atomic():
            locked_job = PipelineJob.objects.select_for_update().get(pk=job.pk)
            if locked_job.status != PipelineJob.Status.RUNNING:
                cancelled_during_persist = True
            else:
                if not GeneratedClip.objects.filter(generation_job=details, asset=asset).exists():
                    take_number = _next_generated_take_number(details)
                    GeneratedClip.objects.create(
                        generation_job=details,
                        scene=details.scene,
                        asset=asset,
                        take_number=take_number,
                        duration_ms=result.duration_ms,
                        width=result.width,
                        height=result.height,
                    )
                    GenerationHistory.objects.create(
                        project=job.project,
                        job=locked_job,
                        actor=job.requested_by,
                        action=GenerationHistory.Action.COMPLETED,
                        snapshot={"asset_id": str(asset.pk)},
                    )
                final_job = transition_job_status(
                    job.pk,
                    PipelineJob.Status.SUCCEEDED,
                    message="Generation completed and output published.",
                )
    except Exception:
        logger.exception("Output persistence failed for job_id=%s", job.pk)
        return transition_job_status(
            job.pk,
            PipelineJob.Status.FAILED,
            message="Generated output could not be persisted.",
            error_code="output_persistence_failed",
        )

    if cancelled_during_persist:
        return transition_job_status(
            job.pk,
            PipelineJob.Status.CANCELLED,
            message="Generation cancelled before output commit; published asset retained for explicit cleanup.",
            error_code="cancelled",
        )

    return final_job


def reconcile_interrupted_jobs(*, stale_after_seconds=300):
    """Reconcile stale VALIDATING, RUNNING, or CANCEL_REQUESTED jobs after worker restart."""
    cutoff = timezone.now() - timedelta(seconds=stale_after_seconds)
    stale_jobs = list(
        PipelineJob.objects.filter(
            job_type=PipelineJob.Type.GENERATION,
            status__in=[
                PipelineJob.Status.VALIDATING,
                PipelineJob.Status.RUNNING,
                PipelineJob.Status.CANCEL_REQUESTED,
            ],
            updated_at__lt=cutoff,
        )
        .select_related("generation_details")
        .order_by("created_at", "id")
    )
    reconciled = 0
    for job in stale_jobs:
        details = getattr(job, "generation_details", None)
        recoverable_asset = None
        if (
            details is not None
            and job.status == PipelineJob.Status.RUNNING
        ):
            correlated_asset, corr_key = _find_recoverable_correlated_asset(job, details)
            if correlated_asset is not None:
                try:
                    if correlated_asset.status in {
                        MediaAsset.Status.QUARANTINED,
                        MediaAsset.Status.READY,
                    }:
                        correlated_asset = persist_generated_asset(
                            job.project_id,
                            job.requested_by or job.project.owner,
                            SimpleUploadedFile("recovered.bin", b"x"),
                            correlated_asset.kind,
                            correlation_key=corr_key,
                        )
                    if (
                        correlated_asset.status == MediaAsset.Status.PUBLISHED
                        and correlated_asset.project_id == job.project_id
                    ):
                        recoverable_asset = correlated_asset
                except Exception:
                    logger.exception(
                        "Could not recover correlated asset during reconciliation (job_id=%s); retaining asset.",
                        job.pk,
                    )

        with transaction.atomic():
            locked_job = PipelineJob.objects.select_for_update().get(pk=job.pk)
            if locked_job.status not in {
                PipelineJob.Status.VALIDATING,
                PipelineJob.Status.RUNNING,
                PipelineJob.Status.CANCEL_REQUESTED,
            }:
                continue

            if (
                locked_job.status == PipelineJob.Status.RUNNING
                and recoverable_asset is not None
                and not GeneratedClip.objects.filter(asset=recoverable_asset).exists()
            ):
                meta = recoverable_asset.metadata or {}
                streams = meta.get("streams") or []
                first_stream = streams[0] if streams else {}
                _clip, created = GeneratedClip.objects.get_or_create(
                    generation_job=details,
                    asset=recoverable_asset,
                    defaults={
                        "scene": details.scene,
                        "take_number": details.clips.count() + 1,
                        "duration_ms": meta.get("duration_ms"),
                        "width": first_stream.get("width"),
                        "height": first_stream.get("height"),
                    },
                )
                if created:
                    GenerationHistory.objects.create(
                        project=job.project,
                        job=locked_job,
                        actor=job.requested_by,
                        action=GenerationHistory.Action.COMPLETED,
                        snapshot={
                            "asset_id": str(recoverable_asset.pk),
                            "recovered": True,
                        },
                    )

            has_committed_output = (
                details is not None
                and details.clips.filter(
                    asset__status=MediaAsset.Status.PUBLISHED
                ).exists()
            )
            if (
                locked_job.status == PipelineJob.Status.RUNNING
                and has_committed_output
            ):
                transition_job_status(
                    job.pk,
                    PipelineJob.Status.SUCCEEDED,
                    message="Completed during worker restart reconciliation (output already published).",
                )
                reconciled += 1
                continue

            target = (
                PipelineJob.Status.CANCELLED
                if locked_job.status == PipelineJob.Status.CANCEL_REQUESTED
                else PipelineJob.Status.FAILED
            )
            transition_job_status(
                job.pk,
                target,
                message="Job reconciled after worker interruption.",
                error_code=(
                    "cancelled"
                    if target == PipelineJob.Status.CANCELLED
                    else "worker_interrupted"
                ),
            )
            reconciled += 1
    return reconciled
