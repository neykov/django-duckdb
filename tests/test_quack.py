"""
Tests for Quack client/server mode (NAME = "quack:host:port").

Each test class runs a Quack server in a child process (tests/quack_server.py).
Skipped unless this DuckDB can load the quack extension (DuckDB 2.0+).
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

import warnings
from unittest import TestCase, mock, skipUnless

import duckdb
from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError, OperationalError

from django_duckdb.backend.base import _parse_version

from .quack_support import QuackServer, free_port, quack_available
from .test_backend import _make_wrapper

_QUACK = quack_available()


def _options(server, **extra):
    options = {
        "quack_token": server.token,
        # TODO(#323): drop once Quack binds parameters.
        "inline_parameters_for_testing": True,
    }
    options.update(extra)
    return options


class _QuackTestCase(TestCase):
    server_kwargs = {}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.server = QuackServer(**cls.server_kwargs)
        # The testing-only inlining warning is expected here.
        cls._warnings = warnings.catch_warnings()
        cls._warnings.__enter__()
        warnings.filterwarnings(
            "ignore", message="django-duckdb is inlining", category=RuntimeWarning
        )

    @classmethod
    def tearDownClass(cls):
        cls._warnings.__exit__(None, None, None)
        cls.server.stop()
        super().tearDownClass()

    def connect(self, **options):
        wrapper = _make_wrapper(_options(self.server, **options))
        wrapper.settings_dict["NAME"] = self.server.uri
        wrapper.ensure_connection()
        self.addCleanup(wrapper.close)
        return wrapper


@skipUnless(_QUACK, "the quack extension needs DuckDB 2.0+")
class QuackConnectionTests(_QuackTestCase):

    def test_reports_the_server_version(self):
        wrapper = self.connect()
        self.assertTrue(wrapper.is_quack)
        self.assertEqual(
            wrapper.get_database_version(), _parse_version(duckdb.__version__)
        )

    def test_queries_run_on_the_server(self):
        wrapper = self.connect()
        with wrapper.cursor() as cursor:
            cursor.execute("CREATE TABLE crud (id BIGINT PRIMARY KEY, v VARCHAR)")
            cursor.execute(
                "INSERT INTO crud VALUES (%s, %s), (%s, %s)", [1, "a", 2, "it's"]
            )
            self.assertEqual(cursor.rowcount, 2)
            cursor.execute("SELECT v FROM crud WHERE id > %s ORDER BY id", [0])
            self.assertEqual(cursor.fetchall(), [("a",), ("it's",)])
            tables = [t.name for t in wrapper.introspection.get_table_list(cursor)]
        self.assertIn("crud", tables)

    def test_other_clients_see_only_committed_rows(self):
        writer, reader = self.connect(), self.connect()
        with writer.cursor() as cursor:
            cursor.execute("CREATE TABLE shared (v INTEGER)")
        writer.set_autocommit(False)
        with writer.cursor() as cursor:
            cursor.execute("INSERT INTO shared VALUES (%s)", [1])
        with reader.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM shared")
            self.assertEqual(cursor.fetchone(), (0,))
        writer.commit()
        with reader.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM shared")
            self.assertEqual(cursor.fetchone(), (1,))

    def test_write_conflict_raises(self):
        first, second = self.connect(), self.connect()
        with first.cursor() as cursor:
            cursor.execute("CREATE TABLE contested (id INTEGER PRIMARY KEY, v INTEGER)")
            cursor.execute("INSERT INTO contested VALUES (1, 0)")
        first.set_autocommit(False)
        second.set_autocommit(False)
        with first.cursor() as cursor:
            cursor.execute("UPDATE contested SET v = %s WHERE id = 1", [1])
        with self.assertRaises(DatabaseError):
            with second.cursor() as cursor:
                cursor.execute("UPDATE contested SET v = %s WHERE id = 1", [2])
        second.rollback()
        first.commit()

    def test_reinitialising_inside_a_transaction_keeps_it_usable(self):
        # The binding probe fails over Quack; re-running it would abort the
        # open transaction.
        wrapper = self.connect()
        wrapper.set_autocommit(False)
        wrapper.init_connection_state()
        with wrapper.cursor() as cursor:
            cursor.execute("SELECT %s", [1])
            self.assertEqual(cursor.fetchone(), (1,))
        wrapper.rollback()

    def test_session_settings_stay_per_client(self):
        wrapper = self.connect(s3_region="eu-west-9")
        other = self.connect()
        query = "SELECT current_setting('s3_region')"
        self.assertEqual(wrapper.connection.execute(query).fetchone(), ("eu-west-9",))
        self.assertNotEqual(other.connection.execute(query).fetchone(), ("eu-west-9",))

    def test_server_global_options_are_rejected(self):
        for option, value in [
            ("memory_limit", "1GB"),
            ("threads", 2),
            ("default_transaction_invalidation_policy",
             "SYNTACTIC_ERRORS_DO_NOT_INVALIDATE"),
            ("storage_compatibility_version", "v1.2.0"),
            ("read_only", True),
        ]:
            with self.subTest(option=option):
                with self.assertRaisesRegex(ImproperlyConfigured, option):
                    self.connect(**{option: value})

    def test_test_database_is_created_and_destroyed_on_the_server(self):
        wrapper = self.connect()
        wrapper.settings_dict["TEST"] = {"NAME": None, "MIGRATE": True}
        creation = wrapper.creation
        # Through Django's own entry points: create_test_db() overwrites NAME
        # with _get_test_db_name(), which must stay the server URI.  Its
        # migrate step targets the globally registered alias, so stub it (and
        # undo the NAME it writes into settings.DATABASES); runtests.py
        # --quack covers migrating for real.
        global_name = settings.DATABASES["default"]["NAME"]
        self.addCleanup(settings.DATABASES["default"].__setitem__, "NAME", global_name)
        with mock.patch("django.core.management.call_command"):
            creation.create_test_db(verbosity=0, autoclobber=True)
        self.assertEqual(wrapper.settings_dict["NAME"], self.server.uri)
        self.assertEqual(wrapper.settings_dict["OPTIONS"]["quack_database"], "test_default")
        wrapper.close()
        wrapper.ensure_connection()
        with wrapper.cursor() as cursor:
            cursor.execute("SELECT current_database()")
            self.assertEqual(cursor.fetchone(), ("test_default",))
            cursor.execute("CREATE TABLE in_test_db (x INTEGER)")
        creation.destroy_test_db(self.server.uri, verbosity=0)
        self.assertEqual(wrapper.settings_dict["NAME"], self.server.uri)
        self.assertNotIn("quack_database", wrapper.settings_dict["OPTIONS"])
        with self.connect().cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM duckdb_databases() "
                "WHERE database_name = 'test_default'"
            )
            self.assertEqual(cursor.fetchone(), (0,))

    def test_existing_test_database_is_kept_with_keepdb(self):
        wrapper = self.connect()
        wrapper.settings_dict["TEST"] = {"NAME": None}
        wrapper.creation._create_test_db(verbosity=0, autoclobber=True)
        wrapper.close()
        wrapper.ensure_connection()
        with wrapper.cursor() as cursor:
            cursor.execute("CREATE TABLE kept (x INTEGER)")
        wrapper.creation._create_test_db(verbosity=0, autoclobber=False, keepdb=True)
        wrapper.close()
        wrapper.ensure_connection()
        with wrapper.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM kept")
            self.assertEqual(cursor.fetchone(), (0,))
        wrapper.creation._destroy_test_db(wrapper.settings_dict["NAME"], verbosity=0)


@skipUnless(_QUACK, "the quack extension needs DuckDB 2.0+")
class QuackServerPolicyTests(_QuackTestCase):
    """A server left at 2.0's default invalidation policy is refused."""

    server_kwargs = {"default_policy": True}

    def test_unconfigured_server_is_rejected(self):
        with self.assertRaisesRegex(
            ImproperlyConfigured, "default_transaction_invalidation_policy"
        ):
            self.connect()


@skipUnless(_QUACK, "the quack extension needs DuckDB 2.0+")
class QuackParameterBindingTests(_QuackTestCase):
    """Until duckdb-quack#323 is fixed, Quack needs the testing-only option."""

    def test_option_is_required_while_binding_is_broken(self):
        wrapper = _make_wrapper({"quack_token": self.server.token})
        wrapper.settings_dict["NAME"] = self.server.uri
        try:
            wrapper.ensure_connection()
        except ImproperlyConfigured as e:
            self.assertIn("issues/323", str(e))
        else:
            wrapper.close()
            self.skipTest("this DuckDB binds parameters over Quack (#323 fixed)")


@skipUnless(_QUACK, "the quack extension needs DuckDB 2.0+")
class QuackUnreachableServerTests(TestCase):

    def test_unreachable_server_raises_operational_error(self):
        wrapper = _make_wrapper({"quack_token": "unused"})
        wrapper.settings_dict["NAME"] = "quack:localhost:%d" % free_port()
        with self.assertRaises(OperationalError):
            wrapper.ensure_connection()
