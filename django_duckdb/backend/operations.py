import datetime
import decimal
import json
import uuid

from django.conf import settings
from django.db import DataError
from django.db.backends.base.operations import BaseDatabaseOperations
from django.db.models.constants import OnConflict
from django.utils import timezone


class DatabaseOperations(BaseDatabaseOperations):
    cast_char_field_without_max_length = "varchar"
    cast_data_types = {
        "AutoField": "integer",
        "BigAutoField": "bigint",
        "SmallAutoField": "smallint",
        "CharField": "varchar",
        "TextField": "varchar",
        "IntegerField": "integer",
        "BigIntegerField": "bigint",
        "SmallIntegerField": "smallint",
        "FloatField": "double",
        "DecimalField": "decimal",
        "BooleanField": "boolean",
        "DateField": "date",
        "DateTimeField": "timestamp",
        "TimeField": "time",
        "UUIDField": "uuid",
    }
    explain_prefix = "EXPLAIN"

    # ------------------------------------------------------------------ #
    # Quoting / naming                                                     #
    # ------------------------------------------------------------------ #

    def quote_name(self, name):
        return '"%s"' % name.replace('"', '""')

    # ------------------------------------------------------------------ #
    # LIMIT                                                                #
    # ------------------------------------------------------------------ #

    def no_limit_value(self):
        # DuckDB does not accept LIMIT -1; returning None omits the clause.
        return None

    # ------------------------------------------------------------------ #
    # Date / time extraction and truncation                               #
    # ------------------------------------------------------------------ #

    def date_extract_sql(self, lookup_type, sql, params):
        if lookup_type == "week_day":
            # Django week_day: 1=Sunday … 7=Saturday
            # DuckDB EXTRACT(dow): 0=Sunday … 6=Saturday
            return f"(EXTRACT('dow' FROM ({sql}))::INTEGER + 1)", params
        if lookup_type == "iso_week_day":
            # Both Django and DuckDB EXTRACT(isodow): 1=Monday … 7=Sunday
            return f"EXTRACT('isodow' FROM ({sql}))::INTEGER", params
        return f"EXTRACT('{lookup_type}' FROM ({sql}))::INTEGER", params

    def datetime_extract_sql(self, lookup_type, sql, params, tzname=None):
        # Identical logic to date_extract_sql — DuckDB EXTRACT works on both.
        return self.date_extract_sql(lookup_type, sql, params)

    def date_trunc_sql(self, lookup_type, sql, params, tzname=None):
        return f"DATE_TRUNC('{lookup_type}', ({sql}))::DATE", params

    def datetime_trunc_sql(self, lookup_type, sql, params, tzname=None):
        return f"DATE_TRUNC('{lookup_type}', ({sql}))", params

    def time_trunc_sql(self, lookup_type, sql, params, tzname=None):
        # DuckDB cannot DATE_TRUNC a TIME directly; cast through TIMESTAMP.
        return f"DATE_TRUNC('{lookup_type}', ({sql})::TIMESTAMP)::TIME", params

    def datetime_cast_date_sql(self, sql, params):
        return f"({sql})::DATE", params

    def datetime_cast_time_sql(self, sql, params):
        return f"({sql})::TIME", params

    # ------------------------------------------------------------------ #
    # Expression combiners                                                 #
    # ------------------------------------------------------------------ #

    def combine_expression(self, connector, sub_expressions):
        if connector == "#":
            # PostgreSQL-style bitwise XOR; DuckDB uses xor()
            return "xor(%s)" % ", ".join(sub_expressions)
        return super().combine_expression(connector, sub_expressions)

    def combine_duration_expression(self, connector, sub_expressions):
        # Durations are stored as BIGINT microseconds; plain arithmetic works.
        return self.combine_expression(connector, sub_expressions)

    # ------------------------------------------------------------------ #
    # Value adapters                                                       #
    # ------------------------------------------------------------------ #

    def adapt_datetimefield_value(self, value):
        if value is None:
            return None
        if timezone.is_aware(value):
            if settings.USE_TZ:
                value = timezone.make_naive(value, self.connection.timezone)
            else:
                raise ValueError(
                    "DuckDB backend does not support timezone-aware datetimes "
                    "when USE_TZ is False."
                )
        return value

    def adapt_timefield_value(self, value):
        if value is None:
            return None
        if timezone.is_aware(value):
            raise ValueError("DuckDB does not support timezone-aware times.")
        return value

    def adapt_decimalfield_value(self, value, max_digits=None, decimal_places=None):
        return value  # DuckDB accepts Decimal objects natively

    def adapt_ipaddressfield_value(self, value):
        return value or None

    # ------------------------------------------------------------------ #
    # DB converters (post-fetch)                                          #
    # ------------------------------------------------------------------ #

    def get_db_converters(self, expression):
        converters = super().get_db_converters(expression)
        internal_type = expression.output_field.get_internal_type()
        if internal_type == "DurationField":
            converters.append(self.convert_durationfield_value)
        if internal_type == "BinaryField":
            converters.append(self.convert_binaryfield_value)
        if internal_type == "UUIDField":
            converters.append(self.convert_uuidfield_value)
        # JSONField: DuckDB returns JSON columns as Python strings; Django's
        # own JSONField.from_db_value (a field_converter that runs AFTER our
        # backend converters) calls json.loads() on the string.  Adding our
        # own json.loads call here would double-decode: string → dict → crash.
        return converters

    def convert_jsonfield_value(self, value, expression, connection):
        # Kept for reference but no longer registered in get_db_converters.
        if isinstance(value, str):
            import json
            return json.loads(value)
        return value

    def convert_durationfield_value(self, value, expression, connection):
        if value is not None:
            return datetime.timedelta(microseconds=value)
        return value

    def convert_binaryfield_value(self, value, expression, connection):
        if value is not None:
            return memoryview(bytes(value))
        return value

    def convert_uuidfield_value(self, value, expression, connection):
        if value is not None and not isinstance(value, uuid.UUID):
            return uuid.UUID(str(value))
        return value

    def convert_jsonfield_value(self, value, expression, connection):
        if isinstance(value, str):
            return json.loads(value)
        return value

    # ------------------------------------------------------------------ #
    # INSERT helpers                                                       #
    # ------------------------------------------------------------------ #

    def pk_default_value(self):
        return "DEFAULT"

    def return_insert_columns(self, fields):
        if not fields:
            return "", ()
        columns = ", ".join(
            "%s.%s"
            % (
                self.quote_name(field.model._meta.db_table),
                self.quote_name(field.column),
            )
            for field in fields
        )
        return "RETURNING %s" % columns, ()

    def on_conflict_suffix_sql(self, fields, on_conflict, update_fields, unique_fields):
        if on_conflict == OnConflict.IGNORE:
            return "ON CONFLICT DO NOTHING"
        if on_conflict == OnConflict.UPDATE:
            return "ON CONFLICT (%s) DO UPDATE SET %s" % (
                ", ".join(map(self.quote_name, unique_fields)),
                ", ".join(
                    "%s = EXCLUDED.%s" % (self.quote_name(f), self.quote_name(f))
                    for f in update_fields
                ),
            )
        return super().on_conflict_suffix_sql(
            fields, on_conflict, update_fields, unique_fields
        )

    # ------------------------------------------------------------------ #
    # Flush / sequence reset                                              #
    # ------------------------------------------------------------------ #

    def sql_flush(self, style, tables, *, reset_sequences=False, allow_cascade=False):
        if not tables:
            return []
        sql = [
            "%s %s;"
            % (
                style.SQL_KEYWORD("DELETE FROM"),
                style.SQL_FIELD(self.quote_name(table)),
            )
            for table in tables
        ]
        if reset_sequences:
            sql.extend(self._sequence_reset_sql(style, tables))
        return sql

    def _sequence_reset_sql(self, style, tables):
        """Return SQL to reset all sequences for the given tables."""
        sql = []
        with self.connection.cursor() as cursor:
            for table in tables:
                cursor.execute(
                    "SELECT sequence_name FROM duckdb_sequences() "
                    "WHERE sequence_name LIKE %s",
                    ["%s_%%" % table],
                )
                for (seq_name,) in cursor.fetchall():
                    sql.append(
                        "%s %s;"
                        % (
                            style.SQL_KEYWORD("DROP SEQUENCE IF EXISTS"),
                            style.SQL_FIELD(self.quote_name(seq_name)),
                        )
                    )
                    sql.append(
                        "%s %s;"
                        % (
                            style.SQL_KEYWORD("CREATE SEQUENCE"),
                            style.SQL_FIELD(self.quote_name(seq_name)),
                        )
                    )
        return sql

    def sequence_reset_by_name_sql(self, style, sequences):
        sql = []
        for seq in sequences:
            seq_name = "%s_%s_seq" % (seq["table"], seq["column"])
            sql.append(
                "%s %s; %s %s;"
                % (
                    style.SQL_KEYWORD("DROP SEQUENCE IF EXISTS"),
                    style.SQL_FIELD(self.quote_name(seq_name)),
                    style.SQL_KEYWORD("CREATE SEQUENCE"),
                    style.SQL_FIELD(self.quote_name(seq_name)),
                )
            )
        return sql

    def sequence_reset_sql(self, style, model_list):
        sql = []
        for model in model_list:
            for field in model._meta.local_fields:
                if field.get_internal_type() in (
                    "AutoField",
                    "BigAutoField",
                    "SmallAutoField",
                ):
                    seq_name = "%s_%s_seq" % (model._meta.db_table, field.column)
                    sql.append(
                        "DROP SEQUENCE IF EXISTS %s; CREATE SEQUENCE %s;"
                        % (
                            self.quote_name(seq_name),
                            self.quote_name(seq_name),
                        )
                    )
        return sql

    # ------------------------------------------------------------------ #
    # Last insert id (fallback; normally RETURNING is used instead)       #
    # ------------------------------------------------------------------ #

    def last_insert_id(self, cursor, table_name, pk_name):
        # DuckDB has no lastrowid; this is a fallback that should rarely be
        # reached because can_return_columns_from_insert=True makes Django use
        # RETURNING instead.
        seq_name = "%s_%s_seq" % (table_name, pk_name)
        cursor.execute("SELECT currval(%s)", [seq_name])
        return cursor.fetchone()[0]

    # ------------------------------------------------------------------ #
    # Misc                                                                 #
    # ------------------------------------------------------------------ #

    def last_executed_query(self, cursor, sql, params):
        """Return the SQL with params substituted inline (for logging/debugging).

        The ``sql`` argument uses Django's %s placeholders (not DuckDB's ?).
        We replace each %s with the formatted value of the matching parameter.
        %% (escaped percent) is preserved as a literal %.
        """
        if not params:
            return sql
        import re

        params_iter = iter(params if hasattr(params, "__iter__") else [params])

        def replace_placeholder(m):
            if m.group() == "%%":
                return "%"
            try:
                val = next(params_iter)
            except StopIteration:
                return "%s"
            if val is None:
                return "NULL"
            if isinstance(val, bool):
                return "TRUE" if val else "FALSE"
            if isinstance(val, (int, float)):
                return str(val)
            return "'%s'" % str(val).replace("'", "''")

        return re.sub(r"%%|%s", replace_placeholder, sql)

    # ------------------------------------------------------------------ #
    # DISTINCT ON                                                          #
    # ------------------------------------------------------------------ #

    def distinct_sql(self, fields, params):
        if fields:
            params = [param for param_list in params for param in param_list]
            return ["DISTINCT ON (%s)" % ", ".join(fields)], params
        return ["DISTINCT"], []

    def regex_lookup(self, lookup_type):
        # Use regexp_matches() which performs partial/substring matching
        # (same semantics as PostgreSQL's ~ / ~* operators).
        # Both DuckDB's ~ and regexp_full_match() require a full string match,
        # but regexp_matches() correctly searches anywhere in the string.
        if lookup_type == "iregex":
            return "regexp_matches(%s, %s, 'i')"
        return "regexp_matches(%s, %s)"

    _STRING_FIELD_TYPES = frozenset(
        (
            "CharField",
            "TextField",
            "SlugField",
            "EmailField",
            "URLField",
            "FilePathField",
            "FileField",
            "IPAddressField",
            "GenericIPAddressField",
            "UUIDField",
        )
    )

    def lookup_cast(self, lookup_type, internal_type=None):
        # DuckDB requires VARCHAR on the left side of LIKE, ILIKE, and
        # regexp_matches(). Cast non-string fields automatically.
        string_lookups = (
            "regex",
            "iregex",
            "contains",
            "icontains",
            "startswith",
            "istartswith",
            "endswith",
            "iendswith",
            "iexact",
        )
        if lookup_type in string_lookups and internal_type not in self._STRING_FIELD_TYPES:
            return "CAST(%s AS VARCHAR)"
        return "%s"

    def bulk_batch_size(self, fields, objs):
        # DuckDB has no hard parameter limit.
        return len(objs)

    def max_name_length(self):
        return None  # DuckDB has no documented identifier length limit
