# File-backed TEST/NAME: Django's TransactionTestCase calls connections.close_all()
# between tests, which destroys :memory: DuckDB databases (native behaviour).
DATABASES = {
    "default": {
        "ENGINE": "django_duckdb.backend",
        "NAME": ":memory:",
        "TEST": {"NAME": "/tmp/django-duckdb-default-test.duckdb"},
    },
    "other": {
        "ENGINE": "django_duckdb.backend",
        "NAME": ":memory:",
        "TEST": {"NAME": "/tmp/django-duckdb-other-test.duckdb"},
    },
}

SECRET_KEY = "django_tests_secret_key"
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = False
