"""
DuckDB backend for Django.

DuckDB uses qmark (?) paramstyle; Django generates %s. The CursorWrapper
translates between the two. Each DuckDB connection runs in auto-commit mode
by default; Django transaction management is implemented via explicit
BEGIN / COMMIT / ROLLBACK calls.
"""

import re
import warnings

import duckdb
from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError, DataError, IntegrityError, OperationalError
from django.db.backends.base.base import BaseDatabaseWrapper
from django.utils.asyncio import async_unsafe
from django.utils.functional import cached_property

from .client import DatabaseClient
from .creation import DatabaseCreation
from .features import DatabaseFeatures
from .introspection import DatabaseIntrospection
from .literals import inline_params  # TODO(#323): remove with literals.py
from .operations import DatabaseOperations
from .schema import DatabaseSchemaEditor


def _install_dbapi_aliases():
    """
    Add DB-API 2.0 names that DuckDB does not ship with.

    Django's DatabaseErrorWrapper looks up exception types by name on the
    Database module (``connection.Database.InterfaceError`` etc.), and
    BinaryField calls ``connection.Database.Binary(value)``.  Aliasing the
    missing names onto the duckdb module avoids AttributeErrors at runtime.
    DuckDB accepts raw bytes for BLOB columns, so ``bytes`` works as Binary.
    """
    if not hasattr(duckdb, "InterfaceError"):
        duckdb.InterfaceError = duckdb.Error
    if not hasattr(duckdb, "Binary"):
        duckdb.Binary = bytes


_install_dbapi_aliases()


# Matches every shape DuckDB reports a version in: the Python package version
# ("1.5.1", "2.0.0", "1.6.0.dev343") and the engine's own version() output
# ("v1.5.1", "v2.0.0", "v1.6.0-dev11364").
_VERSION_RE = re.compile(r"v?(\d+)\.(\d+)(?:\.(\d+))?")


def _parse_version(raw):
    """Return *raw* as a (major, minor, patch) tuple, or None if unparseable."""
    match = _VERSION_RE.match(raw or "")
    if not match:
        return None
    return tuple(int(part) if part else 0 for part in match.groups())


# Map DuckDB exception types to Django's database exception hierarchy.
_EXC_MAP = {
    duckdb.IntegrityError: IntegrityError,
    duckdb.DataError: DataError,
    duckdb.OperationalError: OperationalError,
    duckdb.DatabaseError: DatabaseError,
}

# ------------------------------------------------------------------ #
# JSON field lookup patches                                           #
# ------------------------------------------------------------------ #
# Django dispatches to ``as_<vendor>`` methods on SQL node classes.
# We register ``as_duckdb`` on the relevant JSON lookup classes so that
# DuckDB-specific JSON path functions are used instead of the generic
# (PostgreSQL-only) defaults.

def _patch_json_lookups():
    from django.db.models.fields.json import (
        HasKeyLookup,
        HasKeyOrArrayIndex,
        KeyTransform,
        KeyTransformExact,
        KeyTransformIn,
        KeyTransformIsNull,
    )

    def _has_key_as_duckdb(self, compiler, connection):
        # DuckDB: json_type(col, path) returns NULL for missing keys.
        return self.as_sql(
            compiler, connection, template="json_type(%s, %s) IS NOT NULL"
        )

    # Patch compile_json_path_final_key on HasKeyLookup to use ensure_ascii=False
    # for DuckDB.  DuckDB stores Unicode characters as-is; paths with \\uXXXX
    # escape sequences do NOT match keys stored as literal Unicode characters.
    #
    # Upstream candidate: Django's compile_json_path_final_key hard-codes
    # ensure_ascii=True and has no vendor dispatch hook, forcing us to
    # monkey-patch the method globally (with a vendor check).  Django could
    # either default to ensure_ascii=False (harmless per JSON spec) or route
    # this through connection.ops like other vendor-specific SQL generation.
    _orig_compile_final_key = HasKeyLookup.compile_json_path_final_key

    def _compile_json_path_final_key_duckdb(self, connection, key_transform):
        if connection.vendor == "duckdb":
            import json as _json
            return ".%s" % _json.dumps(key_transform, ensure_ascii=False)
        return _orig_compile_final_key(self, connection, key_transform)

    _compile_json_path_final_key_duckdb._duckdb_patched = True

    if not getattr(
        HasKeyLookup.compile_json_path_final_key, "_duckdb_patched", False
    ):
        HasKeyLookup.compile_json_path_final_key = _compile_json_path_final_key_duckdb

    def _key_transform_as_duckdb(self, compiler, connection):
        lhs, params, key_transforms = self.preprocess_lhs(compiler, connection)
        json_path = connection.ops.compile_json_path(key_transforms)
        # Use a CASE expression so that JSON null is represented as the string
        # 'null' rather than SQL NULL.  This makes exact equality work:
        #   filter(value__key=None) → lhs='null', rhs='null' → match
        # For all other JSON types, json_extract_string returns the scalar
        # string value (without JSON quoting for strings).
        sql = (
            "CASE WHEN json_type(%s, %%s) = 'NULL' THEN 'null' "
            "ELSE json_extract_string(%s, %%s) END"
        ) % (lhs, lhs)
        return sql, (*params, json_path, *params, json_path)

    def _key_transform_exact_as_duckdb(self, compiler, connection):
        # Delegate to the normal as_sql path when rhs is also a KeyTransform
        # (e.g. filter(value__a=F('value__b'))).
        from django.db.models.fields.json import KeyTransform as KT
        if isinstance(self.rhs, KT):
            from django.db.backends.base import operations as _baseops
            return super(KeyTransformExact, self).as_sql(compiler, connection)

        # Compile LHS (calls _key_transform_as_duckdb above).
        lhs, lhs_params = self.process_lhs(compiler, connection)

        # Process RHS: Django JSON-encodes the value, giving us strings like
        # '"some value"' (with surrounding quotes), 'null', 'true', '5', etc.
        # We need to unwrap the JSON encoding for non-null values.
        #
        # For 'null': keep as the string 'null' so it compares against the
        #   CASE expression result 'null' (see _key_transform_as_duckdb).
        # For everything else: json_extract_string(%s, '$') strips the outer
        #   JSON quotes from strings and returns the raw value.
        #   e.g. json_extract_string('"hello"', '$') = 'hello'
        #        json_extract_string('5', '$')       = '5'
        #        json_extract_string('true', '$')    = 'true'
        # Use super() of JSONExact (which is lookups.Exact) to skip JSONExact's
        # vendor-specific rewriting and get the plain rhs/params.
        from django.db.models.fields.json import JSONExact as _JSONExact
        rhs, rhs_params = super(_JSONExact, self).process_rhs(compiler, connection)
        # JSONExact.process_rhs converts Python None → 'null'; mirror that.
        if rhs == "%s" and rhs_params == [None]:
            rhs_params = ["null"]

        func = []
        for value in rhs_params:
            if value == "null":
                # JSON null sentinel: pass as literal 'null' string.
                func.append("%s")
            else:
                func.append("json_extract_string(%s, '$')")
        rhs = rhs % tuple(func)

        return "%s = %s" % (lhs, rhs), (*lhs_params, *rhs_params)

    def _key_transform_isnull_as_duckdb(self, compiler, connection):
        template = "json_type(%s, %s) IS NULL"
        if not self.rhs:
            template = "json_type(%s, %s) IS NOT NULL"
        return HasKeyOrArrayIndex(self.lhs.lhs, self.lhs.key_name).as_sql(
            compiler, connection, template=template
        )

    def _key_transform_in_resolve_expression_parameter(
        self, compiler, connection, sql, param
    ):
        sql, params = super(KeyTransformIn, self).resolve_expression_parameter(
            compiler, connection, sql, param
        )
        if not hasattr(param, "as_sql") and not connection.features.has_native_json_field:
            if connection.vendor == "duckdb":
                # Wrap each non-null JSON-encoded param with json_extract_string
                # to unwrap the outer JSON encoding, matching the CASE expression
                # used in _key_transform_as_duckdb.
                if params and params[0] == "null":
                    pass  # keep 'null' as-is
                else:
                    sql = "json_extract_string(%s, '$')"
        return sql, params

    for cls, method in [
        (HasKeyLookup, _has_key_as_duckdb),
        (KeyTransform, _key_transform_as_duckdb),
        (KeyTransformExact, _key_transform_exact_as_duckdb),
        (KeyTransformIsNull, _key_transform_isnull_as_duckdb),
    ]:
        if not hasattr(cls, "as_duckdb"):
            cls.as_duckdb = method
    # Patch KeyTransformIn to unwrap JSON-encoded IN params for DuckDB.
    _key_transform_in_resolve_expression_parameter._duckdb_patched = True
    if not getattr(
        KeyTransformIn.resolve_expression_parameter, "_duckdb_patched", False
    ):
        KeyTransformIn.resolve_expression_parameter = (
            _key_transform_in_resolve_expression_parameter
        )


_patch_json_lookups()


def _patch_coalesce_for_duckdb():
    """
    DuckDB 1.5.1 has an internal optimizer bug (StatisticsPropagator::
    TryExecuteAggregates) that crashes when COALESCE wraps MAX() or MIN()
    directly and column statistics are present.  The bug is triggered by
    Django's aggregate `default` parameter, which compiles to
    COALESCE(aggregate_func(...), default_value).

    Workaround: when the first Coalesce argument is a summary aggregate, use
    CASE WHEN agg IS NOT NULL THEN agg ELSE default END instead.  This is
    semantically identical but doesn't hit the broken optimizer path.
    """
    from django.db.models.functions.comparison import Coalesce

    def _coalesce_as_duckdb(self, compiler, connection, **extra_context):
        expressions = self.get_source_expressions()
        # Only apply the workaround when the first expression is an aggregate
        # marked as a summary (set by Django when wrapping aggregate defaults).
        if expressions and getattr(expressions[0], "is_summary", False):
            agg_sql, agg_params = compiler.compile(expressions[0])
            default_sql, default_params = compiler.compile(expressions[1])
            # Duplicate agg_sql: CASE WHEN agg IS NOT NULL THEN agg ELSE default END
            sql = "CASE WHEN (%s) IS NOT NULL THEN (%s) ELSE %s END" % (
                agg_sql,
                agg_sql,
                default_sql,
            )
            return sql, list(agg_params) + list(agg_params) + list(default_params)
        return self.as_sql(compiler, connection, **extra_context)

    if not hasattr(Coalesce, "as_duckdb"):
        Coalesce.as_duckdb = _coalesce_as_duckdb


_patch_coalesce_for_duckdb()


def _patch_lpad_rpad_for_duckdb():
    """
    DuckDB's LPAD/RPAD require INTEGER (not BIGINT) for the length argument.
    LENGTH() returns BIGINT, so we cast the length expression to INTEGER.
    """
    from django.db.models.functions.text import LPad, RPad

    def _lpad_as_duckdb(self, compiler, connection, **extra_context):
        # Compile the three arguments: string, length, fill_text
        exprs = self.get_source_expressions()
        str_sql, str_params = compiler.compile(exprs[0])
        len_sql, len_params = compiler.compile(exprs[1])
        fill_sql, fill_params = compiler.compile(exprs[2])
        sql = "%s(%s, (%s)::INTEGER, %s)" % (
            self.function, str_sql, len_sql, fill_sql
        )
        return sql, [*str_params, *len_params, *fill_params]

    if not hasattr(LPad, "as_duckdb"):
        LPad.as_duckdb = _lpad_as_duckdb
    if not hasattr(RPad, "as_duckdb"):
        RPad.as_duckdb = _lpad_as_duckdb


_patch_lpad_rpad_for_duckdb()


def _patch_cast_for_duckdb():
    """
    Use DuckDB/PostgreSQL ``::`` cast syntax and fix VARCHAR(N) truncation.

    DuckDB's CAST(x AS VARCHAR(N)) does not truncate to N characters — it
    returns the full string.  For CharField output fields we use
    LEFT((x)::VARCHAR, N) which behaves as most backends expect.  For all
    other types we use the ``(expr)::type`` shorthand.
    """
    from django.db.models.functions.comparison import Cast
    from django.db.models import CharField

    def _cast_as_duckdb(self, compiler, connection, **extra_context):
        output_field = self.output_field
        if isinstance(output_field, CharField) and output_field.max_length:
            sql, params = compiler.compile(self.source_expressions[0])
            return (
                "LEFT((%s)::VARCHAR, %d)" % (sql, output_field.max_length),
                params,
            )
        return self.as_sql(
            compiler,
            connection,
            template="(%(expressions)s)::%(db_type)s",
            **extra_context,
        )

    if not hasattr(Cast, "as_duckdb"):
        Cast.as_duckdb = _cast_as_duckdb


_patch_cast_for_duckdb()


def _patch_duration_aggregates_for_duckdb():
    """
    DuckDB does not support SUM(INTERVAL) or AVG(INTERVAL).  Both Sum and Avg
    inherit from FixDurationInputMixin, which Django already uses on Oracle for
    the same problem.  We add an as_duckdb method that converts
    INTERVAL → epoch_us (BIGINT microseconds), aggregates, then converts back
    via to_microseconds().
    """
    from django.db.models.functions.mixins import FixDurationInputMixin

    def _fix_duration_as_duckdb(self, compiler, connection, **extra_context):
        if self.output_field.get_internal_type() == "DurationField":
            # Compile the default aggregate SQL (e.g. SUM("col"), AVG("col"))
            # via the base as_sql, then wrap: epoch_us converts INTERVAL to
            # BIGINT microseconds so the aggregate function works, and
            # to_microseconds converts the result back to INTERVAL.
            sql, params = self.as_sql(compiler, connection, **extra_context)
            # Replace FUNC(expr) with to_microseconds(FUNC(epoch_us(expr))::BIGINT).
            # The compiled sql looks like: SUM("table"."col") or AVG(…)
            # We need to wrap the inner expression with epoch_us().
            inner_sql, inner_params = compiler.compile(
                self.get_source_expressions()[0]
            )
            # Build: FUNC(DISTINCT? epoch_us(inner))
            distinct = "DISTINCT " if getattr(self, "distinct", False) else ""
            func = self.function
            # Reconstruct the filter clause if present.
            filter_sql = ""
            filter_params = ()
            if self.filter:
                filter_sql_part, filter_params = compiler.compile(self.filter)
                filter_sql = " FILTER (WHERE %s)" % filter_sql_part
            agg_sql = "%s(%sepoch_us(%s))%s" % (
                func,
                distinct,
                inner_sql,
                filter_sql,
            )
            return (
                "to_microseconds((%s)::BIGINT)" % agg_sql,
                (*inner_params, *filter_params),
            )
        return self.as_sql(compiler, connection, **extra_context)

    if not hasattr(FixDurationInputMixin, "as_duckdb"):
        FixDurationInputMixin.as_duckdb = _fix_duration_as_duckdb


_patch_duration_aggregates_for_duckdb()


def _patch_modulo_by_zero_for_duckdb():
    """
    OPTIONS["error_on_division_by_zero"] = False: integer modulo by zero
    returns NULL instead of raising.

    DuckDB 2.0 raises on integer and DECIMAL % by zero, where 1.x returned
    NULL.  Its error_on_division_by_zero setting restores NULL, but DuckDB
    deprecated that setting in the release that added it and will remove it,
    so the backend does not use it: it compiles ``a % b`` and ``Mod(a, b)`` as
    ``a % NULLIF(b, 0)``.  That needs no setting, works on every DuckDB
    version, and NULLs only a zero divisor — unlike TRY(a % b), which would
    also turn errors inside either operand into NULL.

    Float divisors are left alone: DOUBLE % 0 is NaN, never an error, and the
    setting did not change it either.
    """
    from django.core.exceptions import FieldError
    from django.db.models import Value
    from django.db.models.expressions import CombinedExpression
    from django.db.models.functions import Mod, NullIf

    def _guard_divisor(divisor):
        try:
            internal_type = divisor.output_field.get_internal_type()
        except FieldError:
            internal_type = None
        if internal_type == "FloatField":
            return divisor
        return NullIf(divisor, Value(0))

    def _nulls_zero_modulo(connection):
        options = connection.settings_dict.get("OPTIONS") or {}
        return options.get("error_on_division_by_zero", True) is False

    def _combined_as_duckdb(self, compiler, connection, **extra_context):
        # Subclasses (DurationExpression, TemporalSubtraction) have their own
        # as_sql; self.as_sql below dispatches to it.
        if self.connector == self.MOD and _nulls_zero_modulo(connection):
            guarded = self.copy()
            guarded.rhs = _guard_divisor(self.rhs)
            return guarded.as_sql(compiler, connection, **extra_context)
        return self.as_sql(compiler, connection, **extra_context)

    def _mod_as_duckdb(self, compiler, connection, **extra_context):
        if _nulls_zero_modulo(connection):
            dividend, divisor = self.get_source_expressions()
            guarded = self.copy()
            guarded.set_source_expressions([dividend, _guard_divisor(divisor)])
            return guarded.as_sql(compiler, connection, **extra_context)
        return self.as_sql(compiler, connection, **extra_context)

    if not hasattr(CombinedExpression, "as_duckdb"):
        CombinedExpression.as_duckdb = _combined_as_duckdb
    if not hasattr(Mod, "as_duckdb"):
        Mod.as_duckdb = _mod_as_duckdb


_patch_modulo_by_zero_for_duckdb()


# Regex that matches %s (parameter placeholder) and %% (escaped percent).
_PARAM_RE = re.compile(r"%%|%s")


def _convert_query(query):
    """Translate Django's %s placeholders to DuckDB's ? placeholders."""
    def replace(m):
        return "?" if m.group() == "%s" else "%"
    return _PARAM_RE.sub(replace, query)


# Phrases DuckDB uses when a transaction has been invalidated by a prior error.
_ABORTED_PHRASES = (
    "transaction is aborted",
    "transaction has been invalidated",
    "current transaction is aborted",
)


def _is_transaction_aborted_error(exc):
    """Return True if *exc* is the 'transaction aborted' sentinel from DuckDB."""
    msg = str(exc).lower()
    return any(phrase in msg for phrase in _ABORTED_PHRASES)


def _duckdb_exc_to_django(exc):
    # DuckDB 2.0 raises integer division by zero as InvalidInputException (a
    # ProgrammingError); PostgreSQL reports it as DataError, so match that.
    if isinstance(exc, duckdb.InvalidInputException) and (
        "division by zero" in str(exc).lower()
    ):
        return DataError(*exc.args).with_traceback(exc.__traceback__)
    for duckdb_type, django_type in _EXC_MAP.items():
        if isinstance(exc, duckdb_type):
            return django_type(*exc.args).with_traceback(exc.__traceback__)
    return exc


class CursorWrapper:
    """
    Wraps the DuckDB connection (used directly as a cursor) to be compatible
    with Django's expectations:
    - Translates %s → ? in query strings.
    - Maps DuckDB exceptions to Django database exceptions.
    - Fixes rowcount: DuckDB 1.x always returns -1 for cursor.rowcount, but
      reports affected rows as a single (Count,) row after DML statements.
      We intercept that row and expose it via the rowcount property.

    IMPORTANT: We wrap ``self.connection`` (the main DuckDB connection) directly
    rather than calling ``connection.cursor()``.  DuckDB's ``cursor()`` method
    creates an *independent* connection with its own transaction state.  If we
    used it, ``BEGIN``/``ROLLBACK``/``COMMIT`` on the parent connection would not
    affect data inserted via the cursor connection, breaking Django's transaction
    management.  Sharing the main connection across all CursorWrapper instances
    means result sets are sequential (calling execute() replaces the previous
    result), but Django's ORM always consumes results fully (fetchone/fetchall)
    before issuing the next query, so this is safe in practice.

    NOTE: This wrapper shares the underlying DuckDB connection across all
    CursorWrapper instances in the same thread.  It is NOT safe for concurrent
    use from multiple threads or async tasks — concurrent execute() calls will
    clobber each other's result sets.
    """

    def __init__(self, cursor, db_wrapper=None):
        self.cursor = cursor
        self.db_wrapper = db_wrapper
        self._rowcount = -1
        self._closed = False
        # Track last executed SQL (post-conversion) so that execute_wrappers
        # modifications are reflected in debug logging.
        self._last_sql = None
        self._last_params = None

    def _consume_dml_count(self):
        """
        After a DML statement DuckDB emits a synthetic result set with a
        single column named 'Count' that holds the affected-row count.
        Consume that row and store the count in ``self._rowcount``.
        For SELECT or INSERT/UPDATE … RETURNING the description will have
        real column names, so we leave those result sets untouched.

        DuckDB 2.0 also reports the count through the native ``rowcount``,
        which is preferred when set: after executemany() the 'Count' row only
        covers the last parameter set, while ``rowcount`` is the total.
        """
        desc = self.cursor.description
        if desc and len(desc) == 1 and desc[0][0] == "Count":
            native = self.cursor.rowcount
            row = self.cursor.fetchone()
            if native >= 0:
                self._rowcount = native
            else:
                self._rowcount = int(row[0]) if row else 0
        else:
            self._rowcount = -1

    def execute(self, query, params=None):
        if self._closed:
            from django.db import ProgrammingError
            raise ProgrammingError("cursor already closed")
        # Only convert %s → ? when params are provided.  Paramless queries may
        # contain literal '%s' in SQL string values (e.g. "SELECT '%s'") which
        # must not be treated as placeholders.
        if params is not None and self._inline_parameters:
            # TODO(#323): testing-only workaround; see literals.py.
            query = inline_params(query, params)
            params = None
        elif params is not None:
            query = _convert_query(query)
            params = list(params)
        # Track last executed SQL/params so last_executed_query() can reflect
        # execute_wrapper modifications (the debug wrapper passes original sql).
        self._last_sql = query
        self._last_params = params
        try:
            if params is None:
                self.cursor.execute(query)
            else:
                self.cursor.execute(query, params)
            self._consume_dml_count()
        except duckdb.DatabaseError as e:
            # DuckDB has no SAVEPOINT support.  When a prior statement failed
            # it marks the entire transaction as aborted.  Subsequent queries
            # then raise "Current transaction is aborted (please ROLLBACK)"
            # instead of executing.
            #
            # Auto-recovery is ONLY safe when Django is NOT inside a managed
            # transaction (atomic block).  Inside atomic(), silently rolling
            # back would discard all prior operations in the block and retry
            # the current query in autocommit mode — breaking transaction
            # semantics.  In that case, let the error propagate so Django's
            # transaction management (validate_no_broken_transaction) handles
            # cleanup.
            if _is_transaction_aborted_error(e):
                in_atomic = (
                    self.db_wrapper is not None
                    and self.db_wrapper.in_atomic_block
                )
                if not in_atomic:
                    try:
                        if self.db_wrapper is not None:
                            self.db_wrapper._transaction_control("rollback")
                        else:
                            self.cursor.rollback()
                    except Exception:
                        pass
                    try:
                        if params is None:
                            self.cursor.execute(query)
                        else:
                            self.cursor.execute(query, params)
                        self._consume_dml_count()
                        return
                    except duckdb.DatabaseError as retry_e:
                        raise _duckdb_exc_to_django(retry_e) from retry_e
            raise _duckdb_exc_to_django(e) from e

    def executemany(self, query, params_list):
        # DuckDB's executemany requires a non-empty params list.
        if not params_list:
            return
        if self._inline_parameters:
            # TODO(#323): testing-only workaround; see literals.py.
            total = 0
            for params in params_list:
                self.execute(query, params)
                total += max(self._rowcount, 0)
            self._rowcount = total
            return
        query = _convert_query(query)
        try:
            self.cursor.executemany(query, [list(p) for p in params_list])
            self._consume_dml_count()
        except duckdb.DatabaseError as e:
            raise _duckdb_exc_to_django(e) from e

    @property
    def _inline_parameters(self):
        return self.db_wrapper is not None and self.db_wrapper.inline_parameters

    def fetchone(self):
        return self.cursor.fetchone()

    def fetchmany(self, size=None):
        if size is None:
            return self.cursor.fetchmany()
        return self.cursor.fetchmany(size)

    def fetchall(self):
        return self.cursor.fetchall()

    def close(self):
        # Mark this cursor wrapper as closed so subsequent execute() calls
        # raise ProgrammingError.  We do NOT close the underlying connection
        # because our CursorWrapper wraps the connection directly; closing it
        # would sever all subsequent queries on this DatabaseWrapper.
        self._closed = True

    def __iter__(self):
        return iter(self.cursor.fetchall())

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    # ------------------------------------------------------------------ #
    # Proxy attributes expected by Django                                  #
    # ------------------------------------------------------------------ #

    @property
    def description(self):
        desc = self.cursor.description
        # Hide the synthetic 'Count' result set that DuckDB adds after DML.
        # After _consume_dml_count() the count row is already consumed, but
        # the description still reflects that pseudo-column.  Return None so
        # callers know there is no actual result set.
        if desc and len(desc) == 1 and desc[0][0] == "Count":
            return None
        return desc

    @property
    def rowcount(self):
        return self._rowcount

    @property
    def lastrowid(self):
        # DuckDB does not expose lastrowid; Django uses RETURNING instead.
        return None


_inlining_warned = False


def _warn_parameter_inlining():
    """Warn, once per process, that parameter inlining is on."""
    # TODO(#323): remove with literals.py.
    global _inlining_warned
    if _inlining_warned:
        return
    _inlining_warned = True
    warnings.warn(
        "django-duckdb is inlining query parameters into SQL text "
        "(OPTIONS['inline_parameters_for_testing']). This is for testing "
        "only and will be removed once DuckDB fixes "
        "https://github.com/duckdb/duckdb-quack/issues/323.",
        RuntimeWarning,
        stacklevel=3,
    )


def _sql_string(value):
    """*value* as a single-quoted SQL string literal."""
    return "'%s'" % str(value).replace("'", "''")


# Catalog name the Quack server is ATTACHed under on each client.
_QUACK_CATALOG = "quack_remote"


def _connect_to_quack_server(connection, quack):
    """
    ATTACH the Quack server on local *connection* and CONNECT to it, so every
    later statement — DDL, DML, catalog functions, SET — runs on the server.

    CONNECT rather than ATTACH + USE: an attached Quack catalog caches the
    server's schema client-side and misses DDL made by other clients.
    """
    # The client converts results into Python objects with its *own*
    # TimeZone — a TIMESTAMPTZ comes back in it — so UTC must be set locally
    # as well as on the server (init_connection_state() sets the latter).
    connection.execute("SET TimeZone = 'UTC'")
    attach_options = []
    for name, value in quack["attach"].items():
        if isinstance(value, bool):
            attach_options.append("%s %s" % (name, "true" if value else "false"))
        else:
            attach_options.append("%s %s" % (name, _sql_string(value)))
    connection.execute(
        "ATTACH %s AS %s%s"
        % (
            _sql_string(quack["uri"]),
            _QUACK_CATALOG,
            " (%s)" % ", ".join(attach_options) if attach_options else "",
        )
    )
    connection.execute("CONNECT %s" % _QUACK_CATALOG)
    if quack["database"]:
        connection.execute(
            'USE "%s"' % str(quack["database"]).replace('"', '""')
        )


def _varchar_column(data):
    """Return varchar type string, omitting the length for unlimited fields."""
    if data.get("max_length") is None:
        return "varchar"
    return "varchar(%(max_length)s)" % data


class DatabaseWrapper(BaseDatabaseWrapper):
    vendor = "duckdb"
    display_name = "DuckDB"
    Database = duckdb

    # ------------------------------------------------------------------ #
    # Type mappings                                                        #
    # ------------------------------------------------------------------ #

    data_types = {
        "AutoField": "integer",
        "BigAutoField": "bigint",
        "BinaryField": "blob",
        "BooleanField": "boolean",
        "CharField": _varchar_column,
        "DateField": "date",
        # TIMESTAMP (naive), not TIMESTAMPTZ.  PostgreSQL uses TIMESTAMPTZ
        # because its server-side session timezone lets multiple clients see
        # values in their own timezone.  DuckDB is embedded (single client),
        # so that benefit doesn't apply.  TIMESTAMPTZ would also require:
        # - ensure_timezone() to track Django's TIME_ZONE setting,
        # - workarounds for ICU LMT offsets corrupting pre-1900 dates,
        # - a ::TIMESTAMP::TIME cast path (TIMESTAMPTZ→TIME is unsupported),
        # - pytz.UTC→stdlib normalisation in the converter.
        # Naive TIMESTAMP with Python-side conversion (see operations.py
        # adapt/convert_datetimefield_value) avoids all of this.
        "DateTimeField": "timestamp",
        "DecimalField": "decimal(%(max_digits)s, %(decimal_places)s)",
        "DurationField": "interval",
        "FileField": _varchar_column,
        "FilePathField": _varchar_column,
        "FloatField": "double",
        "IntegerField": "integer",
        "BigIntegerField": "bigint",
        "IPAddressField": "varchar(15)",
        "GenericIPAddressField": "varchar(39)",
        "JSONField": "json",
        "OneToOneField": "integer",
        "PositiveBigIntegerField": "bigint",
        "PositiveIntegerField": "integer",
        "PositiveSmallIntegerField": "smallint",
        "SlugField": _varchar_column,
        "SmallAutoField": "smallint",
        "SmallIntegerField": "smallint",
        "TextField": "varchar",
        "TimeField": "time",
        "UUIDField": "uuid",
    }

    data_type_check_constraints = {
        "PositiveBigIntegerField": '"%(column)s" >= 0',
        "PositiveIntegerField": '"%(column)s" >= 0',
        "PositiveSmallIntegerField": '"%(column)s" >= 0',
    }

    # ------------------------------------------------------------------ #
    # Operator mappings                                                    #
    # ------------------------------------------------------------------ #

    operators = {
        "exact": "= %s",
        "iexact": "ILIKE %s ESCAPE '\\'",
        "contains": "LIKE %s ESCAPE '\\'",
        "icontains": "ILIKE %s ESCAPE '\\'",
        # regex / iregex: handled by DatabaseOperations.regex_lookup() instead
        # of the operators dict, so DuckDB's regexp_matches() function is used
        # (which performs partial/substring matching like PostgreSQL's ~).
        # Entries absent here → Regex.as_sql falls back to ops.regex_lookup().
        "gt": "> %s",
        "gte": ">= %s",
        "lt": "< %s",
        "lte": "<= %s",
        "startswith": "LIKE %s ESCAPE '\\'",
        "endswith": "LIKE %s ESCAPE '\\'",
        "istartswith": "ILIKE %s ESCAPE '\\'",
        "iendswith": "ILIKE %s ESCAPE '\\'",
    }

    # pattern_esc is used when the RHS of a LIKE lookup is a column
    # reference (not a literal value).  Django's _get_check_sql() later passes
    # the assembled SQL through Python's % formatting (sql % params), so any
    # bare % that is not a placeholder must be doubled to %% so it survives
    # the substitution as a literal %.
    pattern_esc = (
        r"REPLACE(REPLACE(REPLACE({}, '\', '\\'), '%%', '\%%'), '_', '\_')"
    )
    pattern_ops = {
        "contains": "LIKE '%%' || {} || '%%' ESCAPE '\\'",
        "icontains": "ILIKE '%%' || {} || '%%' ESCAPE '\\'",
        "startswith": "LIKE {} || '%%' ESCAPE '\\'",
        "istartswith": "ILIKE {} || '%%' ESCAPE '\\'",
        "endswith": "LIKE '%%' || {} ESCAPE '\\'",
        "iendswith": "ILIKE '%%' || {} ESCAPE '\\'",
    }

    # ------------------------------------------------------------------ #
    # Class references                                                     #
    # ------------------------------------------------------------------ #

    SchemaEditorClass = DatabaseSchemaEditor
    client_class = DatabaseClient
    creation_class = DatabaseCreation
    features_class = DatabaseFeatures
    introspection_class = DatabaseIntrospection
    ops_class = DatabaseOperations

    # ------------------------------------------------------------------ #
    # Connection lifecycle                                                 #
    # ------------------------------------------------------------------ #

    # OPTIONS keys that map to DuckDB pre-connection config (duckdb.connect config=).
    # These affect the DuckDB engine before any session begins.
    _CONFIG_OPTIONS = frozenset([
        "extension_directory",
        "autoinstall_known_extensions",
        "autoload_known_extensions",
        # DuckDB 2.0 defaults this to "latest", which writes the v2.0.0
        # storage format that DuckDB 1.x cannot read.  Pin it (e.g. to
        # "v1.2.0") to keep a database file readable by older clients.
        "storage_compatibility_version",
    ])

    # OPTIONS keys that are applied as SET statements after connection.
    _SESSION_OPTIONS = frozenset([
        "memory_limit",
        "threads",
        "temp_directory",
        "s3_endpoint",
        "s3_use_ssl",
        "s3_url_style",
        "s3_region",
        "preserve_insertion_order",
    ])

    # S3 credential keys applied via get_s3_credentials().  Kept separate
    # from _SESSION_OPTIONS so applications can override the dict to supply
    # rotating credentials (IAM/IRSA) without touching the static session
    # settings path.  DuckDB accepts these as session state, so they are
    # applied inside init_connection_state() on every (re)connect.
    _S3_CREDENTIAL_KEYS = frozenset([
        "s3_access_key_id",
        "s3_secret_access_key",
        "s3_session_token",
    ])

    # OPTIONS that would reconfigure a Quack *server* for every client (or,
    # for the connect-time ones, mean nothing on the local client), so Quack
    # mode refuses them; they belong in the server's own configuration.
    # Measured on DuckDB 2.0.0 by SETting each from one client and reading it
    # from another — duckdb_settings().scope reports GLOBAL for session-scoped
    # settings such as TimeZone too, so it cannot tell them apart.
    _QUACK_SERVER_OPTIONS = frozenset([
        "memory_limit",
        "threads",
        "temp_directory",
        "preserve_insertion_order",
        "default_transaction_invalidation_policy",
        "storage_compatibility_version",
        "read_only",
    ])

    # Quack connection OPTIONS and the ATTACH option each one maps to.
    _QUACK_ATTACH_OPTIONS = {
        "quack_token": "TOKEN",
        "quack_disable_ssl": "DISABLE_SSL",
        "quack_ssl_fingerprint": "SSL_FINGERPRINT",
        "quack_client_id": "CLIENT_ID",
    }

    # ------------------------------------------------------------------ #
    # Version and capability detection                                     #
    # ------------------------------------------------------------------ #

    def get_database_version(self):
        return self.duckdb_version

    @cached_property
    def duckdb_version(self):
        """
        The engine version as a (major, minor, patch) tuple.

        Embedded, the engine is the ``duckdb`` package itself and no query is
        needed in the normal case.  Builds whose ``__version__`` does not parse
        fall back to asking the engine — as does Quack mode, where the engine
        is the server's and may differ from the local package.
        """
        if self.is_quack and self.connection is not None:
            return _parse_version(
                self.connection.execute("SELECT version()").fetchone()[0]
            ) or (0, 0, 0)
        version = None if self.is_quack else _parse_version(
            getattr(duckdb, "__version__", "")
        )
        if version is None:
            with self.temporary_connection() as cursor:
                cursor.execute("SELECT version()")
                version = _parse_version(cursor.fetchone()[0])
        return version or (0, 0, 0)

    @cached_property
    def supports_setval(self):
        """
        True when the engine ships ``setval()`` for sequences (DuckDB 2.0+).

        Probed from the function catalog rather than compared against
        ``duckdb_version``: 2.0 preview builds still report themselves as
        1.6.0-dev, and would be misread by a version comparison.
        """
        with self.temporary_connection() as cursor:
            cursor.execute(
                "SELECT 1 FROM duckdb_functions() WHERE function_name = 'setval'"
            )
            return cursor.fetchone() is not None

    @property
    def is_quack(self):
        """True when NAME is a Quack server URI (client/server mode)."""
        return str(self.settings_dict.get("NAME") or "").startswith("quack:")

    # TODO(#323): remove inline_parameters, _binding_works() and
    # _parameter_inlining() together with literals.py once DuckDB ships the
    # fix for https://github.com/duckdb/duckdb-quack/issues/323.
    inline_parameters = False

    def _binding_works(self):
        """False when the engine drops bound parameters (Quack, #323)."""
        # Probed once per connection: over Quack the failing probe aborts an
        # open transaction, and init_connection_state() can be re-run on a
        # live connection (Django's own suite does so inside a test).
        if getattr(self, "_binding_probed_on", None) is self.connection:
            return self._binding_probe_result
        try:
            row = self.connection.execute("SELECT ?::INTEGER", [1]).fetchone()
            result = row == (1,)
        except duckdb.InvalidInputException as e:
            # 2.0.0's Quack drops the values; 2.0.1's refuses the statement.
            msg = str(e).lower()
            if (
                "values were not provided" not in msg
                and "cannot be executed while connect-ed" not in msg
            ):
                raise
            result = False
        self._binding_probed_on = self.connection
        self._binding_probe_result = result
        return result

    def _parameter_inlining(self, options):
        """
        Decide whether this connection inlines parameters into the SQL text.

        Inlining is a TESTING-ONLY stopgap for Quack's missing parameter
        binding (#323), enabled by OPTIONS["inline_parameters_for_testing"].
        Without the option, a Quack server that cannot bind parameters is a
        configuration error rather than something to paper over.
        """
        requested = bool(options.get("inline_parameters_for_testing", False))
        if requested and self.duckdb_version < (2, 0, 0):
            # 1.x's parser stops at a NUL byte in the SQL text, and its client
            # binds Decimals with a positive exponent wrongly, so inlined
            # values would not match bound ones.  Quack needs 2.0 anyway.
            raise ImproperlyConfigured(
                "OPTIONS['inline_parameters_for_testing'] requires DuckDB 2.0+."
            )
        if self.is_quack and not self._binding_works():
            if not requested:
                raise ImproperlyConfigured(
                    "The DuckDB Quack server at %r cannot bind query parameters "
                    "yet (https://github.com/duckdb/duckdb-quack/issues/323), so "
                    "the Django backend cannot run against it. "
                    "OPTIONS['inline_parameters_for_testing'] = True works around "
                    "this for testing only; it is not safe for production and "
                    "will be removed once DuckDB ships the fix."
                    % self.settings_dict["NAME"]
                )
            _warn_parameter_inlining()
            return True
        if requested and self.is_quack:
            warnings.warn(
                "OPTIONS['inline_parameters_for_testing'] is obsolete: this "
                "Quack server binds parameters (duckdb-quack#323 is fixed). "
                "Remove the option.",
                RuntimeWarning,
                stacklevel=2,
            )
            return False
        if requested:
            _warn_parameter_inlining()
        return requested

    def _check_quack_server_policy(self, policy):
        """Raise unless the Quack server keeps syntactic errors non-fatal."""
        if not self._has_setting(policy):
            return
        value = self.connection.execute(
            "SELECT current_setting(%s)" % _sql_string(policy)
        ).fetchone()[0]
        if value != "SYNTACTIC_ERRORS_DO_NOT_INVALIDATE":
            raise ImproperlyConfigured(
                "The DuckDB Quack server at %r runs with %s = %r. The Django "
                "backend needs 'SYNTACTIC_ERRORS_DO_NOT_INVALIDATE' (migrations "
                "probe the catalog inside transactions). Run "
                "SET default_transaction_invalidation_policy = "
                "'SYNTACTIC_ERRORS_DO_NOT_INVALIDATE' on the server before "
                "quack_serve()." % (self.settings_dict["NAME"], policy, value)
            )

    def _has_setting(self, name):
        """True when *name* is a known DuckDB setting on this build."""
        # Inlined rather than bound: Quack cannot bind parameters yet (#323),
        # and *name* is always one of the backend's own setting names.
        # current_setting() rather than duckdb_settings(): since 2.0.1,
        # duckdb_settings() hides deprecated settings that still work.
        try:
            self.connection.execute(
                "SELECT current_setting(%s)" % _sql_string(name)
            ).fetchall()
        except duckdb.Error:
            return False
        return True

    # ------------------------------------------------------------------ #
    # Connection parameters                                                #
    # ------------------------------------------------------------------ #

    def get_connection_params(self):
        settings = self.settings_dict
        database = settings.get("NAME") or ":memory:"
        if not database:
            raise ImproperlyConfigured(
                "settings.DATABASES is improperly configured. "
                "Please supply the NAME value for the DuckDB backend."
            )
        options = settings.get("OPTIONS", {})

        if self.is_quack:
            return self._quack_connection_params(options)

        kwargs = {"database": database}

        # read_only is a direct duckdb.connect() kwarg.
        if "read_only" in options:
            kwargs["read_only"] = options["read_only"]

        # Pre-connection config options go into the config dict.
        config = {k: options[k] for k in self._CONFIG_OPTIONS if k in options}
        if config:
            kwargs["config"] = config

        return kwargs

    def _quack_connection_params(self, options):
        """
        Connection parameters for Quack mode: a local in-memory DuckDB that
        ATTACHes the server and routes every statement to it with CONNECT.
        """
        server_side = sorted(self._QUACK_SERVER_OPTIONS.intersection(options))
        if server_side:
            raise ImproperlyConfigured(
                "OPTIONS %s cannot be set from a Quack client: they configure "
                "the DuckDB server for every client. Set them on the server."
                % ", ".join(server_side)
            )
        config = {k: options[k] for k in self._CONFIG_OPTIONS if k in options}
        quack = {
            "uri": self.settings_dict["NAME"],
            "attach": {
                attach_option: options[key]
                for key, attach_option in self._QUACK_ATTACH_OPTIONS.items()
                if options.get(key) is not None
            },
            "database": options.get("quack_database"),
        }
        kwargs = {"database": ":memory:", "quack": quack}
        if config:
            kwargs["config"] = config
        return kwargs

    @async_unsafe
    def get_new_connection(self, conn_params):
        conn_params = dict(conn_params)
        quack = conn_params.pop("quack", None)
        connection = duckdb.connect(**conn_params)
        if quack is None:
            return connection
        try:
            _connect_to_quack_server(connection, quack)
        except BaseException:
            connection.close()
            raise
        return connection

    def get_s3_credentials(self):
        """
        Return a dict of S3 credential values to apply on each (re)connect.

        The default implementation reads static credentials from
        ``settings_dict["OPTIONS"]``.  Applications needing rotating
        credentials (IAM/IRSA, instance profiles, STS) should subclass
        ``DatabaseWrapper`` and override this method — the same shape as
        overriding ``get_connection_params()`` on other Django backends.

        Recognised keys: ``s3_access_key_id``, ``s3_secret_access_key``,
        ``s3_session_token``.  Any subset may be returned; missing keys are
        simply not applied.

        Called from ``init_connection_state()`` because DuckDB accepts S3
        credentials as session state (``SET s3_access_key_id = ...``)
        rather than as connection parameters.
        """
        options = self.settings_dict.get("OPTIONS", {})
        return {
            key: options[key]
            for key in self._S3_CREDENTIAL_KEYS
            if key in options
        }

    def _apply_session_setting(self, key, value):
        """Apply a single ``SET key = value`` statement, quoting as needed."""
        if isinstance(value, bool):
            self.connection.execute(
                "SET %s = %s" % (key, "true" if value else "false")
            )
        elif isinstance(value, (int, float)):
            self.connection.execute("SET %s = %s" % (key, value))
        else:
            escaped = str(value).replace("'", "''")
            self.connection.execute("SET %s = '%s'" % (key, escaped))

    def init_connection_state(self):
        # Always set DuckDB's session timezone to UTC.  DuckDB may inherit the
        # system/ICU locale timezone (e.g. America/Chicago from en_US locale)
        # which would cause CURRENT_TIMESTAMP to return local time instead of
        # UTC.  Django stores timestamps as UTC-naive TIMESTAMP values; all
        # TIMESTAMPTZ-returning expressions (CURRENT_TIMESTAMP, AT TIME ZONE
        # results) must be normalised to UTC wall-clock before stripping tzinfo.
        self.connection.execute("SET TimeZone = 'UTC'")

        options = self.settings_dict.get("OPTIONS", {})

        self.inline_parameters = self._parameter_inlining(options)

        # DuckDB 2.0 invalidates the whole transaction on *any* statement
        # error.  DuckDB 1.x only did so for errors raised while touching data
        # (constraint violations, conflicts); a parser, binder or catalog error
        # left the transaction usable.  Both Django and this backend rely on
        # that tolerance — schema.py probes for columns and sequences inside a
        # migration's transaction and falls back when the probe fails — so
        # restore the 1.x semantics unless the project asked for something
        # else via OPTIONS.
        #
        # Applied outside _SESSION_OPTIONS because the setting only exists on
        # DuckDB 2.0+: a project that configures it must still be able to run
        # against 1.x, where there is nothing to configure.
        policy = "default_transaction_invalidation_policy"
        if self.is_quack:
            # Server-global on Quack: setting it here would change every
            # client of the server, so require the server to be configured.
            self._check_quack_server_policy(policy)
        elif self._has_setting(policy):
            self._apply_session_setting(
                policy,
                options.get(policy, "SYNTACTIC_ERRORS_DO_NOT_INVALIDATE"),
            )

        # OPTIONS["error_on_division_by_zero"] is not SET on the session:
        # DuckDB deprecated that setting.  It changes how the backend compiles
        # modulo instead — see _patch_modulo_by_zero_for_duckdb().

        # Load extensions before applying session settings (e.g. httpfs must be
        # loaded before S3 credentials can be SET).
        for ext in options.get("extensions", []):
            self.connection.execute("LOAD %s" % ext)

        # Apply session settings from OPTIONS.
        for key in self._SESSION_OPTIONS:
            if key not in options:
                continue
            self._apply_session_setting(key, options[key])

        # Apply S3 credentials from get_s3_credentials().  This runs on every
        # (re)connect so overrides that return rotating credentials (IAM/IRSA)
        # pick up new values without restarting the process.
        for key, value in self.get_s3_credentials().items():
            self._apply_session_setting(key, value)

        # When USE_TZ=True the backend uses DuckDB's AT TIME ZONE with IANA
        # timezone names (e.g. 'America/New_York').  This requires the ICU
        # extension, which is bundled with DuckDB and auto-loaded, but may be
        # absent in unusual builds.  Fail fast with a clear message.
        from django.conf import settings as django_settings
        if getattr(django_settings, "USE_TZ", False):
            try:
                self.connection.execute(
                    "SELECT TIMESTAMP '2000-01-01 00:00:00'"
                    " AT TIME ZONE 'UTC' AT TIME ZONE 'UTC'"
                )
            except Exception:
                raise ImproperlyConfigured(
                    "DuckDB's ICU extension is required for USE_TZ=True "
                    "(it enables named IANA timezone support via AT TIME ZONE). "
                    "The extension is bundled with DuckDB and should load "
                    "automatically. Check your DuckDB installation."
                )

        # Runs check_database_version_supported() against
        # features.minimum_database_version.
        super().init_connection_state()

    @async_unsafe
    def create_cursor(self, name=None):
        # Use the main connection directly — NOT connection.cursor().
        # See CursorWrapper docstring for why this matters for transactions.
        return CursorWrapper(self.connection, db_wrapper=self)

    # ------------------------------------------------------------------ #
    # Transaction management                                               #
    # ------------------------------------------------------------------ #

    def _set_autocommit(self, autocommit):
        # DuckDB is in autocommit mode by default and returns to it after
        # commit() / rollback(), so autocommit=True needs no action.
        if not autocommit:
            with self.wrap_database_errors:
                self._transaction_control("begin")

    def _start_transaction_under_autocommit(self):
        self._transaction_control("begin")

    def _commit(self):
        if self.connection is not None:
            with self.wrap_database_errors:
                return self._transaction_control("commit")

    def _transaction_control(self, action):
        """
        Begin, commit or roll back the transaction (*action* names which).

        In Quack mode this must be SQL: the client API's begin(), commit() and
        rollback() act on the local client's own transaction, which CONNECT
        does not route to the server — the server-side transaction would stay
        open, its writes invisible to every other client.
        """
        if self.is_quack:
            self.connection.execute(
                {"begin": "BEGIN TRANSACTION", "commit": "COMMIT",
                 "rollback": "ROLLBACK"}[action]
            )
        else:
            getattr(self.connection, action)()

    def _rollback(self):
        # DuckDB auto-rolls-back a transaction when a statement errors.
        # If a caller then calls rollback() again, DuckDB raises
        # "cannot rollback - no transaction is active".  Silently ignore
        # that case; the connection is already in a clean state.
        try:
            self._transaction_control("rollback")
        except duckdb.TransactionException:
            pass

    def validate_no_broken_transaction(self):
        """
        Override to auto-recover instead of raising.

        Django's default raises TransactionManagementError when
        ``needs_rollback`` is True, preventing ALL subsequent queries in
        the connection.  Since DuckDB has no SAVEPOINT support we cannot
        recover within an atomic block; instead, we roll back the whole
        transaction to get back to a clean state and clear the flag so
        that subsequent queries (e.g. tearDown cleanup) can proceed.
        """
        if self.needs_rollback:
            try:
                if self.connection:
                    self._transaction_control("rollback")
            except Exception:
                pass
            self.needs_rollback = False

    # ------------------------------------------------------------------ #
    # Constraint checking                                                  #
    # ------------------------------------------------------------------ #

    def disable_constraint_checking(self):
        # DuckDB enforces FK constraints and has no way to disable them.
        return False

    def enable_constraint_checking(self):
        pass

    def check_constraints(self, table_names=None):
        pass

    # ------------------------------------------------------------------ #
    # Healthcheck                                                          #
    # ------------------------------------------------------------------ #

    def is_usable(self):
        try:
            self.connection.execute("SELECT 1")
            return True
        except Exception:
            return False

    def is_in_memory_db(self):
        # A Quack server's databases outlive any one client connection.
        if self.is_quack:
            return False
        return self.creation.is_in_memory_db(self.settings_dict["NAME"])
