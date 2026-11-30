from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from projects.models import VideoProject
from .managers import UserManager
from .models import User, UserProfile


def register_user(*, email, password, first_name="", last_name="", profile_data=None):
    normalized_email = UserManager.normalize_email(email)
    profile_data = profile_data or {}
    allowed_profile_fields = {
        "display_name",
        "locale",
        "timezone",
        "preferences",
    }
    if set(profile_data) - allowed_profile_fields:
        raise ValidationError({"profile": "Unsupported profile fields."})

    try:
        with transaction.atomic():
            user = User.objects.create_user(
                normalized_email,
                password,
                first_name=first_name,
                last_name=last_name,
            )
            UserProfile.objects.create(user=user, **profile_data)
            return user
    except IntegrityError as exc:
        if User.objects.filter(email__iexact=normalized_email).exists():
            raise ValidationError(
                {"email": "A user with this email already exists."}
            ) from exc
        raise


@transaction.atomic
def get_or_create_user_profile(user):
    profile, _created = UserProfile.objects.get_or_create(user=user)
    return profile


@transaction.atomic
def update_user_profile(user, changes):
    allowed_fields = {
        "display_name",
        "locale",
        "timezone",
        "preferences",
    }
    if set(changes) - allowed_fields:
        raise ValidationError({"profile": "Unsupported profile fields."})

    profile = UserProfile.objects.select_for_update().get(user=user)
    if changes:
        for field, value in changes.items():
            setattr(profile, field, value)
        profile.save(update_fields=[*changes, "updated_at"])
    return profile


@transaction.atomic
def anonymize_account(user_id):
    user = User.objects.select_for_update().get(pk=user_id)
    if user.anonymized_at:
        return user

    now = timezone.now()
    retention_until = now + timedelta(
        days=settings.VISIONFORGE_PROJECT_RETENTION_DAYS
    )
    VideoProject.objects.filter(owner=user).update(
        deleted_at=now,
        retention_until=retention_until,
        updated_at=now,
    )

    profile = getattr(user, "profile", None)
    if profile is not None:
        profile.delete()

    user.email = f"deleted+{user.pk.hex}@example.invalid"
    user.first_name = ""
    user.last_name = ""
    user.is_active = False
    user.is_staff = False
    user.is_superuser = False
    user.anonymized_at = now
    user.set_unusable_password()
    user.groups.clear()
    user.user_permissions.clear()
    user.save(
        update_fields=[
            "email",
            "first_name",
            "last_name",
            "is_active",
            "is_staff",
            "is_superuser",
            "anonymized_at",
            "password",
            "updated_at",
        ]
    )
    return user
