from django.urls import path

from .views import (
    CurrentUserView,
    EmailLoginView,
    LogoutView,
    RegistrationView,
    SafeTokenRefreshView,
)

urlpatterns = [
    path("register/", RegistrationView.as_view(), name="register"),
    path("login/", EmailLoginView.as_view(), name="login"),
    path("token/refresh/", SafeTokenRefreshView.as_view(), name="token-refresh"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("me/", CurrentUserView.as_view(), name="current-user"),
]
