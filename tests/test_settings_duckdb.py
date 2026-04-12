DATABASES = {
    "default": {
        "ENGINE": "django_duckdb.backend",
        "NAME": ":memory:",
    },
    "other": {
        "ENGINE": "django_duckdb.backend",
        "NAME": ":memory:",
    },
}

SECRET_KEY = "django_tests_secret_key"
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = False
