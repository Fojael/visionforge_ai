from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .adapters import LOCAL_MAX_CONCURRENT_JOBS, get_local_adapter
from .local_image_runtime import local_image_backend, local_image_generation_limits
from .models import AIProvider, ProviderModel
from .serializers import AIProviderSerializer, ProviderModelSerializer
from .services import get_deployment_availability


class LocalProviderListView(APIView):
    permission_classes = (IsAuthenticated,)

    def get(self, request):
        providers = AIProvider.objects.filter(
            execution_mode=AIProvider.ExecutionMode.LOCAL,
            is_active=True,
        ).order_by("name", "id")
        return Response(AIProviderSerializer(providers, many=True).data)


class LocalDeploymentListView(APIView):
    permission_classes = (IsAuthenticated,)

    def get(self, request):
        deployments = (
            ProviderModel.objects.select_related("provider", "model_version__model")
            .filter(
                provider__execution_mode=AIProvider.ExecutionMode.LOCAL,
                provider__is_active=True,
                is_enabled=True,
                model_version__is_active=True,
            )
            .order_by("created_at", "id")
        )
        return Response(ProviderModelSerializer(deployments, many=True).data)


class LocalImageAvailabilityView(APIView):
    permission_classes = (IsAuthenticated,)

    def get(self, request):
        try:
            max_dimension, max_steps, timeout_seconds = (
                local_image_generation_limits()
            )
            backend = local_image_backend()
        except DjangoValidationError as exc:
            return Response(
                {
                    "code": "local_image_configuration_invalid",
                    "detail": str(exc),
                },
                status=503,
            )

        deployments = (
            ProviderModel.objects.select_related("provider", "model_version__model")
            .filter(
                provider__execution_mode=AIProvider.ExecutionMode.LOCAL,
                provider__is_active=True,
                is_enabled=True,
                model_version__is_active=True,
            )
            .order_by("created_at", "id")
        )
        capabilities = []
        for deployment in deployments:
            if "image_generation" not in (
                deployment.model_version.supported_tasks or []
            ):
                continue
            available, code, reason = get_deployment_availability(
                deployment,
                mode="image_generation",
            )
            try:
                supports_cpu_fallback = get_local_adapter(
                    deployment.provider.adapter_key
                ).supports_cpu_fallback
            except DjangoValidationError:
                supports_cpu_fallback = False
            capabilities.append(
                {
                    "deployment_id": str(deployment.pk),
                    "provider_slug": deployment.provider.slug,
                    "model_name": deployment.model_version.model.name,
                    "model_version": deployment.model_version.version,
                    "minimum_vram_mb": deployment.model_version.minimum_vram_mb,
                    "supported_tasks": deployment.model_version.supported_tasks,
                    "available": available,
                    "availability_code": code,
                    "availability_reason": reason,
                    "supports_cpu_fallback": supports_cpu_fallback,
                }
            )
        return Response(
            {
                "execution_mode": "local_only",
                "cloud_fallback": False,
                "configured_backend": backend,
                "gpu_acceleration_verified": False,
                "max_concurrent_jobs": LOCAL_MAX_CONCURRENT_JOBS,
                "max_dimension": max_dimension,
                "max_steps": max_steps,
                "timeout_seconds": timeout_seconds,
                "deployments": capabilities,
            }
        )
