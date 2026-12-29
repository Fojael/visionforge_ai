from datetime import timedelta

from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from .adapters import LOCAL_MAX_VRAM_MB
from .models import AIModel, AIProvider, ModelVersion, ProviderModel
from .services import check_deployment_availability, select_default_local_deployment


class ProviderConfigurationTests(TestCase):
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

    def test_local_availability_enforces_vram_limit_and_no_cloud_fallback(self):
        local_provider = AIProvider.objects.create(
            name="Local FFmpeg",
            slug="local-ffmpeg",
            adapter_key="local_ffmpeg",
            execution_mode=AIProvider.ExecutionMode.LOCAL,
            cost_policy=AIProvider.CostPolicy.NO_COST,
            is_active=True,
        )
        hosted_provider = AIProvider.objects.create(
            name="Hosted",
            slug="hosted-cloud",
            adapter_key="local_ffmpeg",
            execution_mode=AIProvider.ExecutionMode.HOSTED,
            cost_policy=AIProvider.CostPolicy.PAID_OPT_IN,
            is_active=True,
        )
        model = AIModel.objects.create(name="Local Preview", family="local")
        heavy_version = ModelVersion.objects.create(
            model=model,
            version="heavy",
            license_name="MIT",
            minimum_vram_mb=LOCAL_MAX_VRAM_MB + 1024,
            supported_tasks=["text_to_video"],
        )
        light_version = ModelVersion.objects.create(
            model=model,
            version="light",
            license_name="MIT",
            minimum_vram_mb=1024,
            supported_tasks=["text_to_video"],
        )
        heavy_dep = ProviderModel.objects.create(
            provider=local_provider,
            model_version=heavy_version,
            external_model_id="heavy",
            is_enabled=True,
        )
        hosted_dep = ProviderModel.objects.create(
            provider=hosted_provider,
            model_version=light_version,
            external_model_id="hosted-light",
            is_enabled=True,
        )

        with patch("inference.adapters.shutil.which", return_value="ffmpeg"):
            ok_heavy, _ = check_deployment_availability(heavy_dep)
            ok_hosted, _ = check_deployment_availability(hosted_dep)
            self.assertFalse(ok_heavy)
            self.assertFalse(ok_hosted)
            with self.assertRaises(ValidationError):
                select_default_local_deployment(mode="text_to_video")

            light_dep = ProviderModel.objects.create(
                provider=local_provider,
                model_version=light_version,
                external_model_id="light",
                is_enabled=True,
            )
            self.assertEqual(
                select_default_local_deployment(mode="text_to_video").pk,
                light_dep.pk,
            )

    def test_ffmpeg_preview_is_not_available_for_image_generation(self):
        provider = AIProvider.objects.create(
            name="Local preview",
            slug="local-preview-image-check",
            adapter_key="local_ffmpeg",
            execution_mode=AIProvider.ExecutionMode.LOCAL,
            cost_policy=AIProvider.CostPolicy.NO_COST,
            is_active=True,
        )
        model = AIModel.objects.create(name="Preview image task", family="preview")
        version = ModelVersion.objects.create(
            model=model,
            version="1",
            license_name="Test license",
            supported_tasks=["image_generation"],
        )
        deployment = ProviderModel.objects.create(
            provider=provider,
            model_version=version,
            external_model_id="preview-image-task",
            is_enabled=True,
        )

        with patch("inference.adapters.shutil.which", return_value="ffmpeg"):
            available, reason = check_deployment_availability(
                deployment,
                mode="image_generation",
            )

        self.assertFalse(available)
        self.assertIn("adapter does not support image_generation", reason)
