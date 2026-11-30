import uuid

from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.functions import Lower

from common.models import UUIDTimestampedModel, validate_versioned_config
from .managers import UserManager


class User(AbstractUser):
    username = None
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField("email address", unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    anonymized_at = models.DateTimeField(null=True, blank=True)

    objects = UserManager()

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []

    class Meta:
        constraints = [
            models.UniqueConstraint(
                Lower("email"),
                name="accounts_user_email_ci_uniq",
            ),
        ]

    def clean(self):
        super().clean()
        self.email = UserManager.normalize_email(self.email)

    def save(self, *args, **kwargs):
        self.email = UserManager.normalize_email(self.email)
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *_args, **_kwargs):
        raise ValidationError("Use the account anonymization workflow.")


class UserProfile(UUIDTimestampedModel):
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name="profile",
    )
    display_name = models.CharField(max_length=120, blank=True)
    locale = models.CharField(max_length=20, default="en-us")
    timezone = models.CharField(max_length=64, default="UTC")
    preferences = models.JSONField(default=dict, blank=True)
    preferences_schema_version = models.PositiveSmallIntegerField(default=1)

    class Meta:
        indexes = [
            models.Index(fields=["locale"], name="profile_locale_idx"),
        ]

    def clean(self):
        validate_versioned_config(
            self.preferences,
            self.preferences_schema_version,
            "preferences",
            {
                1: {
                    "theme": lambda value: isinstance(value, str)
                    and value in {"system", "light", "dark"}
                }
            },
        )
