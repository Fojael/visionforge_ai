from datetime import timedelta
import re
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from common.models import UUIDTimestampedModel, validate_versioned_config


class AIProvider(UUIDTimestampedModel):
    class ExecutionMode(models.TextChoices):
        LOCAL = "local", "Local"
        HOSTED = "hosted", "Hosted"
        USER_MANAGED = "user_managed", "User-managed remote"

    class CostPolicy(models.TextChoices):
        NO_COST = "no_cost", "No provider charge"
        FREE_LIMITED = "free_limited", "Free with limits"
        PAID_OPT_IN = "paid_opt_in", "Paid, explicit opt-in required"
        UNKNOWN_DISABLED = "unknown_disabled", "Unknown cost, disabled"

    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=80, unique=True)
    adapter_key = models.CharField(max_length=100)
    execution_mode = models.CharField(
        max_length=20,
        choices=ExecutionMode.choices,
        default=ExecutionMode.LOCAL,
    )
    cost_policy = models.CharField(
        max_length=24,
        choices=CostPolicy.choices,
        default=CostPolicy.NO_COST,
    )
    endpoint_url = models.URLField(blank=True)
    terms_url = models.URLField(blank=True)
    free_quota = models.JSONField(default=dict, blank=True)
    free_quota_schema_version = models.PositiveSmallIntegerField(default=1)
    last_terms_verified_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=False)

    class Meta:
        indexes = [
            models.Index(
                fields=["execution_mode", "is_active"],
                name="provider_mode_active_idx",
            ),
        ]

    def clean(self):
        validate_versioned_config(
            self.free_quota,
            self.free_quota_schema_version,
            "free_quota",
            {
                1: {
                    "requests_per_day": lambda value: type(value) is int
                    and value > 0,
                    "requests_per_minute": lambda value: type(value) is int
                    and value > 0,
                    "concurrent_jobs": lambda value: type(value) is int
                    and value > 0,
                }
            },
        )
        for field_name in ("endpoint_url", "terms_url"):
            url = getattr(self, field_name)
            parsed_url = urlsplit(url) if url else None
            if parsed_url and (
                parsed_url.username
                or parsed_url.password
                or parsed_url.query
                or parsed_url.fragment
                or re.search(
                    r"(?:api[_-]?key|authorization|password|secret|signature|token)",
                    url,
                    re.IGNORECASE,
                )
            ):
                raise ValidationError(
                    {field_name: "Provider URLs must not contain credentials or tokens."}
                )
        if (
            self.execution_mode == self.ExecutionMode.LOCAL
            and self.cost_policy != self.CostPolicy.NO_COST
        ):
            raise ValidationError(
                {"cost_policy": "Local providers must use the no-cost policy."}
            )
        if (
            self.execution_mode != self.ExecutionMode.LOCAL
            and self.cost_policy == self.CostPolicy.NO_COST
        ):
            raise ValidationError(
                {"cost_policy": "Remote providers must declare a cost or quota policy."}
            )
        if (
            self.execution_mode == self.ExecutionMode.HOSTED
            and self.cost_policy == self.CostPolicy.FREE_LIMITED
            and (not self.terms_url or not self.last_terms_verified_at)
        ):
            raise ValidationError(
                {
                    "terms_url": (
                        "A hosted free provider needs verified terms and quota "
                        "metadata."
                    )
                }
            )
        if (
            self.execution_mode == self.ExecutionMode.HOSTED
            and self.cost_policy == self.CostPolicy.FREE_LIMITED
            and not self.free_quota
        ):
            raise ValidationError(
                {"free_quota": "Hosted free providers must declare their usage limits."}
            )
        if (
            self.execution_mode == self.ExecutionMode.HOSTED
            and self.cost_policy == self.CostPolicy.FREE_LIMITED
            and self.last_terms_verified_at
            and self.last_terms_verified_at < timezone.now() - timedelta(days=90)
        ):
            raise ValidationError(
                {"last_terms_verified_at": "Re-verify hosted free-tier terms every 90 days."}
            )
        if (
            self.last_terms_verified_at
            and self.last_terms_verified_at > timezone.now()
        ):
            raise ValidationError(
                {"last_terms_verified_at": "Verification time cannot be in the future."}
            )
        if (
            self.cost_policy == self.CostPolicy.UNKNOWN_DISABLED
            and self.is_active
        ):
            raise ValidationError(
                {"is_active": "Providers with unknown costs must remain disabled."}
            )
        if (
            self.cost_policy == self.CostPolicy.PAID_OPT_IN
            and self.execution_mode == self.ExecutionMode.LOCAL
        ):
            raise ValidationError(
                {"cost_policy": "Local providers cannot be configured as paid."}
            )
        if (
            self.cost_policy == self.CostPolicy.FREE_LIMITED
            and self.execution_mode != self.ExecutionMode.HOSTED
        ):
            raise ValidationError(
                {"cost_policy": "Free-tier quota policies apply only to hosted providers."}
            )

    def permits_execution(self, *, paid_usage_authorized=False):
        if not self.is_active or self.cost_policy == self.CostPolicy.UNKNOWN_DISABLED:
            return False
        if self.cost_policy == self.CostPolicy.PAID_OPT_IN:
            return paid_usage_authorized
        if self.cost_policy == self.CostPolicy.FREE_LIMITED:
            return bool(
                self.terms_url
                and self.last_terms_verified_at
                and self.last_terms_verified_at
                >= timezone.now() - timedelta(days=90)
            )
        return True


class AIModel(UUIDTimestampedModel):
    name = models.CharField(max_length=160)
    family = models.CharField(max_length=100, blank=True)
    description = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["name", "family"],
                name="ai_model_name_family_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["family", "name"], name="ai_model_family_name_idx"),
        ]


class ModelVersion(UUIDTimestampedModel):
    model = models.ForeignKey(
        AIModel,
        on_delete=models.PROTECT,
        related_name="versions",
    )
    version = models.CharField(max_length=80)
    license_name = models.CharField(max_length=120)
    license_url = models.URLField(blank=True)
    model_card_url = models.URLField(blank=True)
    checksum_sha256 = models.CharField(max_length=64, blank=True)
    minimum_vram_mb = models.PositiveIntegerField(null=True, blank=True)
    supported_tasks = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["model", "version"],
                name="model_version_model_version_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["model", "is_active"],
                name="model_version_active_idx",
            ),
        ]

    def clean(self):
        if self.checksum_sha256 and (
            len(self.checksum_sha256) != 64
            or any(char not in "0123456789abcdefABCDEF" for char in self.checksum_sha256)
        ):
            raise ValidationError(
                {"checksum_sha256": "Must be a 64-character SHA-256 checksum."}
            )
        if not isinstance(self.supported_tasks, list) or not all(
            isinstance(task, str) and task for task in self.supported_tasks
        ):
            raise ValidationError(
                {"supported_tasks": "Must be a list of non-empty task names."}
            )
        supported = {
            "text_to_video",
            "image_to_video",
            "video_to_video",
            "animation",
            "image_generation",
            "audio_generation",
            "narration",
            "render",
            "storyboard",
        }
        if any(task not in supported for task in self.supported_tasks):
            raise ValidationError(
                {"supported_tasks": "One or more task names are unsupported."}
            )


class ProviderModel(UUIDTimestampedModel):
    provider = models.ForeignKey(
        AIProvider,
        on_delete=models.PROTECT,
        related_name="deployments",
    )
    model_version = models.ForeignKey(
        ModelVersion,
        on_delete=models.PROTECT,
        related_name="deployments",
    )
    external_model_id = models.CharField(max_length=180)
    limits = models.JSONField(default=dict, blank=True)
    limits_schema_version = models.PositiveSmallIntegerField(default=1)
    is_enabled = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "external_model_id"],
                name="provider_external_model_uniq",
            ),
            models.UniqueConstraint(
                fields=["provider", "model_version"],
                name="provider_model_version_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["provider", "is_enabled"],
                name="provider_model_enabled_idx",
            ),
        ]

    def clean(self):
        validate_versioned_config(
            self.limits,
            self.limits_schema_version,
            "limits",
            {
                1: {
                    "max_duration_seconds": lambda value: type(value) is int
                    and 1 <= value <= 300,
                    "max_concurrent_jobs": lambda value: type(value) is int
                    and value > 0,
                }
            },
        )
        if self.is_enabled and self.provider_id and not self.provider.is_active:
            raise ValidationError(
                {"provider": "Inactive providers cannot expose deployments."}
            )
        if (
            self.is_enabled
            and self.provider_id
            and self.provider.cost_policy == AIProvider.CostPolicy.UNKNOWN_DISABLED
        ):
            raise ValidationError(
                {"provider": "Providers with unknown costs cannot be enabled."}
            )
        if (
            self.is_enabled
            and self.model_version_id
            and not self.model_version.is_active
        ):
            raise ValidationError(
                {"model_version": "Inactive model versions cannot be deployed."}
            )


class ComputeResource(UUIDTimestampedModel):
    class ResourceType(models.TextChoices):
        CPU = "cpu", "CPU"
        GPU = "gpu", "GPU"
        REMOTE_GPU = "remote_gpu", "Remote GPU"

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="compute_resources",
    )
    provider = models.ForeignKey(
        AIProvider,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="compute_resources",
    )
    name = models.CharField(max_length=120)
    resource_type = models.CharField(max_length=16, choices=ResourceType.choices)
    hardware = models.JSONField(default=dict, blank=True)
    hardware_schema_version = models.PositiveSmallIntegerField(default=1)
    memory_mb = models.PositiveIntegerField(null=True, blank=True)
    is_enabled = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(owner__isnull=False)
                    | models.Q(provider__isnull=False)
                ),
                name="compute_resource_owner_or_provider_ck",
            ),
        ]
        indexes = [
            models.Index(
                fields=["owner", "resource_type", "is_enabled"],
                name="compute_owner_type_active_idx",
            ),
            models.Index(
                fields=["provider", "resource_type", "is_enabled"],
                name="compute_provider_active_idx",
            ),
        ]

    def clean(self):
        validate_versioned_config(
            self.hardware,
            self.hardware_schema_version,
            "hardware",
            {
                1: {
                    "device_name": lambda value: isinstance(value, str)
                    and len(value) <= 120,
                    "driver_version": lambda value: isinstance(value, str)
                    and len(value) <= 80,
                    "vram_mb": lambda value: type(value) is int and value > 0,
                }
            },
        )
