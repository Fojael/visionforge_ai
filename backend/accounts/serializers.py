from collections.abc import Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers
from rest_framework_simplejwt.exceptions import InvalidToken
from rest_framework_simplejwt.serializers import (
    TokenObtainPairSerializer,
    TokenRefreshSerializer,
)

from .managers import UserManager
from .models import User, UserProfile
from .services import register_user


def _validation_detail(exc):
    if hasattr(exc, "message_dict"):
        return exc.message_dict
    return exc.messages


class StrictFieldsMixin:
    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            writable_fields = {
                name for name, field in self.fields.items() if not field.read_only
            }
            unknown_fields = set(data) - writable_fields
            if unknown_fields:
                raise serializers.ValidationError(
                    {
                        field: "This field is not allowed."
                        for field in sorted(unknown_fields)
                    }
                )
        return super().to_internal_value(data)


class UserProfileSerializer(
    StrictFieldsMixin,
    serializers.ModelSerializer,
):
    class Meta:
        model = UserProfile
        fields = (
            "id",
            "display_name",
            "locale",
            "timezone",
            "preferences",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "created_at", "updated_at")

    def validate_timezone(self, value):
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise serializers.ValidationError(
                "Enter a valid IANA timezone."
            ) from exc
        return value

    def validate_preferences(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("Preferences must be an object.")
        return value


class SafeUserSerializer(serializers.ModelSerializer):
    profile = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = (
            "id",
            "email",
            "first_name",
            "last_name",
            "created_at",
            "profile",
        )
        read_only_fields = fields

    def get_profile(self, user):
        try:
            profile = user.profile
        except UserProfile.DoesNotExist:
            return None
        return UserProfileSerializer(profile).data


class RegistrationSerializer(StrictFieldsMixin, serializers.ModelSerializer):
    password = serializers.CharField(
        write_only=True,
        trim_whitespace=False,
        max_length=128,
    )
    profile = UserProfileSerializer(required=False)

    class Meta:
        model = User
        fields = ("email", "password", "first_name", "last_name", "profile")

    def validate_email(self, value):
        email = UserManager.normalize_email(value)
        if User.objects.filter(email__iexact=email).exists():
            raise serializers.ValidationError(
                "A user with this email already exists."
            )
        return email

    def validate(self, attrs):
        candidate = User(
            email=attrs["email"],
            first_name=attrs.get("first_name", ""),
            last_name=attrs.get("last_name", ""),
        )
        try:
            validate_password(attrs["password"], user=candidate)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(
                {"password": _validation_detail(exc)}
            ) from exc
        return attrs

    def create(self, validated_data):
        profile_data = validated_data.pop("profile", {})
        try:
            return register_user(
                email=validated_data["email"],
                password=validated_data["password"],
                first_name=validated_data.get("first_name", ""),
                last_name=validated_data.get("last_name", ""),
                profile_data=profile_data,
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(_validation_detail(exc)) from exc


class EmailTokenObtainPairSerializer(
    StrictFieldsMixin,
    TokenObtainPairSerializer,
):
    def validate(self, attrs):
        attrs[self.username_field] = UserManager.normalize_email(
            attrs[self.username_field]
        )
        data = super().validate(attrs)
        data["user"] = SafeUserSerializer(self.user).data
        return data


class SafeTokenRefreshSerializer(
    StrictFieldsMixin,
    TokenRefreshSerializer,
):
    def validate(self, attrs):
        try:
            return super().validate(attrs)
        except User.DoesNotExist as exc:
            raise InvalidToken("Invalid or expired refresh token.") from exc
        except DjangoValidationError as exc:
            raise InvalidToken("Invalid or expired refresh token.") from exc


class LogoutSerializer(StrictFieldsMixin, serializers.Serializer):
    refresh = serializers.CharField(
        write_only=True,
        trim_whitespace=False,
    )
