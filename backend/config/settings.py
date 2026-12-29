
"""
Django settings for VisionForge AI.
"""

import os
from datetime import timedelta
from pathlib import Path

from dotenv import load_dotenv
from django.core.exceptions import ImproperlyConfigured


# --------------------------------------------------
# PROJECT PATHS
# --------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent.parent


def positive_integer_setting(name, default):
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError as exc:
        raise ImproperlyConfigured(f"{name} must be a positive integer.") from exc
    if value < 1:
        raise ImproperlyConfigured(f"{name} must be a positive integer.")
    return value

# Load environment variables from project root
ENV_FILE = BASE_DIR.parent / ".env"
load_dotenv(ENV_FILE)


# --------------------------------------------------
# SECURITY
# --------------------------------------------------

SECRET_KEY = os.getenv("DJANGO_SECRET_KEY")

if not SECRET_KEY:
    raise ImproperlyConfigured(
        "DJANGO_SECRET_KEY is missing. Check your project-root .env file."
    )

DEBUG = os.getenv("DJANGO_DEBUG", "False").lower() == "true"

ALLOWED_HOSTS = [
    host.strip()
    for host in os.getenv(
        "DJANGO_ALLOWED_HOSTS", "127.0.0.1,localhost"
    ).split(",")
    if host.strip()
]


# --------------------------------------------------
# APPLICATIONS
# --------------------------------------------------

INSTALLED_APPS = [
    # Django built-in applications
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",

    # Django REST Framework
    "rest_framework",
    "rest_framework_simplejwt.token_blacklist",
    "api.apps.ApiConfig",
    "accounts.apps.AccountsConfig",
    "projects.apps.ProjectsConfig",
    "inference.apps.InferenceConfig",
    "generation.apps.GenerationConfig",
    "assets.apps.AssetsConfig",
]

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework_simplejwt.authentication.JWTAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "auth_register": "5/hour",
        "auth_login": "10/minute",
        "auth_refresh": "30/minute",
    },
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=10),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=7),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "ALGORITHM": "HS256",
    "SIGNING_KEY": SECRET_KEY,
    "AUTH_HEADER_TYPES": ("Bearer",),
    "USER_ID_FIELD": "id",
    "USER_ID_CLAIM": "user_id",
    "UPDATE_LAST_LOGIN": False,
}


# --------------------------------------------------
# MIDDLEWARE
# --------------------------------------------------

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "assets.middleware.AssetUploadRequestLimitMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]


# --------------------------------------------------
# URL AND TEMPLATE CONFIGURATION
# --------------------------------------------------

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

AUTH_USER_MODEL = "accounts.User"


# --------------------------------------------------
# DATABASE - POSTGRESQL
# --------------------------------------------------

DB_NAME = os.getenv("DB_NAME")
DB_USER = os.getenv("DB_USER")
DB_PASSWORD = os.getenv("DB_PASSWORD")
DB_HOST = os.getenv("DB_HOST", "127.0.0.1")
DB_PORT = os.getenv("DB_PORT", "5432")

required_db_settings = {
    "DB_NAME": DB_NAME,
    "DB_USER": DB_USER,
    "DB_PASSWORD": DB_PASSWORD,
}

missing_db_settings = [
    key for key, value in required_db_settings.items() if not value
]

if missing_db_settings:
    raise ImproperlyConfigured(
        "Missing database settings in .env: "
        + ", ".join(missing_db_settings)
    )

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": DB_NAME,
        "USER": DB_USER,
        "PASSWORD": DB_PASSWORD,
        "HOST": DB_HOST,
        "PORT": DB_PORT,
        "CONN_MAX_AGE": 60,
    }
}


# --------------------------------------------------
# PASSWORD VALIDATION
# --------------------------------------------------

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]


# --------------------------------------------------
# INTERNATIONALIZATION
# --------------------------------------------------

LANGUAGE_CODE = "en-us"

TIME_ZONE = os.getenv("TIME_ZONE", "Asia/Dhaka")

USE_I18N = True

USE_TZ = True


# --------------------------------------------------
# STATIC FILES
# --------------------------------------------------

STATIC_URL = "static/"

MEDIA_ROOT = Path(
    os.getenv("MEDIA_ROOT", str(BASE_DIR.parent / "data" / "media"))
).resolve()
VISIONFORGE_MAX_ASSET_BYTES = positive_integer_setting(
    "VISIONFORGE_MAX_ASSET_BYTES", 256 * 1024 * 1024
)
VISIONFORGE_PROJECT_RETENTION_DAYS = positive_integer_setting(
    "VISIONFORGE_PROJECT_RETENTION_DAYS", 30
)
FFPROBE_BINARY = os.getenv("FFPROBE_BINARY", "ffprobe")
STABLE_DIFFUSION_CPP_BINARY = os.getenv(
    "STABLE_DIFFUSION_CPP_BINARY",
    r"D:\VisionForgeAI\runtime\stable-diffusion.cpp\master-1352-400a530\sd-cli.exe",
)
STABLE_DIFFUSION_CPP_BACKEND = os.getenv("STABLE_DIFFUSION_CPP_BACKEND", "cpu")
STABLE_DIFFUSION_CPP_MODEL = os.getenv(
    "STABLE_DIFFUSION_CPP_MODEL",
    r"D:\VisionForgeAI\models\sdxs-512-tinySDdistilled_Q8_0.gguf",
)
STABLE_DIFFUSION_CPP_TIMEOUT_SECONDS = positive_integer_setting(
    "STABLE_DIFFUSION_CPP_TIMEOUT_SECONDS", 900
)
STABLE_DIFFUSION_CPP_MAX_DIMENSION = positive_integer_setting(
    "STABLE_DIFFUSION_CPP_MAX_DIMENSION", 512
)
STABLE_DIFFUSION_CPP_MAX_STEPS = positive_integer_setting(
    "STABLE_DIFFUSION_CPP_MAX_STEPS", 4
)

# Upload handling thresholds are not a substitute for web-server/reverse-proxy
# limits. The application middleware permits 256 MiB plus 16 MiB multipart
# overhead; production proxies should enforce the same 272 MiB request limit.
VISIONFORGE_REQUEST_BODY_LIMIT_BYTES = 272 * 1024 * 1024
DATA_UPLOAD_MAX_MEMORY_SIZE = VISIONFORGE_REQUEST_BODY_LIMIT_BYTES
FILE_UPLOAD_MAX_MEMORY_SIZE = 16 * 1024 * 1024
DATA_UPLOAD_MAX_NUMBER_FIELDS = 1000

STORAGES = {
    "default": {
        "BACKEND": os.getenv(
            "DJANGO_STORAGE_BACKEND",
            "django.core.files.storage.FileSystemStorage",
        ),
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}


# --------------------------------------------------
# DEFAULT PRIMARY KEY
# --------------------------------------------------

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
