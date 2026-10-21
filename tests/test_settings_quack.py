# Django's test suite against a Quack server: `runtests.py --quack` starts one
# (tests/quack_server.py) and passes its URI and token through the
# environment.  Each alias gets its own server-side test database.
import os
import warnings

# The fallbacks only let the module be imported outside runtests.py (pytest
# collects test_*.py); connecting with them fails, naming the variable.
_URI = os.environ.get("DJANGO_DUCKDB_QUACK_URI", "quack:set-DJANGO_DUCKDB_QUACK_URI")

_OPTIONS = {
    "quack_token": os.environ.get("DJANGO_DUCKDB_QUACK_TOKEN", "unset"),
    # TODO(#323): testing-only workaround until Quack binds parameters.
    "inline_parameters_for_testing": True,
}

DATABASES = {
    alias: {
        "ENGINE": "django_duckdb.backend",
        "NAME": _URI,
        "OPTIONS": dict(_OPTIONS),
    }
    for alias in ("default", "other")
}

SECRET_KEY = "django_tests_secret_key"
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = False

# Django's runtests.py turns RuntimeWarnings into errors; the inlining warning
# is expected here.  TODO(#323): remove with the option.
warnings.filterwarnings(
    "ignore", message="django-duckdb is inlining", category=RuntimeWarning
)
