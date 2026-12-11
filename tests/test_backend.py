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

from django.core.management.color import no_style

from django_duckdb.backend.base import DatabaseWrapper, _parse_version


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


def _current_settings(wrapper, *names):
    """
    Return {name: value} for the given DuckDB settings on *wrapper*.

    Read through current_setting() rather than duckdb_settings(): DuckDB 2.0's
    httpfs still honours SET s3_access_key_id and friends but no longer lists
    them in duckdb_settings().
    """
    return {
        name: wrapper.connection.execute(
            "SELECT current_setting(?)", [name]
        ).fetchone()[0]
        for name in names
    }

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
            as_dict = _current_settings(
                wrapper, "s3_access_key_id", "s3_secret_access_key", "s3_region"
            )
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
            as_dict = _current_settings(
                wrapper,
                "s3_access_key_id",
                "s3_secret_access_key",
                "s3_session_token",
            )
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
            first = _current_settings(wrapper, "s3_access_key_id")["s3_access_key_id"]
            wrapper.close()
            wrapper.ensure_connection()
            second = _current_settings(wrapper, "s3_access_key_id")["s3_access_key_id"]
        finally:
            wrapper.close()

        self.assertEqual(first, "key-1")
        self.assertEqual(second, "key-2")


class ParseVersionTests(TestCase):
    """Every shape DuckDB reports a version in parses to a comparable tuple."""

    def test_package_version(self):
        self.assertEqual(_parse_version("1.5.1"), (1, 5, 1))
        self.assertEqual(_parse_version("2.0.0"), (2, 0, 0))

    def test_package_dev_version(self):
        self.assertEqual(_parse_version("1.6.0.dev343"), (1, 6, 0))

    def test_engine_version(self):
        self.assertEqual(_parse_version("v1.5.1"), (1, 5, 1))
        self.assertEqual(_parse_version("v2.0.0"), (2, 0, 0))
        self.assertEqual(_parse_version("v1.6.0-dev11364"), (1, 6, 0))

    def test_missing_patch(self):
        self.assertEqual(_parse_version("v2.0"), (2, 0, 0))

    def test_unparseable(self):
        self.assertIsNone(_parse_version(""))
        self.assertIsNone(_parse_version(None))
        self.assertIsNone(_parse_version("unknown"))


class DatabaseVersionTests(TestCase):
    """get_database_version() reports the embedded engine's version."""

    def test_matches_the_engine(self):
        wrapper = _make_wrapper()
        try:
            wrapper.ensure_connection()
            reported = wrapper.connection.execute("SELECT version()").fetchone()[0]
            self.assertEqual(wrapper.get_database_version(), _parse_version(reported))
        finally:
            wrapper.close()

    def test_meets_the_declared_minimum(self):
        wrapper = _make_wrapper()
        try:
            # connect() runs check_database_version_supported(), so reaching
            # this point already proves the check passed; assert explicitly so
            # the intent survives a refactor of init_connection_state().
            wrapper.ensure_connection()
            self.assertGreaterEqual(
                wrapper.get_database_version(),
                wrapper.features.minimum_database_version,
            )
        finally:
            wrapper.close()


class TransactionInvalidationPolicyTests(TestCase):
    """
    DuckDB 2.0 invalidates a transaction on any error; 1.x tolerated parser,
    binder and catalog errors.  The backend restores the 1.x behaviour.
    """

    setting = "default_transaction_invalidation_policy"

    def _policy(self, wrapper):
        rows = wrapper.connection.execute(
            "SELECT value FROM duckdb_settings() WHERE name = ?", [self.setting]
        ).fetchall()
        return rows[0][0] if rows else None

    def test_syntactic_errors_do_not_invalidate_by_default(self):
        wrapper = _make_wrapper()
        try:
            wrapper.ensure_connection()
            if not wrapper._has_setting(self.setting):
                self.skipTest("DuckDB < 2.0 has no invalidation policy setting")
            self.assertEqual(
                self._policy(wrapper), "SYNTACTIC_ERRORS_DO_NOT_INVALIDATE"
            )
        finally:
            wrapper.close()

    def test_options_override_the_default(self):
        wrapper = _make_wrapper(
            {"default_transaction_invalidation_policy": "ALL_ERRORS_INVALIDATE_TRANSACTION"}
        )
        try:
            wrapper.ensure_connection()
            if not wrapper._has_setting(self.setting):
                self.skipTest("DuckDB < 2.0 has no invalidation policy setting")
            self.assertEqual(
                self._policy(wrapper), "ALL_ERRORS_INVALIDATE_TRANSACTION"
            )
        finally:
            wrapper.close()

    def test_catalog_error_leaves_the_transaction_usable(self):
        wrapper = _make_wrapper()
        try:
            wrapper.ensure_connection()
            conn = wrapper.connection
            conn.execute("CREATE TABLE t (a INTEGER)")
            conn.execute("BEGIN")
            conn.execute("INSERT INTO t VALUES (1)")
            with self.assertRaises(Exception):
                conn.execute("SELECT * FROM does_not_exist")
            self.assertEqual(conn.execute("SELECT count(*) FROM t").fetchone(), (1,))
            conn.execute("COMMIT")
        finally:
            wrapper.close()


class StorageCompatibilityVersionTests(TestCase):
    """
    DuckDB 2.0 writes a storage format 1.x cannot read; the option pins it.
    """

    def test_passed_to_connect_as_config(self):
        wrapper = _make_wrapper({"storage_compatibility_version": "v1.2.0"})
        params = wrapper.get_connection_params()
        self.assertEqual(params["config"], {"storage_compatibility_version": "v1.2.0"})

    def test_applied_to_the_connection(self):
        wrapper = _make_wrapper({"storage_compatibility_version": "v1.2.0"})
        try:
            wrapper.ensure_connection()
            value = wrapper.connection.execute(
                "SELECT current_setting('storage_compatibility_version')"
            ).fetchone()[0]
            self.assertEqual(value, "v1.2.0")
        finally:
            wrapper.close()

    def test_absent_by_default(self):
        self.assertNotIn("config", _make_wrapper().get_connection_params())


class SequenceResetTests(TestCase):
    """setval() (DuckDB 2.0+) rewinds a sequence a table column still uses."""

    def _wrapper_with_sequence(self):
        wrapper = _make_wrapper()
        wrapper.ensure_connection()
        wrapper.connection.execute("CREATE SEQUENCE tbl_id_seq START 1")
        wrapper.connection.execute(
            "CREATE TABLE tbl (id BIGINT DEFAULT nextval('tbl_id_seq'), v INTEGER)"
        )
        return wrapper

    def test_feature_flag_follows_setval_availability(self):
        wrapper = _make_wrapper()
        try:
            wrapper.ensure_connection()
            self.assertEqual(
                wrapper.features.supports_sequence_reset, wrapper.supports_setval
            )
        finally:
            wrapper.close()

    def test_flush_restarts_the_sequence(self):
        wrapper = self._wrapper_with_sequence()
        try:
            if not wrapper.supports_setval:
                self.skipTest("DuckDB < 2.0 has no setval()")
            wrapper.connection.execute("INSERT INTO tbl (v) VALUES (1), (2), (3)")
            sql = wrapper.ops.sql_flush(no_style(), ["tbl"], reset_sequences=True)
            for statement in sql:
                wrapper.connection.execute(statement)
            wrapper.connection.execute("INSERT INTO tbl (v) VALUES (9)")
            self.assertEqual(
                wrapper.connection.execute("SELECT id FROM tbl").fetchall(), [(1,)]
            )
        finally:
            wrapper.close()

    def test_flush_without_setval_leaves_the_sequence_alone(self):
        wrapper = self._wrapper_with_sequence()
        try:
            if wrapper.supports_setval:
                self.skipTest("DuckDB 2.0+ resets sequences on flush")
            sql = wrapper.ops.sql_flush(no_style(), ["tbl"], reset_sequences=True)
            self.assertEqual(sql, ['DELETE FROM "tbl";'])
        finally:
            wrapper.close()

    def test_sequence_name_is_read_from_the_column_default(self):
        wrapper = self._wrapper_with_sequence()
        try:
            self.assertEqual(
                wrapper.ops._sequence_names_for_tables(["tbl"]), ["tbl_id_seq"]
            )
            self.assertEqual(
                wrapper.ops._sequence_names_for_columns(
                    [{"table": "tbl", "column": "id"}]
                ),
                ["tbl_id_seq"],
            )
        finally:
            wrapper.close()

    def test_columns_without_a_sequence_are_skipped(self):
        wrapper = self._wrapper_with_sequence()
        try:
            self.assertEqual(
                wrapper.ops._sequence_names_for_columns(
                    [{"table": "tbl", "column": None}, {"table": "tbl", "column": "v"}]
                ),
                [],
            )
        finally:
            wrapper.close()


class RowcountTests(TestCase):
    """cursor.rowcount reports the rows a DML statement touched."""

    def setUp(self):
        self.wrapper = _make_wrapper()
        self.wrapper.ensure_connection()
        self.cursor = self.wrapper.cursor()
        self.cursor.execute("CREATE TABLE tbl (v INTEGER)")

    def tearDown(self):
        self.wrapper.close()

    def test_execute(self):
        self.cursor.execute("INSERT INTO tbl VALUES (%s), (%s), (%s)", [1, 2, 3])
        self.assertEqual(self.cursor.rowcount, 3)
        self.cursor.execute("UPDATE tbl SET v = v + 1 WHERE v > %s", [1])
        self.assertEqual(self.cursor.rowcount, 2)
        self.cursor.execute("DELETE FROM tbl")
        self.assertEqual(self.cursor.rowcount, 3)

    def test_executemany_counts_every_parameter_set(self):
        self.cursor.executemany("INSERT INTO tbl VALUES (%s)", [[1], [2], [3]])
        if self.wrapper.connection.rowcount < 0:
            self.skipTest("DuckDB < 2.0 only reports the last parameter set")
        self.assertEqual(self.cursor.rowcount, 3)


class DivisionByZeroTests(TestCase):
    """
    Modulo by zero: NULL on DuckDB 1.x, DataError on 2.0 unless
    OPTIONS["error_on_division_by_zero"] is False, which compiles the divisor
    as NULLIF(divisor, 0) instead of using DuckDB's deprecated setting.
    """

    def _evaluate(self, expression, options=None):
        from django.db.models.sql import Query

        wrapper = _make_wrapper(options)
        try:
            wrapper.ensure_connection()
            compiler = Query(None).get_compiler(connection=wrapper)
            sql, params = compiler.compile(expression)
            with wrapper.cursor() as cursor:
                cursor.execute("SELECT %s" % sql, params)
                return sql, cursor.fetchone()[0]
        finally:
            wrapper.close()

    @staticmethod
    def _expressions():
        from decimal import Decimal

        from django.db.models import DecimalField, IntegerField, Value
        from django.db.models.functions import Mod

        integer = IntegerField()
        return {
            "% operator": Value(5, integer) % Value(0, integer),
            "Mod()": Mod(Value(5, integer), Value(0, integer)),
            "decimal %": Value(Decimal("5.5"), DecimalField(5, 2))
            % Value(Decimal("0"), DecimalField(5, 2)),
        }

    def test_raises_data_error_on_2_0(self):
        import duckdb
        from django.db import DataError

        for name, expression in self._expressions().items():
            with self.subTest(name):
                if _parse_version(duckdb.__version__) < (2,):
                    self.assertIsNone(self._evaluate(expression)[1])
                else:
                    with self.assertRaises(DataError):
                        self._evaluate(expression)

    def test_option_returns_null(self):
        for name, expression in self._expressions().items():
            with self.subTest(name):
                sql, value = self._evaluate(
                    expression, {"error_on_division_by_zero": False}
                )
                self.assertIn("NULLIF", sql)
                self.assertIsNone(value)

    def test_option_leaves_float_modulo_alone(self):
        import math

        from django.db.models import FloatField, Value

        expression = Value(5.5, FloatField()) % Value(0.0, FloatField())
        sql, value = self._evaluate(expression, {"error_on_division_by_zero": False})
        self.assertNotIn("NULLIF", sql)
        self.assertTrue(math.isnan(value))

    def test_option_does_not_set_deprecated_setting(self):
        wrapper = _make_wrapper({"error_on_division_by_zero": False})
        try:
            wrapper.ensure_connection()
            if not wrapper._has_setting("error_on_division_by_zero"):
                self.skipTest("DuckDB 1.x has no error_on_division_by_zero")
            value = wrapper.connection.execute(
                "SELECT current_setting('error_on_division_by_zero')"
            ).fetchone()[0]
            self.assertIs(value, True)
        finally:
            wrapper.close()


class AttachedDatabaseIsolationTests(TestCase):
    """
    Catalog lookups only see the current database.

    duckdb_*() and information_schema list every attached database, each with
    its own 'main' schema — a server-side Quack test database, or anything a
    project ATTACHes itself.  A same-named table elsewhere must not leak in.
    """

    def setUp(self):
        self.wrapper = _make_wrapper()
        self.wrapper.ensure_connection()
        for sql in [
            "CREATE SEQUENCE tbl_id_seq START 1",
            "CREATE TABLE tbl (id BIGINT DEFAULT nextval('tbl_id_seq') PRIMARY KEY, "
            "v INTEGER)",
            "ATTACH ':memory:' AS other",
            "CREATE SEQUENCE other.main.tbl_id_seq START 500",
            "CREATE SEQUENCE other.main.tbl_w_seq START 1",
            "CREATE TABLE other.main.tbl (id BIGINT, v INTEGER, "
            "w BIGINT DEFAULT nextval('other.main.tbl_w_seq'), UNIQUE (w))",
            "CREATE INDEX other_tbl_v ON other.main.tbl (v)",
            "CREATE TABLE other.main.only_other (x INTEGER)",
        ]:
            self.wrapper.connection.execute(sql)

    def tearDown(self):
        self.wrapper.close()

    def test_introspection(self):
        introspection = self.wrapper.introspection
        with self.wrapper.cursor() as cursor:
            self.assertEqual(
                [t.name for t in introspection.get_table_list(cursor)], ["tbl"]
            )
            self.assertEqual(
                [c.name for c in introspection.get_table_description(cursor, "tbl")],
                ["id", "v"],
            )
            self.assertEqual(
                introspection.get_primary_key_columns(cursor, "tbl"), ["id"]
            )
            constraints = introspection.get_constraints(cursor, "tbl")
        self.assertEqual(
            sorted(c["columns"] for c in constraints.values()), [["id"]]
        )

    def test_sequences(self):
        ops = self.wrapper.ops
        self.assertEqual(ops._sequence_names_for_tables(["tbl"]), ["tbl_id_seq"])
        start = self.wrapper.connection.execute(
            "SELECT " + ops._sequence_start_sql("tbl_id_seq")
        ).fetchone()[0]
        self.assertEqual(start, 1)
