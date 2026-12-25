from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import authenticate
from django.contrib.auth.models import Group, Permission
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import Client, TestCase
from rest_framework.test import APIClient
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from projects.models import VideoProject
from .models import User, UserProfile
from .services import anonymize_account


class UserAuthenticationTests(TestCase):
    def test_email_is_trimmed_casefolded_and_used_for_login(self):
        user = User.objects.create_user(
            "  VisionForge.User@Example.com ",
            "Strong-Test-Password-123!",
        )

        self.assertEqual(user.email, "visionforge.user@example.com")
        self.assertTrue(user.check_password("Strong-Test-Password-123!"))
        authenticated = authenticate(
            username="VISIONFORGE.USER@EXAMPLE.COM",
            password="Strong-Test-Password-123!",
        )
        self.assertEqual(authenticated.pk, user.pk)

    def test_database_rejects_case_insensitive_duplicate_emails(self):
        User.objects.create_user("duplicate@example.com", "Password-123!")
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                User.objects.bulk_create(
                    [
                        User(email="Duplicate@Example.com"),
                    ]
                )

    def test_groups_permissions_and_sessions_remain_available(self):
        user = User.objects.create_user("member@example.com", "Password-123!")
        group = Group.objects.create(name="project-editors")
        permission = Permission.objects.get(
            content_type__app_label="accounts",
            codename="add_user",
        )
        group.permissions.add(permission)
        user.groups.add(group)

        self.assertTrue(user.has_perm("accounts.add_user"))
        client = Client()
        client.force_login(user)
        self.assertEqual(client.session["_auth_user_id"], str(user.pk))

    def test_account_anonymization_disables_login_and_starts_retention(self):
        user = User.objects.create_user("private@example.com", "Password-123!")
        UserProfile.objects.create(user=user, display_name="Private name")
        project = VideoProject.objects.create(
            owner=user,
            title="Private project",
            slug="private-project",
        )

        anonymized = anonymize_account(user.pk)
        project.refresh_from_db()

        self.assertFalse(anonymized.is_active)
        self.assertIsNotNone(anonymized.anonymized_at)
        self.assertTrue(anonymized.email.endswith("@example.invalid"))
        self.assertIsNone(authenticate(
            username="private@example.com",
            password="Password-123!",
        ))
        self.assertIsNotNone(project.deleted_at)
        self.assertGreater(project.retention_until, project.deleted_at)
        with self.assertRaises(UserProfile.DoesNotExist):
            UserProfile.objects.get(user=anonymized)

    def test_account_and_project_hard_deletion_are_blocked(self):
        user = User.objects.create_user("retained@example.com", "Password-123!")
        project = VideoProject.objects.create(
            owner=user,
            title="Retained project",
            slug="retained-project",
        )

        with self.assertRaises(ValidationError):
            user.delete()
        with self.assertRaises(ValidationError):
            project.delete()

    def test_blank_email_is_rejected(self):
        with self.assertRaises((ValueError, ValidationError)):
            User.objects.create_user("", "Password-123!")


class AuthenticationAPITestMixin:
    password = "Violet!River-Quartz-4837"

    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.client = APIClient()


class RegistrationAPITests(AuthenticationAPITestMixin, TestCase):
    def test_registration_normalizes_email_hashes_password_and_creates_profile(self):
        response = self.client.post(
            "/api/v1/auth/register/",
            {
                "email": "  VisionForge.User@Example.com ",
                "password": self.password,
                "first_name": "Vision",
                "last_name": "Forge",
                "profile": {
                    "display_name": "VisionForge",
                    "locale": "en-us",
                    "timezone": "Asia/Dhaka",
                    "preferences": {"theme": "dark"},
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["email"], "visionforge.user@example.com")
        self.assertNotIn("password", response.data)
        user = User.objects.get(email="visionforge.user@example.com")
        self.assertTrue(user.check_password(self.password))
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertEqual(user.profile.display_name, "VisionForge")
        self.assertEqual(user.profile.preferences, {"theme": "dark"})

    def test_registration_rejects_case_insensitive_duplicate_email(self):
        User.objects.create_user("duplicate@example.com", self.password)

        response = self.client.post(
            "/api/v1/auth/register/",
            {
                "email": "Duplicate@Example.com",
                "password": self.password,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            User.objects.filter(email__iexact="duplicate@example.com").count(),
            1,
        )

    def test_registration_rejects_weak_passwords(self):
        response = self.client.post(
            "/api/v1/auth/register/",
            {
                "email": "weak@example.com",
                "password": "123",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("password", response.data)
        self.assertFalse(User.objects.filter(email="weak@example.com").exists())

    def test_registration_rejects_privilege_escalation_fields(self):
        response = self.client.post(
            "/api/v1/auth/register/",
            {
                "email": "attacker@example.com",
                "password": self.password,
                "is_staff": True,
                "is_superuser": True,
                "groups": [1],
            },
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(User.objects.filter(email="attacker@example.com").exists())


class LoginAPITests(AuthenticationAPITestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            "login@example.com",
            self.password,
            first_name="Login",
        )
        UserProfile.objects.create(user=self.user, display_name="Login User")

    def test_login_returns_tokens_and_a_safe_user_representation(self):
        response = self.client.post(
            "/api/v1/auth/login/",
            {
                "email": "LOGIN@EXAMPLE.COM",
                "password": self.password,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["access"])
        self.assertTrue(response.data["refresh"])
        self.assertEqual(response.data["user"]["id"], str(self.user.pk))
        self.assertNotIn("password", response.data["user"])
        self.assertNotIn("is_staff", response.data["user"])

    def test_invalid_unknown_and_inactive_credentials_are_indistinguishable(self):
        responses = [
            self.client.post(
                "/api/v1/auth/login/",
                {"email": "login@example.com", "password": "incorrect"},
                format="json",
            ),
            self.client.post(
                "/api/v1/auth/login/",
                {"email": "unknown@example.com", "password": "incorrect"},
                format="json",
            ),
        ]
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        responses.append(
            self.client.post(
                "/api/v1/auth/login/",
                {"email": "login@example.com", "password": self.password},
                format="json",
            )
        )

        self.assertEqual([response.status_code for response in responses], [401] * 3)
        self.assertEqual(
            [response.data for response in responses],
            [{"detail": "Invalid email or password."}] * 3,
        )


class TokenManagementAPITests(AuthenticationAPITestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            "tokens@example.com",
            self.password,
        )
        access = AccessToken.for_user(self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")

    def test_refresh_rotates_and_blacklists_the_previous_token(self):
        old_refresh = RefreshToken.for_user(self.user)
        old_token = str(old_refresh)

        response = self.client.post(
            "/api/v1/auth/token/refresh/",
            {"refresh": old_token},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["access"])
        self.assertTrue(response.data["refresh"])
        self.assertTrue(
            BlacklistedToken.objects.filter(token__jti=old_refresh["jti"]).exists()
        )
        self.assertNotEqual(response.data["refresh"], old_token)

    def test_refresh_rejects_invalid_and_blacklisted_tokens_generically(self):
        invalid_response = self.client.post(
            "/api/v1/auth/token/refresh/",
            {"refresh": "not-a-token"},
            format="json",
        )
        refresh = RefreshToken.for_user(self.user)
        refresh.blacklist()
        blacklisted_response = self.client.post(
            "/api/v1/auth/token/refresh/",
            {"refresh": str(refresh)},
            format="json",
        )

        self.assertEqual(invalid_response.status_code, 401)
        self.assertEqual(blacklisted_response.status_code, 401)
        self.assertEqual(
            invalid_response.data,
            {"detail": "Invalid or expired refresh token."},
        )
        self.assertEqual(blacklisted_response.data, invalid_response.data)

    def test_refresh_rejects_tokens_for_inactive_accounts(self):
        refresh = RefreshToken.for_user(self.user)
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])

        response = self.client.post(
            "/api/v1/auth/token/refresh/",
            {"refresh": str(refresh)},
            format="json",
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(
            response.data,
            {"detail": "Invalid or expired refresh token."},
        )

    def test_refresh_rejects_expired_refresh_token(self):
        expired_refresh = RefreshToken.for_user(self.user)
        expired_refresh.set_exp(lifetime=timedelta(seconds=-1))

        response = self.client.post(
            "/api/v1/auth/token/refresh/",
            {"refresh": str(expired_refresh)},
            format="json",
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(
            response.data,
            {"detail": "Invalid or expired refresh token."},
        )
        self.assertNotIn("access", response.data)
        self.assertNotIn("refresh", response.data)

    def test_refresh_rejects_access_token_substitution(self):
        access_token = AccessToken.for_user(self.user)

        response = self.client.post(
            "/api/v1/auth/token/refresh/",
            {"refresh": str(access_token)},
            format="json",
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(
            response.data,
            {"detail": "Invalid or expired refresh token."},
        )
        self.assertNotIn("access", response.data)
        self.assertNotIn("refresh", response.data)

    def test_logout_is_owner_scoped_and_safe_to_repeat(self):
        refresh = RefreshToken.for_user(self.user)
        raw_token = str(refresh)

        first_response = self.client.post(
            "/api/v1/auth/logout/",
            {"refresh": raw_token},
            format="json",
        )
        repeated_response = self.client.post(
            "/api/v1/auth/logout/",
            {"refresh": raw_token},
            format="json",
        )

        self.assertEqual(first_response.status_code, 204)
        self.assertEqual(repeated_response.status_code, 204)
        self.assertTrue(
            BlacklistedToken.objects.filter(token__jti=refresh["jti"]).exists()
        )

    def test_logout_rejects_other_users_and_expired_refresh_tokens(self):
        other_user = User.objects.create_user(
            "other@example.com",
            self.password,
        )
        other_refresh = RefreshToken.for_user(other_user)
        other_response = self.client.post(
            "/api/v1/auth/logout/",
            {"refresh": str(other_refresh)},
            format="json",
        )

        expired_refresh = RefreshToken.for_user(self.user)
        expired_refresh.set_exp(lifetime=timedelta(seconds=-1))
        expired_response = self.client.post(
            "/api/v1/auth/logout/",
            {"refresh": str(expired_refresh)},
            format="json",
        )

        self.assertEqual(other_response.status_code, 400)
        self.assertEqual(expired_response.status_code, 400)
        self.assertEqual(
            other_response.data,
            {"detail": "Invalid or expired refresh token."},
        )
        self.assertEqual(expired_response.data, other_response.data)

    def test_logout_and_private_endpoints_require_authentication(self):
        self.client.credentials()

        logout_response = self.client.post(
            "/api/v1/auth/logout/",
            {"refresh": "not-a-token"},
            format="json",
        )
        current_user_response = self.client.get("/api/v1/auth/me/")
        profile_response = self.client.get("/api/v1/accounts/profile/")

        self.assertEqual(logout_response.status_code, 401)
        self.assertEqual(current_user_response.status_code, 401)
        self.assertEqual(profile_response.status_code, 401)


class CurrentUserAndProfileAPITests(AuthenticationAPITestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            "profile@example.com",
            self.password,
            first_name="Profile",
            last_name="Owner",
        )
        UserProfile.objects.create(
            user=self.user,
            display_name="Original name",
        )
        access = AccessToken.for_user(self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")

    def test_current_user_returns_only_safe_fields(self):
        response = self.client.get("/api/v1/auth/me/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], str(self.user.pk))
        self.assertEqual(response.data["email"], "profile@example.com")
        self.assertEqual(response.data["first_name"], "Profile")
        self.assertEqual(response.data["profile"]["display_name"], "Original name")
        self.assertNotIn("password", response.data)
        self.assertNotIn("is_staff", response.data)
        self.assertNotIn("is_superuser", response.data)
        self.assertNotIn("groups", response.data)
        self.assertNotIn("user_permissions", response.data)

    def test_current_user_creates_a_default_profile_when_missing(self):
        user_without_profile = User.objects.create_user(
            "no-profile@example.com",
            self.password,
        )
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user_without_profile)}"
        )

        response = self.client.get("/api/v1/auth/me/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["profile"]["timezone"], "UTC")
        self.assertTrue(UserProfile.objects.filter(user=user_without_profile).exists())

    def test_profile_update_allows_safe_fields_and_rejects_protected_fields(self):
        response = self.client.patch(
            "/api/v1/accounts/profile/",
            {
                "display_name": "Updated name",
                "timezone": "Europe/London",
            },
            format="json",
        )
        protected_response = self.client.patch(
            "/api/v1/accounts/profile/",
            {
                "display_name": "Must not persist",
                "email": "changed@example.com",
                "is_superuser": True,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["display_name"], "Updated name")
        self.assertEqual(response.data["timezone"], "Europe/London")
        self.assertEqual(protected_response.status_code, 400)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "profile@example.com")
        self.assertFalse(self.user.is_superuser)
        self.assertEqual(self.user.profile.display_name, "Updated name")

    def test_profile_endpoint_is_scoped_to_the_authenticated_user(self):
        other_user = User.objects.create_user(
            "private-profile@example.com",
            self.password,
        )
        UserProfile.objects.create(
            user=other_user,
            display_name="Not this user's profile",
        )

        response = self.client.get("/api/v1/accounts/profile/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["display_name"], "Original name")
        self.assertNotEqual(
            response.data["display_name"],
            "Not this user's profile",
        )

    def test_profile_endpoint_rejects_invalid_timezone(self):
        response = self.client.patch(
            "/api/v1/accounts/profile/",
            {"timezone": "Not/A-Timezone"},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("timezone", response.data)

    def test_profile_endpoint_rejects_unexpected_nested_preferences(self):
        response = self.client.patch(
            "/api/v1/accounts/profile/",
            {"preferences": {"unexpected": True}},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("preferences", response.data)
        self.assertNotIn("Traceback", str(response.data))
        profile = UserProfile.objects.get(user=self.user)
        self.assertEqual(profile.preferences, {})
        self.assertEqual(profile.display_name, "Original name")


class LoginThrottleAPITests(AuthenticationAPITestMixin, TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)

    def test_login_is_rate_limited(self):
        with patch(
            "rest_framework.throttling.ScopedRateThrottle.THROTTLE_RATES",
            {"auth_login": "1/minute"},
        ):
            first_response = self.client.post(
                "/api/v1/auth/login/",
                {"email": "unknown@example.com", "password": "incorrect"},
                format="json",
            )
            second_response = self.client.post(
                "/api/v1/auth/login/",
                {"email": "unknown@example.com", "password": "incorrect"},
                format="json",
            )

        self.assertEqual(first_response.status_code, 401)
        self.assertEqual(second_response.status_code, 429)

    def test_registration_is_rate_limited_at_configured_rate(self):
        payload = {"email": "throttle-register@example.com", "password": "123"}
        statuses = [
            self.client.post(
                "/api/v1/auth/register/",
                payload,
                format="json",
            ).status_code
            for _ in range(5)
        ]
        sixth_response = self.client.post(
            "/api/v1/auth/register/",
            payload,
            format="json",
        )

        self.assertEqual(statuses, [400] * 5)
        self.assertEqual(sixth_response.status_code, 429)
        self.assertIn("detail", sixth_response.data)
        self.assertFalse(
            User.objects.filter(email="throttle-register@example.com").exists()
        )

    def test_refresh_is_rate_limited_at_configured_rate(self):
        statuses = [
            self.client.post(
                "/api/v1/auth/token/refresh/",
                {"refresh": "not-a-token"},
                format="json",
            ).status_code
            for _ in range(30)
        ]
        thirty_first_response = self.client.post(
            "/api/v1/auth/token/refresh/",
            {"refresh": "not-a-token"},
            format="json",
        )

        self.assertEqual(statuses, [401] * 30)
        self.assertEqual(thirty_first_response.status_code, 429)
        self.assertIn("detail", thirty_first_response.data)
