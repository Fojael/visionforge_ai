from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from inference.models import AIProvider, ProviderModel
from projects.models import PromptRevision, Scene, Storyboard, VideoProject
from .models import (
    GenerationHistory,
    GenerationJob,
    JobEvent,
    PipelineJob,
    RenderJob,
    _authorize_consent_revocation,
    _authorize_lifecycle_write,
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
    scene = Scene.objects.get(pk=scene_id) if scene_id else None
    provider = deployment.provider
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
            if new_status == PipelineJob.Status.FAILED and error_code:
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
    return transition_job_status(job_id, target)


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
