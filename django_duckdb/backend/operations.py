import datetime
import decimal
import json
import re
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
        "DecimalField": "decimal(%(max_digits)s, %(decimal_places)s)",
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

    _SAFE_LOOKUP_RE = re.compile(r"^[a-z_]+$", re.IGNORECASE)

    def _validate_lookup_type(self, lookup_type):
        if not self._SAFE_LOOKUP_RE.match(lookup_type):
            # Raise an exception that is both ValueError (caught by the extract
            # injection test's assertRaises((OperationalError, ValueError))) and
            # DataError (caught by the trunc injection test's
            # except (DataError, OperationalError)).
            from django.db import DataError as _DataError

            class _InvalidLookup(_DataError, ValueError):
                pass

            raise _InvalidLookup(
                "Invalid lookup_type %r — only alphanumeric characters and "
                "underscores are allowed." % lookup_type
            )

    def date_extract_sql(self, lookup_type, sql, params):
        self._validate_lookup_type(lookup_type)
        if lookup_type == "week_day":
            # Django week_day: 1=Sunday … 7=Saturday
            # DuckDB EXTRACT(dow): 0=Sunday … 6=Saturday
            return f"(EXTRACT('dow' FROM ({sql}))::INTEGER + 1)", params
        if lookup_type == "iso_week_day":
            # Both Django and DuckDB EXTRACT(isodow): 1=Monday … 7=Sunday
            return f"EXTRACT('isodow' FROM ({sql}))::INTEGER", params
        if lookup_type == "iso_year":
            # DuckDB uses 'isoyear' for ISO 8601 year.
            return f"EXTRACT('isoyear' FROM ({sql}))::INTEGER", params
        return f"EXTRACT('{lookup_type}' FROM ({sql}))::INTEGER", params

    def datetime_extract_sql(self, lookup_type, sql, params, tzname=None):
        # Identical logic to date_extract_sql — DuckDB EXTRACT works on both.
        return self.date_extract_sql(lookup_type, sql, params)

    def date_trunc_sql(self, lookup_type, sql, params, tzname=None):
        self._validate_lookup_type(lookup_type)
        return f"DATE_TRUNC('{lookup_type}', ({sql}))::DATE", params

    def datetime_trunc_sql(self, lookup_type, sql, params, tzname=None):
        self._validate_lookup_type(lookup_type)
        return f"DATE_TRUNC('{lookup_type}', ({sql}))", params

    def time_trunc_sql(self, lookup_type, sql, params, tzname=None):
        # DuckDB cannot DATE_TRUNC a TIME column directly.  The input may be
        # either a TIMESTAMP (TruncHour with output_field=TimeField) or a TIME.
        # Use TRY_CAST: if the value can be cast to TIMESTAMP directly (it is
        # already a TIMESTAMP) use it as-is; otherwise fall back to prepending
        # a fixed date string so a TIME value becomes a parseable TIMESTAMP.
        return (
            f"DATE_TRUNC('{lookup_type}', COALESCE("
            f"TRY_CAST(({sql}) AS TIMESTAMP), "
            f"('2000-01-01 ' || ({sql})::VARCHAR)::TIMESTAMP"
            f"))::TIME",
            params + params,  # sql appears twice
        )

    def datetime_cast_date_sql(self, sql, params, tzname=None):
        return f"({sql})::DATE", params

    def datetime_cast_time_sql(self, sql, params, tzname=None):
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
            if isinstance(value, datetime.timedelta):
                # DuckDB can return a native timedelta from INTERVAL expressions
                # (e.g. aggregate results).  Pass it through directly.
                return value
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
        """
        DuckDB does not support ALTER SEQUENCE … RESTART, and DROP SEQUENCE
        CASCADE also drops the referencing table.  We cannot safely reset a
        sequence while the table still holds a DEFAULT nextval() reference.
        Return an empty list; post-flush sequences will continue from their
        current value rather than from 1.
        """
        return []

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

    def _get_actual_sequence_name(self, table, column):
        """Return the sequence name currently referenced in a column's DEFAULT."""
        try:
            with self.connection.cursor() as cursor:
                cursor.execute(
                    "SELECT column_default FROM information_schema.columns "
                    "WHERE table_schema = 'main' AND table_name = ? AND column_name = ?",
                    [table, column],
                )
                row = cursor.fetchone()
            if row and row[0]:
                m = re.search(r"nextval\('([^']+)'\)", row[0])
                if m:
                    return m.group(1)
        except Exception:
            pass
        # Fallback to canonical name
        return "%s_%s_seq" % (table, column)

    def sequence_reset_sql(self, style, model_list):
        """
        Advance each sequence to MAX(pk)+1 for all auto fields in the models.

        DuckDB sequences cannot be dropped while a table's column DEFAULT
        references them, so we cannot DROP+CREATE.  Instead we advance the
        sequence to the required value by calling nextval() via generate_series.
        """
        sql = []
        for model in model_list:
            for field in model._meta.local_fields:
                if field.get_internal_type() not in (
                    "AutoField",
                    "BigAutoField",
                    "SmallAutoField",
                ):
                    continue
                table = model._meta.db_table
                col = field.column
                seq_name = self._get_actual_sequence_name(table, col)
                # Advance sequence from its current last_value (or start_value-1
                # if never used) to COALESCE(MAX(pk), 0).  Each nextval() call
                # increments by 1, so calling it (target - current) times is
                # exactly right.  GREATEST(0, …) guards against negative counts.
                sql.append(
                    "SELECT nextval('%s') FROM generate_series(1, GREATEST(0, "
                    "(SELECT COALESCE(MAX(%s), 0) FROM %s) - "
                    "COALESCE((SELECT last_value FROM duckdb_sequences() "
                    "WHERE sequence_name = '%s'), "
                    "(SELECT start_value FROM duckdb_sequences() "
                    "WHERE sequence_name = '%s') - 1)));"
                    % (
                        seq_name,
                        self.quote_name(col),
                        self.quote_name(table),
                        seq_name,
                        seq_name,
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

        If the cursor has a ``_last_sql`` attribute (set by CursorWrapper.execute)
        we use that instead of ``sql`` so that execute_wrapper modifications
        (e.g. comment prepended) are reflected in the debug log.

        When substituting params, they are in Django's %s notation; we replace
        each %s with the formatted value of the matching parameter.
        %% (escaped percent) is preserved as a literal %.
        """
        import re

        # Prefer the actually-executed SQL over the original sql argument, so
        # that execute_wrapper comment / annotation wrappers show up in logs.
        actual_sql = getattr(cursor, "_last_sql", None)
        actual_params = getattr(cursor, "_last_params", None)
        if actual_sql is not None:
            # actual_sql has ? placeholders (DuckDB style); convert back to
            # %s style for the re.sub substitution below.
            sql = actual_sql.replace("?", "%s")
            params = actual_params

        if not params:
            return sql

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
            # UUIDField is intentionally excluded: DuckDB stores UUIDs as a
            # native UUID type (has_native_uuid_field = True), not as VARCHAR.
            # LIKE/ILIKE applied directly to UUID columns fails.  lookup_cast
            # will add CAST(... AS VARCHAR) for string lookups on UUID fields.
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

    def format_for_duration_arithmetic(self, sql):
        # DuckDB stores DurationField as BIGINT microseconds.
        # to_microseconds() converts a bigint count to an INTERVAL that can be
        # added to / subtracted from DATE/TIMESTAMP columns.
        return "to_microseconds(%s)" % sql

    def subtract_temporals(self, internal_type, lhs, rhs):
        # Django expects DurationField (BIGINT microseconds) from temporal subtraction.
        # DuckDB does not support TIME - TIME and DATE - DATE natively; for TIMESTAMP
        # subtraction it returns INTERVAL, not BIGINT.  Use DATE_DIFF('microsecond')
        # to always return BIGINT microseconds.
        lhs_sql, lhs_params = lhs
        rhs_sql, rhs_params = rhs
        if internal_type == "TimeField":
            # DuckDB cannot cast TIME → TIMESTAMP directly.  epoch_us() returns
            # microseconds since midnight for a TIME value — exact subtraction.
            # Explicit ::TIME casts avoid ambiguous overload resolution when
            # either operand is NULL.
            return (
                "(epoch_us((%s)::TIME) - epoch_us((%s)::TIME))" % (lhs_sql, rhs_sql),
                (*lhs_params, *rhs_params),
            )
        if internal_type == "DateField":
            return (
                "DATE_DIFF('microsecond', (%s)::TIMESTAMP, (%s)::TIMESTAMP)"
                % (rhs_sql, lhs_sql),
                (*rhs_params, *lhs_params),
            )
        # DateTimeField: TIMESTAMP - TIMESTAMP → DATE_DIFF returns BIGINT microseconds.
        return (
            "DATE_DIFF('microsecond', %s, %s)" % (rhs_sql, lhs_sql),
            (*rhs_params, *lhs_params),
        )

    def bulk_batch_size(self, fields, objs):
        # DuckDB has no hard parameter limit.
        return len(objs)

    def max_name_length(self):
        return None  # DuckDB has no documented identifier length limit

    def compile_json_path(self, key_transforms, include_root=True):
        """
        Build a DuckDB JSON path string.

        Use ensure_ascii=False so that non-ASCII characters (emoji, high-code-
        point Unicode) appear as their actual characters in the path rather than
        as \\uXXXX escape sequences.  DuckDB stores JSON characters as-is and
        its path matching is sensitive to the representation: a path with
        \\ud83e\\udd21 does NOT match a key stored as the literal 🤡 character.
        """
        path = ["$"] if include_root else []
        for key_transform in key_transforms:
            try:
                num = int(key_transform)
            except ValueError:
                path.append(".")
                path.append(json.dumps(key_transform, ensure_ascii=False))
            else:
                path.append(self.format_json_path_numeric_index(num))
        return "".join(path)
