from django.core.exceptions import ValidationError

from .adapters import LOCAL_MAX_VRAM_MB, get_local_adapter
from .models import AIProvider, ProviderModel


def get_deployment_availability(deployment, *, mode=None) -> tuple[bool, str, str]:
    """Return readiness, a safe reason code, and a user-safe explanation."""
    provider = deployment.provider
    if provider.execution_mode != AIProvider.ExecutionMode.LOCAL:
        return False, "local_only", "Only local providers are permitted by default."
    if provider.cost_policy != AIProvider.CostPolicy.NO_COST:
        return False, "local_cost_policy", "Local providers must use the no-cost policy."
    if not provider.is_active or not deployment.is_enabled or not deployment.model_version.is_active:
        return False, "deployment_disabled", "Provider deployment or model version is disabled."
    try:
        adapter = get_local_adapter(provider.adapter_key)
    except ValidationError as exc:
        return (
            False,
            "adapter_unavailable",
            str(exc.message if hasattr(exc, "message") else exc),
        )
    min_vram = deployment.model_version.minimum_vram_mb
    if (
        min_vram is not None
        and min_vram > LOCAL_MAX_VRAM_MB
        and not adapter.supports_cpu_fallback
    ):
        return (
            False,
            "vram_limit",
            f"Model VRAM requirement ({min_vram} MB) exceeds {LOCAL_MAX_VRAM_MB} MB.",
        )
    if mode is not None:
        required_task = {
            "text_to_video": "text_to_video",
            "image_to_video": "image_to_video",
            "video_to_video": "video_to_video",
            "animation": "animation",
            "image_generation": "image_generation",
            "text_to_audio": "audio_generation",
        }.get(mode)
        if required_task is None:
            return False, "unsupported_mode", "Unsupported generation mode."
        supported_tasks = getattr(adapter, "supported_tasks", None)
        if supported_tasks is not None and required_task not in supported_tasks:
            return False, "task_unsupported", f"The local adapter does not support {mode}."
    diagnostic_method = getattr(adapter, "availability_diagnostic", None)
    if diagnostic_method is not None:
        diagnostic = diagnostic_method(deployment)
        return diagnostic.ready, diagnostic.code, diagnostic.message
    available, reason = adapter.check_availability(deployment)
    return available, "ready" if available else "adapter_unavailable", reason


def check_deployment_availability(deployment, *, mode=None) -> tuple[bool, str]:
    available, _code, reason = get_deployment_availability(deployment, mode=mode)
    return available, reason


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
        available, _reason = check_deployment_availability(deployment, mode=mode)
        if available:
            return deployment
    raise ValidationError(
        {"provider_model_id": "No available local inference deployment supports this mode."}
    )
