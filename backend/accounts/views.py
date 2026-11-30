from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from rest_framework import serializers, status
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken
from rest_framework_simplejwt.tokens import RefreshToken, UntypedToken
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from .models import User
from .serializers import (
    EmailTokenObtainPairSerializer,
    LogoutSerializer,
    RegistrationSerializer,
    SafeTokenRefreshSerializer,
    SafeUserSerializer,
    UserProfileSerializer,
)
from .services import (
    get_or_create_user_profile,
    update_user_profile,
)


def _validation_detail(exc):
    if hasattr(exc, "message_dict"):
        return exc.message_dict
    return exc.messages


class RegistrationView(APIView):
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = "auth_register"

    def post(self, request):
        serializer = RegistrationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        return Response(
            SafeUserSerializer(user).data,
            status=status.HTTP_201_CREATED,
        )


class EmailLoginView(TokenObtainPairView):
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = "auth_login"
    serializer_class = EmailTokenObtainPairSerializer

    def post(self, request, *args, **kwargs):
        try:
            return super().post(request, *args, **kwargs)
        except AuthenticationFailed:
            return Response(
                {"detail": "Invalid email or password."},
                status=status.HTTP_401_UNAUTHORIZED,
            )


class SafeTokenRefreshView(TokenRefreshView):
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = "auth_refresh"
    serializer_class = SafeTokenRefreshSerializer

    def post(self, request, *args, **kwargs):
        try:
            return super().post(request, *args, **kwargs)
        except (
            InvalidToken,
            AuthenticationFailed,
            User.DoesNotExist,
            DjangoValidationError,
        ):
            return Response(
                {"detail": "Invalid or expired refresh token."},
                status=status.HTTP_401_UNAUTHORIZED,
            )


class LogoutView(APIView):
    permission_classes = (IsAuthenticated,)

    @transaction.atomic
    def post(self, request):
        serializer = LogoutSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        raw_token = serializer.validated_data["refresh"]

        try:
            verified_token = UntypedToken(raw_token)
        except TokenError:
            return Response(
                {"detail": "Invalid or expired refresh token."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if (
            verified_token.get("token_type") != "refresh"
            or str(verified_token.get("user_id")) != str(request.user.pk)
        ):
            return Response(
                {"detail": "Invalid or expired refresh token."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            RefreshToken(raw_token).blacklist()
        except TokenError:
            already_blacklisted = BlacklistedToken.objects.filter(
                token__jti=verified_token.get("jti"),
                token__user=request.user,
            ).exists()
            if not already_blacklisted:
                return Response(
                    {"detail": "Invalid or expired refresh token."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        return Response(status=status.HTTP_204_NO_CONTENT)


class CurrentUserView(APIView):
    permission_classes = (IsAuthenticated,)

    def get(self, request):
        get_or_create_user_profile(request.user)
        return Response(SafeUserSerializer(request.user).data)


class UserProfileView(APIView):
    permission_classes = (IsAuthenticated,)

    def get(self, request):
        profile = get_or_create_user_profile(request.user)
        return Response(UserProfileSerializer(profile).data)

    def patch(self, request):
        profile = get_or_create_user_profile(request.user)
        serializer = UserProfileSerializer(
            profile,
            data=request.data,
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        try:
            profile = update_user_profile(
                request.user,
                serializer.validated_data,
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(_validation_detail(exc)) from exc
        return Response(UserProfileSerializer(profile).data)
