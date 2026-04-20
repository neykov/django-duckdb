"""
Tests for DuckDB DatabaseWrapper lifecycle hooks.

Covers the overridable ``get_s3_credentials()`` hook used by applications
that supply rotating credentials (IAM/IRSA, instance profiles, STS).
"""

import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={
            "default": {
                "ENGINE": "django_duckdb.backend",
                "NAME": ":memory:",
            },
        },
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
        USE_TZ=False,
        INSTALLED_APPS=[],
    )
    django.setup()

from unittest import TestCase

from django_duckdb.backend.base import DatabaseWrapper


def _make_wrapper(options=None, wrapper_cls=DatabaseWrapper):
    """Construct a DatabaseWrapper without opening a real connection."""
    return wrapper_cls(
        {
            "ENGINE": "django_duckdb.backend",
            "NAME": ":memory:",
            "OPTIONS": options or {},
            "TIME_ZONE": None,
            "AUTOCOMMIT": True,
            "CONN_MAX_AGE": 0,
            "CONN_HEALTH_CHECKS": False,
            "ATOMIC_REQUESTS": False,
        }
    )


class GetS3CredentialsTests(TestCase):
    """Default implementation reads from settings_dict["OPTIONS"]."""

    def test_returns_empty_dict_when_no_credentials_configured(self):
        wrapper = _make_wrapper()
        self.assertEqual(wrapper.get_s3_credentials(), {})

    def test_returns_access_and_secret_keys_from_options(self):
        wrapper = _make_wrapper(
            {"s3_access_key_id": "AKIA...", "s3_secret_access_key": "secret"}
        )
        self.assertEqual(
            wrapper.get_s3_credentials(),
            {"s3_access_key_id": "AKIA...", "s3_secret_access_key": "secret"},
        )

    def test_returns_session_token_when_configured(self):
        wrapper = _make_wrapper(
            {
                "s3_access_key_id": "AKIA...",
                "s3_secret_access_key": "secret",
                "s3_session_token": "session-abc",
            }
        )
        self.assertEqual(
            wrapper.get_s3_credentials(),
            {
                "s3_access_key_id": "AKIA...",
                "s3_secret_access_key": "secret",
                "s3_session_token": "session-abc",
            },
        )

    def test_ignores_non_credential_s3_options(self):
        # s3_region/s3_endpoint are endpoint config, not credentials —
        # they go through _SESSION_OPTIONS, not the credentials hook.
        wrapper = _make_wrapper(
            {
                "s3_access_key_id": "AKIA...",
                "s3_region": "us-east-1",
                "s3_endpoint": "s3.amazonaws.com",
            }
        )
        self.assertEqual(
            wrapper.get_s3_credentials(), {"s3_access_key_id": "AKIA..."}
        )

    def test_subclass_can_override_for_dynamic_credentials(self):
        class IAMBackend(DatabaseWrapper):
            def get_s3_credentials(self):
                return {
                    "s3_access_key_id": "rotating-key",
                    "s3_secret_access_key": "rotating-secret",
                    "s3_session_token": "rotating-token",
                }

        wrapper = _make_wrapper(wrapper_cls=IAMBackend)
        self.assertEqual(
            wrapper.get_s3_credentials(),
            {
                "s3_access_key_id": "rotating-key",
                "s3_secret_access_key": "rotating-secret",
                "s3_session_token": "rotating-token",
            },
        )


class S3CredentialsAppliedOnConnectTests(TestCase):
    """SET statements are emitted when a real connection initialises."""

    def test_default_implementation_applies_static_keys(self):
        wrapper = _make_wrapper(
            {
                "s3_access_key_id": "AKIASTATIC",
                "s3_secret_access_key": "staticsecret",
                "s3_region": "us-west-2",
            }
        )
        try:
            wrapper.ensure_connection()
            rows = wrapper.connection.execute(
                "SELECT name, value FROM duckdb_settings() "
                "WHERE name IN ('s3_access_key_id', 's3_secret_access_key', "
                "'s3_region') ORDER BY name"
            ).fetchall()
            as_dict = dict(rows)
            self.assertEqual(as_dict["s3_access_key_id"], "AKIASTATIC")
            self.assertEqual(as_dict["s3_secret_access_key"], "staticsecret")
            self.assertEqual(as_dict["s3_region"], "us-west-2")
        finally:
            wrapper.close()

    def test_subclass_override_wins_over_options(self):
        class IAMBackend(DatabaseWrapper):
            def get_s3_credentials(self):
                return {
                    "s3_access_key_id": "OVERRIDEKEY",
                    "s3_secret_access_key": "overridesecret",
                    "s3_session_token": "overridetoken",
                }

        # Options contain stale static keys — override must win.
        wrapper = _make_wrapper(
            options={
                "s3_access_key_id": "STALEKEY",
                "s3_secret_access_key": "stalesecret",
            },
            wrapper_cls=IAMBackend,
        )
        try:
            wrapper.ensure_connection()
            rows = wrapper.connection.execute(
                "SELECT name, value FROM duckdb_settings() "
                "WHERE name IN ('s3_access_key_id', 's3_secret_access_key', "
                "'s3_session_token') ORDER BY name"
            ).fetchall()
            as_dict = dict(rows)
            self.assertEqual(as_dict["s3_access_key_id"], "OVERRIDEKEY")
            self.assertEqual(as_dict["s3_secret_access_key"], "overridesecret")
            self.assertEqual(as_dict["s3_session_token"], "overridetoken")
        finally:
            wrapper.close()

    def test_reconnect_picks_up_fresh_credentials(self):
        """Rotating credentials: each reconnect reads get_s3_credentials() again."""

        call_log = []

        class RotatingBackend(DatabaseWrapper):
            def get_s3_credentials(self):
                call_log.append(len(call_log))
                n = len(call_log)
                return {
                    "s3_access_key_id": "key-%d" % n,
                    "s3_secret_access_key": "secret-%d" % n,
                }

        wrapper = _make_wrapper(wrapper_cls=RotatingBackend)
        try:
            wrapper.ensure_connection()
            first = wrapper.connection.execute(
                "SELECT value FROM duckdb_settings() WHERE name = 's3_access_key_id'"
            ).fetchone()[0]
            wrapper.close()
            wrapper.ensure_connection()
            second = wrapper.connection.execute(
                "SELECT value FROM duckdb_settings() WHERE name = 's3_access_key_id'"
            ).fetchone()[0]
        finally:
            wrapper.close()

        self.assertEqual(first, "key-1")
        self.assertEqual(second, "key-2")
