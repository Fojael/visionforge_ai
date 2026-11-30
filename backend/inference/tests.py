from datetime import timedelta

from django.core.exceptions import ValidationError
from django.utils import timezone

from common.testing import DatabaseTestCase
from .models import AIModel, AIProvider, ModelVersion, ProviderModel


class ProviderConfigurationTests(DatabaseTestCase):
    def test_free_hosted_provider_requires_verifiable_limits(self):
        provider = AIProvider(
            name="Free hosted",
            slug="free-hosted",
            adapter_key="mock",
            execution_mode=AIProvider.ExecutionMode.HOSTED,
            cost_policy=AIProvider.CostPolicy.FREE_LIMITED,
            terms_url="https://example.invalid/terms",
            last_terms_verified_at=timezone.now(),
            free_quota={"requests_per_day": 10},
        )
        provider.save()
        self.assertFalse(provider.permits_execution())

        provider.is_active = True
        provider.save()
        self.assertTrue(provider.permits_execution())

    def test_stale_free_tier_terms_and_unknown_costs_are_rejected(self):
        stale = AIProvider(
            name="Stale free tier",
            slug="stale-free-tier",
            adapter_key="mock",
            execution_mode=AIProvider.ExecutionMode.HOSTED,
            cost_policy=AIProvider.CostPolicy.FREE_LIMITED,
            terms_url="https://example.invalid/terms",
            last_terms_verified_at=timezone.now() - timedelta(days=100),
            free_quota={"requests_per_day": 10},
        )
        with self.assertRaises(ValidationError):
            stale.save()

        unknown = AIProvider(
            name="Unknown cost",
            slug="unknown-cost",
            adapter_key="mock",
            execution_mode=AIProvider.ExecutionMode.HOSTED,
            cost_policy=AIProvider.CostPolicy.UNKNOWN_DISABLED,
            is_active=True,
        )
        with self.assertRaises(ValidationError):
            unknown.save()

    def test_provider_urls_cannot_contain_embedded_credentials(self):
        provider = AIProvider(
            name="Unsafe endpoint",
            slug="unsafe-endpoint",
            adapter_key="mock",
            endpoint_url="https://inference.example.invalid/api?api_key=hidden",
            is_active=True,
        )

        with self.assertRaises(ValidationError):
            provider.save()

    def test_provider_model_version_relationship_is_unique(self):
        provider = AIProvider.objects.create(
            name="Local inference",
            slug="local-inference",
            adapter_key="mock",
            is_active=True,
        )
        model = AIModel.objects.create(name="Versioned model", family="mock")
        version = ModelVersion.objects.create(
            model=model,
            version="1",
            license_name="Test license",
        )
        ProviderModel.objects.create(
            provider=provider,
            model_version=version,
            external_model_id="model-v1",
        )
        with self.assertRaises(ValidationError):
            ProviderModel.objects.create(
                provider=provider,
                model_version=version,
                external_model_id="model-v1-alias",
            )
