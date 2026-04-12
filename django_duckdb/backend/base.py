"""
DuckDB backend for Django.

DuckDB uses qmark (?) paramstyle; Django generates %s. The CursorWrapper
translates between the two. Each DuckDB connection runs in auto-commit mode
by default; Django transaction management is implemented via explicit
BEGIN / COMMIT / ROLLBACK calls.
"""

import re

import duckdb
from django.core.exceptions import ImproperlyConfigured

# DuckDB doesn't implement the full DB-API 2.0 exception hierarchy.
# Django's DatabaseErrorWrapper looks up these types by name on the Database
# module, so we add the missing ones as aliases.
if not hasattr(duckdb, "InterfaceError"):
    duckdb.InterfaceError = duckdb.Error

# DB-API 2.0 requires a Binary constructor; Django's BinaryField calls
# connection.Database.Binary(value).  DuckDB accepts raw bytes for BLOB
# columns, so we expose bytes as the Binary type.
if not hasattr(duckdb, "Binary"):
    duckdb.Binary = bytes
from django.db import DatabaseError, IntegrityError, OperationalError
from django.db.backends.base.base import BaseDatabaseWrapper
from django.utils.asyncio import async_unsafe

from .client import DatabaseClient
from .creation import DatabaseCreation
from .features import DatabaseFeatures
from .introspection import DatabaseIntrospection
from .operations import DatabaseOperations
from .schema import DatabaseSchemaEditor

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
        KeyTransformIsNull,
    )

    def _has_key_as_duckdb(self, compiler, connection):
        # DuckDB: json_type(col, path) returns NULL for missing keys.
        return self.as_sql(
            compiler, connection, template="json_type(%s, %s) IS NOT NULL"
        )

    def _key_transform_as_duckdb(self, compiler, connection):
        lhs, params, key_transforms = self.preprocess_lhs(compiler, connection)
        json_path = connection.ops.compile_json_path(key_transforms)
        # json_extract returns the raw JSON representation; for scalar string
        # values Django expects a string without extra JSON quoting, so we
        # use json_extract_string which strips the surrounding quotes.
        return "json_extract_string(%s, %%s)" % lhs, (*params, json_path)

    def _key_transform_isnull_as_duckdb(self, compiler, connection):
        template = "json_type(%s, %s) IS NULL"
        if not self.rhs:
            template = "json_type(%s, %s) IS NOT NULL"
        return HasKeyOrArrayIndex(self.lhs.lhs, self.lhs.key_name).as_sql(
            compiler, connection, template=template
        )

    if not hasattr(HasKeyLookup, "as_duckdb"):
        HasKeyLookup.as_duckdb = _has_key_as_duckdb
    if not hasattr(KeyTransform, "as_duckdb"):
        KeyTransform.as_duckdb = _key_transform_as_duckdb
    if not hasattr(KeyTransformIsNull, "as_duckdb"):
        KeyTransformIsNull.as_duckdb = _key_transform_isnull_as_duckdb


_patch_json_lookups()

# Regex that matches %s (parameter placeholder) and %% (escaped percent).
_PARAM_RE = re.compile(r"%%|%s")


def _convert_query(query):
    """Translate Django's %s placeholders to DuckDB's ? placeholders."""
    def replace(m):
        return "?" if m.group() == "%s" else "%"
    return _PARAM_RE.sub(replace, query)


# Map DuckDB exception types to Django's database exception hierarchy.
def _duckdb_exc_to_django(exc):
    if isinstance(exc, duckdb.IntegrityError):
        return IntegrityError(*exc.args).with_traceback(exc.__traceback__)
    if isinstance(exc, duckdb.OperationalError):
        return OperationalError(*exc.args).with_traceback(exc.__traceback__)
    if isinstance(exc, duckdb.DatabaseError):
        return DatabaseError(*exc.args).with_traceback(exc.__traceback__)
    return exc


class CursorWrapper:
    """
    Wraps the DuckDB connection (used directly as a cursor) to be compatible
    with Django's expectations:
    - Translates %s → ? in query strings.
    - Maps DuckDB exceptions to Django database exceptions.
    - Fixes rowcount: DuckDB always returns -1 for cursor.rowcount, but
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
    """

    def __init__(self, cursor):
        self.cursor = cursor
        self._rowcount = -1

    def _consume_dml_count(self):
        """
        After a DML statement DuckDB emits a synthetic result set with a
        single column named 'Count' that holds the affected-row count.
        Consume that row and store the count in ``self._rowcount``.
        For SELECT or INSERT/UPDATE … RETURNING the description will have
        real column names, so we leave those result sets untouched.
        """
        desc = self.cursor.description
        if desc and len(desc) == 1 and desc[0][0] == "Count":
            row = self.cursor.fetchone()
            self._rowcount = int(row[0]) if row else 0
        else:
            self._rowcount = -1

    def execute(self, query, params=None):
        query = _convert_query(query)
        try:
            if params is None:
                self.cursor.execute(query)
            else:
                self.cursor.execute(query, list(params))
            self._consume_dml_count()
        except duckdb.DatabaseError as e:
            raise _duckdb_exc_to_django(e) from e

    def executemany(self, query, params_list):
        query = _convert_query(query)
        try:
            self.cursor.executemany(query, [list(p) for p in params_list])
            self._consume_dml_count()
        except duckdb.DatabaseError as e:
            raise _duckdb_exc_to_django(e) from e

    def fetchone(self):
        return self.cursor.fetchone()

    def fetchmany(self, size=None):
        if size is None:
            return self.cursor.fetchmany()
        return self.cursor.fetchmany(size)

    def fetchall(self):
        return self.cursor.fetchall()

    def close(self):
        # The cursor wraps the main connection; do NOT close it here.
        # Django calls cursor.close() at the end of each with-statement, but
        # closing the main connection would sever all subsequent queries.
        pass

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
        "CharField": "varchar(%(max_length)s)",
        "DateField": "date",
        "DateTimeField": "timestamp",
        "DecimalField": "decimal(%(max_digits)s, %(decimal_places)s)",
        "DurationField": "bigint",
        "FileField": "varchar(%(max_length)s)",
        "FilePathField": "varchar(%(max_length)s)",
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
        "SlugField": "varchar(%(max_length)s)",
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

    def get_connection_params(self):
        settings = self.settings_dict
        database = settings.get("NAME") or ":memory:"
        if not database:
            raise ImproperlyConfigured(
                "settings.DATABASES is improperly configured. "
                "Please supply the NAME value for the DuckDB backend."
            )
        return {"database": database}

    @async_unsafe
    def get_new_connection(self, conn_params):
        return duckdb.connect(**conn_params)

    def init_connection_state(self):
        pass

    @async_unsafe
    def create_cursor(self, name=None):
        # Use the main connection directly — NOT connection.cursor().
        # See CursorWrapper docstring for why this matters for transactions.
        return CursorWrapper(self.connection)

    # ------------------------------------------------------------------ #
    # Transaction management                                               #
    # ------------------------------------------------------------------ #

    def _set_autocommit(self, autocommit):
        with self.wrap_database_errors:
            if not autocommit:
                # Start a transaction; DuckDB is in autocommit mode by
                # default and returns to it after commit() / rollback().
                self.connection.begin()
            # autocommit=True: already in autocommit mode after commit/rollback.

    def _start_transaction_under_autocommit(self):
        self.connection.begin()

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
        return self.creation.is_in_memory_db(self.settings_dict["NAME"])

    def close(self):
        self.validate_thread_sharing()
        # Closing an in-memory DuckDB connection destroys the database.
        # Ignore close requests to prevent data loss during tests that call
        # conn.close() for connection-reset hygiene (TransactionTestCase).
        if not self.is_in_memory_db():
            super().close()
