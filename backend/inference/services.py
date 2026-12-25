from django.core.exceptions import ValidationError

from .adapters import LOCAL_MAX_VRAM_MB, get_local_adapter
from .models import AIProvider, ProviderModel


def check_deployment_availability(deployment) -> tuple[bool, str]:
    """Verify local-first policy, active flags, VRAM bounds, and adapter health."""
    provider = deployment.provider
    if provider.execution_mode != AIProvider.ExecutionMode.LOCAL:
        return False, "Only local providers are permitted by default."
    if provider.cost_policy != AIProvider.CostPolicy.NO_COST:
        return False, "Local providers must use the no-cost policy."
    if not provider.is_active or not deployment.is_enabled or not deployment.model_version.is_active:
        return False, "Provider deployment or model version is disabled."
    min_vram = deployment.model_version.minimum_vram_mb
    if min_vram is not None and min_vram > LOCAL_MAX_VRAM_MB:
        return False, f"Model VRAM requirement ({min_vram} MB) exceeds {LOCAL_MAX_VRAM_MB} MB."
    try:
        adapter = get_local_adapter(provider.adapter_key)
    except ValidationError as exc:
        return False, str(exc.message if hasattr(exc, "message") else exc)
    return adapter.check_availability(deployment)


def select_default_local_deployment(*, mode: str) -> ProviderModel:
    """Select an enabled local deployment supporting the requested mode."""
    task_map = {
        "text_to_video": "text_to_video",
        "image_to_video": "image_to_video",
        "video_to_video": "video_to_video",
        "animation": "animation",
        "image_generation": "image_generation",
        "text_to_audio": "audio_generation",
    }
    required_task = task_map.get(mode)
    if not required_task:
        raise ValidationError({"mode": "Unsupported generation mode."})

    deployments = (
        ProviderModel.objects.select_related("provider", "model_version__model")
        .filter(
            is_enabled=True,
            provider__is_active=True,
            provider__execution_mode=AIProvider.ExecutionMode.LOCAL,
            provider__cost_policy=AIProvider.CostPolicy.NO_COST,
            model_version__is_active=True,
        )
        .order_by("created_at", "id")
    )
    for deployment in deployments:
        if required_task not in (deployment.model_version.supported_tasks or []):
            continue
        available, _reason = check_deployment_availability(deployment)
        if available:
            return deployment
    raise ValidationError(
        {"provider_model_id": "No available local inference deployment supports this mode."}
    )
