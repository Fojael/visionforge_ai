from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import AIProvider, ProviderModel
from .serializers import AIProviderSerializer, ProviderModelSerializer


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
