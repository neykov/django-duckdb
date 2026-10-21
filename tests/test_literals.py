"""
Tests for parameter inlining (django_duckdb/backend/literals.py).

TESTING-ONLY workaround for https://github.com/duckdb/duckdb-quack/issues/323.
TODO(#323): delete this file together with literals.py.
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

import datetime
import decimal
import math
import uuid
from unittest import TestCase, skipIf

import duckdb
from django.core.exceptions import ImproperlyConfigured
from django.db import ProgrammingError

from django_duckdb.backend import base
from django_duckdb.backend.base import DatabaseWrapper
from django_duckdb.backend.literals import inline_params, sql_literal

from .test_backend import _make_wrapper

_UTC = datetime.timezone.utc
_IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

# Values Django hands the backend after its adapt_*_value() hooks, plus edges.
SAMPLES = [
    None,
    True,
    False,
    0,
    -1,
    2**31,
    -(2**31) - 1,
    2**63 - 1,
    -(2**63),
    2**63,
    2**64 - 1,
    -(2**63) - 1,
    2**127 - 1,
    2**127,
    1.5,
    -2.25,
    0.1,
    -0.0,
    1e300,
    float("nan"),
    float("inf"),
    float("-inf"),
    decimal.Decimal("1.50"),
    decimal.Decimal("-12345678901234567890.123"),
    decimal.Decimal("0.5"),
    decimal.Decimal("0.0"),
    decimal.Decimal("0.05"),
    decimal.Decimal("-0.001"),
    decimal.Decimal("0"),
    decimal.Decimal("100"),
    decimal.Decimal("12E+3"),
    decimal.Decimal("1E-30"),
    decimal.Decimal("1" * 40),
    "",
    "plain",
    "it's",
    "uni ☃ \U0001F986",
    b"",
    b"\x00\xff'",
    bytearray(b"ab"),
    memoryview(b"ab"),
    datetime.datetime(2026, 1, 1, 12, 0, 0, 5),
    datetime.datetime(2026, 1, 1, tzinfo=_UTC),
    datetime.datetime(2026, 1, 1, 23, 30, tzinfo=_IST),
    datetime.date(2026, 2, 3),
    datetime.time(4, 5, 6, 7),
    datetime.time(0, 0),
    datetime.time(4, 5, tzinfo=_UTC),
    datetime.timedelta(0),
    datetime.timedelta(days=3, seconds=4, microseconds=5),
    datetime.timedelta(days=-1, seconds=5, microseconds=3),
    uuid.UUID(int=1),
    uuid.uuid4(),
    [1, 2],
    ["a", None],
    (1, 2),
    [],
    decimal.Decimal("1E+5"),
]

# Inlining requires DuckDB 2.0: 1.x's parser stops at a NUL byte and its
# client binds positive-exponent Decimals wrongly, so there is no faithful
# binding to compare against.
_PRE_2_0 = duckdb.__version__.startswith("1.")
_needs_2_0 = skipIf(_PRE_2_0, "parameter inlining requires DuckDB 2.0+")


def _same(a, b):
    if isinstance(a, float) and isinstance(b, float) and math.isnan(a):
        return math.isnan(b)
    if isinstance(a, float) and isinstance(b, float) and a == 0 == b:
        return math.copysign(1, a) == math.copysign(1, b)
    return a == b


@_needs_2_0
class SqlLiteralParityTests(TestCase):
    """A rendered literal types and evaluates exactly like the bound value."""

    def setUp(self):
        self.con = duckdb.connect()

    def tearDown(self):
        self.con.close()

    def test_matches_parameter_binding(self):
        for value in SAMPLES:
            with self.subTest(value=value):
                bound_type, bound = self.con.execute(
                    "SELECT typeof(?), ?", [value, value]
                ).fetchone()
                literal = sql_literal(value)
                lit_type, lit = self.con.execute(
                    "SELECT typeof(%s), %s" % (literal, literal)
                ).fetchone()
                self.assertEqual(lit_type, bound_type, literal)
                self.assertTrue(_same(lit, bound), "%r != %r" % (lit, bound))

    def test_intervals_keep_their_fields(self):
        # Equal intervals can still differ field by field.
        for value in [d for d in SAMPLES if isinstance(d, datetime.timedelta)]:
            with self.subTest(value=value):
                parts = "extract(day FROM %s), extract(microseconds FROM %s)"
                bound = self.con.execute(
                    "SELECT " + parts % ("?", "?"), [value, value]
                ).fetchone()
                literal = sql_literal(value)
                self.assertEqual(
                    self.con.execute("SELECT " + parts % (literal, literal)).fetchone(),
                    bound,
                )

    def test_negative_numbers_cannot_form_a_comment(self):
        for value in [-1, -(2**62), decimal.Decimal("-1.5"), -2.5]:
            with self.subTest(value=value):
                result = self.con.execute(
                    "SELECT 1-%s" % sql_literal(value)
                ).fetchone()[0]
                self.assertNotEqual(result, 1)

    def test_unsupported_types_raise(self):
        for value in [{"a": 1}, {1, 2}, object(), decimal.Decimal("NaN"),
                      decimal.Decimal("Infinity")]:
            with self.subTest(value=value):
                with self.assertRaises(TypeError):
                    sql_literal(value)


@_needs_2_0
class InlineParamsTests(TestCase):

    def setUp(self):
        self.con = duckdb.connect()
        self.con.execute("CREATE TABLE t (v VARCHAR)")

    def tearDown(self):
        self.con.close()

    def test_substitutes_in_order_and_unescapes_percent(self):
        self.assertEqual(
            inline_params("SELECT %s, '100%%', %s", [1, "x"]),
            "SELECT 1, '100%', 'x'",
        )

    def test_values_are_never_rescanned(self):
        self.assertEqual(
            inline_params("SELECT %s, %s", ["%s", "%%"]),
            "SELECT '%s', '%%'",
        )

    def test_qmark_placeholders(self):
        self.assertEqual(
            inline_params(
                "SELECT ?, '?', \"?\", e'\\'?', $$?$$, $t$ ? $t$ -- ?\n"
                ", /* ? /* ? */ */ ?, '100%%'",
                [1, 2],
            ),
            "SELECT 1, '?', \"?\", e'\\'?', $$?$$, $t$ ? $t$ -- ?\n"
            ", /* ? /* ? */ */ 2, '100%'",
        )

    def test_qmark_style_is_used_only_without_percent_s(self):
        # A %s anywhere makes the query Django style; its ? stays literal.
        self.assertEqual(inline_params("SELECT %s, '?'", [1]), "SELECT 1, '?'")

    def test_qmark_scanner_fails_closed(self):
        for query in ["SELECT $1", "SELECT 'open", "SELECT /* open", "SELECT $q$ x"]:
            with self.subTest(query=query):
                with self.assertRaises(ProgrammingError):
                    inline_params(query, [1])

    def test_qmark_matches_duckdb(self):
        # DuckDB itself must agree on which ? are placeholders.
        query = "SELECT ?, '?', 1 AS \"q?\", $$?$$, ? -- ?"
        self.assertEqual(
            self.con.execute(inline_params(query, ["a", "b"])).fetchone(),
            self.con.execute(query, ["a", "b"]).fetchone(),
        )

    def test_count_mismatch_raises(self):
        with self.assertRaises(ProgrammingError):
            inline_params("SELECT %s, %s", [1])
        with self.assertRaises(ProgrammingError):
            inline_params("SELECT %s", [1, 2])

    def test_hostile_strings_round_trip(self):
        hostile = [
            "a';DROP TABLE t;--",
            "back\\'slash\\",
            "nul\x00byte",
            "$$dollar$$",
            "%s ? $1 :name",
            "line\nbreak\r\n",
            "/* comment */ -- tail",
            "'''",
        ]
        for text in hostile:
            with self.subTest(text=text):
                self.con.execute(inline_params("INSERT INTO t VALUES (%s)", [text]))
                stored = self.con.execute(
                    inline_params("SELECT v FROM t WHERE v = %s", [text])
                ).fetchall()
                self.assertEqual(stored, [(text,)])
        self.assertEqual(
            self.con.execute("SELECT count(*) FROM t").fetchone()[0], len(hostile)
        )


class _ForcedQuack(DatabaseWrapper):
    """A wrapper that reports Quack mode and a chosen binding capability."""

    binding_works = True
    # Read from the server in Quack mode; there is no server here.
    duckdb_version = (2, 0, 0)

    @property
    def is_quack(self):
        return True

    def _binding_works(self):
        return self.binding_works


class ParameterInliningOptionTests(TestCase):
    """OPTIONS['inline_parameters_for_testing'] is opt-in and loudly temporary."""

    def setUp(self):
        base._inlining_warned = False

    def _decide(self, options, wrapper_cls=DatabaseWrapper, binding_works=True):
        wrapper = _make_wrapper(options, wrapper_cls=wrapper_cls)
        wrapper.binding_works = binding_works
        return wrapper._parameter_inlining(options)

    def test_off_by_default(self):
        self.assertFalse(self._decide({}))

    @skipIf(not _PRE_2_0, "DuckDB 2.0+ supports inlining")
    def test_requires_duckdb_2_0(self):
        with self.assertRaisesRegex(ImproperlyConfigured, "2.0"):
            self._decide({"inline_parameters_for_testing": True})

    @_needs_2_0
    def test_embedded_opt_in_warns_and_inlines(self):
        with self.assertWarnsRegex(RuntimeWarning, "testing only"):
            self.assertTrue(self._decide({"inline_parameters_for_testing": True}))

    def test_quack_without_binding_requires_the_option(self):
        with self.assertRaisesRegex(ImproperlyConfigured, "issues/323"):
            self._decide({}, _ForcedQuack, binding_works=False)

    @_needs_2_0
    def test_quack_without_binding_and_option_inlines(self):
        with self.assertWarnsRegex(RuntimeWarning, "testing only"):
            self.assertTrue(
                self._decide(
                    {"inline_parameters_for_testing": True},
                    _ForcedQuack,
                    binding_works=False,
                )
            )

    @_needs_2_0
    def test_quack_with_working_binding_ignores_the_option(self):
        with self.assertWarnsRegex(RuntimeWarning, "obsolete"):
            self.assertFalse(
                self._decide({"inline_parameters_for_testing": True}, _ForcedQuack)
            )

    @_needs_2_0
    def test_inlined_cursor_runs_queries(self):
        wrapper = _make_wrapper({"inline_parameters_for_testing": True})
        try:
            with self.assertWarns(RuntimeWarning):
                wrapper.ensure_connection()
            with wrapper.cursor() as cursor:
                cursor.execute("CREATE TABLE t (v VARCHAR, n BIGINT)")
                cursor.executemany(
                    "INSERT INTO t VALUES (%s, %s)", [["a?", 1], ["b%", 2]]
                )
                self.assertEqual(cursor.rowcount, 2)
                cursor.execute("SELECT v FROM t WHERE n > %s ORDER BY n", [0])
                self.assertEqual(cursor.fetchall(), [("a?",), ("b%",)])
                self.assertEqual(
                    wrapper.ops.last_executed_query(cursor, "", None),
                    "SELECT v FROM t WHERE n > 0 ORDER BY n",
                )
        finally:
            wrapper.close()
