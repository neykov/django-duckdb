import datetime
import json
import re
import uuid

from django.conf import settings
from django.db import DataError
from django.db.backends.base.operations import BaseDatabaseOperations
from django.db.models.constants import OnConflict
from django.utils import timezone


class _InvalidLookup(DataError, ValueError):
    """Raised for SQL-injection-unsafe lookup_type values."""
    pass


class DatabaseOperations(BaseDatabaseOperations):
    compiler_module = "django_duckdb.backend.compiler"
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

    _SAFE_LOOKUP_RE = re.compile(r"^[a-z_]+$")

    def _validate_lookup_type(self, lookup_type):
        if not self._SAFE_LOOKUP_RE.match(lookup_type):
            raise _InvalidLookup(
                "Invalid lookup_type %r — only lowercase letters and "
                "underscores are allowed." % lookup_type
            )

    def _prepare_duckdb_tzname(self, tzname):
        """
        Translate Django's internal timezone name to a form DuckDB accepts.

        Django uses three representations depending on the timezone object type:
          - Named IANA string   'America/New_York' → pass through unchanged
          - Etc/GMT delta       'Etc/GMT+10' → _get_timezone_name returns '-10'
          - datetime.timezone   timedelta(hours=5) → returns 'UTC+05:00'

        DuckDB's AT TIME ZONE accepts IANA names and Etc/GMT±N (integer hours
        only). Sub-hour fixed offsets (e.g. UTC+05:30) fall back to an INTERVAL
        expression in minutes, which avoids the unsupported format.

        Returns (mode, value):
          mode='atz'      → emit: sql AT TIME ZONE 'value'
          mode='interval' → emit: sql + INTERVAL 'value minutes'
                            (value is a signed integer string of total minutes)
        """
        from django.db.backends.utils import split_tzname_delta

        tz, sign, offset = split_tzname_delta(tzname)
        if not offset:
            # Plain IANA name — DuckDB supports it directly via ICU.
            return ("atz", tzname)

        # Parse hours and minutes from the offset string (e.g. '10:00', '04:43').
        parts = offset.split(":")
        hours = int(parts[0])
        mins = int(parts[1]) if len(parts) > 1 else 0

        if mins == 0:
            # Integer-hour offset → convert to Etc/GMT format with POSIX sign
            # reversal (Etc/GMT+N = UTC-N, Etc/GMT-N = UTC+N).
            # Django sign '+' = UTC ahead = Etc/GMT-N in POSIX.
            # Django sign '-' = UTC behind = Etc/GMT+N in POSIX.
            posix_sign = "-" if sign == "+" else "+"
            return ("atz", f"Etc/GMT{posix_sign}{hours}")

        # Sub-hour offset: use INTERVAL arithmetic (DuckDB has no Etc/GMT±H:M).
        total_mins = hours * 60 + mins
        if sign == "-":
            total_mins = -total_mins
        return ("interval", str(total_mins))

    def _shift_to_tz_sql(self, sql, tzname):
        """
        Wrap *sql* (a UTC-naive TIMESTAMP) to produce naive local time in
        *tzname*.  Returns *sql* unchanged when *tzname* is falsy or USE_TZ
        is False.

        For named IANA zones (America/New_York, Etc/GMT+10 …) uses DuckDB's
        AT TIME ZONE via the bundled ICU extension.  For sub-hour fixed offsets
        (datetime.timezone objects) uses INTERVAL arithmetic instead, since
        DuckDB's AT TIME ZONE does not accept UTC+HH:MM style strings.
        """
        if not tzname or not settings.USE_TZ:
            return sql
        mode, val = self._prepare_duckdb_tzname(tzname)
        if mode == "atz":
            safe_val = val.replace("'", "''")
            return f"(({sql}) AT TIME ZONE 'UTC' AT TIME ZONE '{safe_val}')"
        else:
            total_mins = int(val)
            return f"(({sql}) + INTERVAL '{total_mins} minutes')"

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
        # Shift from UTC to the target timezone before extracting so that, for
        # example, ExtractHour(..., tzinfo=ZoneInfo('America/New_York')) returns
        # the hour in New York local time rather than in UTC.
        sql = self._shift_to_tz_sql(sql, tzname)
        return self.date_extract_sql(lookup_type, sql, params)

    def date_trunc_sql(self, lookup_type, sql, params, tzname=None):
        self._validate_lookup_type(lookup_type)
        if tzname and settings.USE_TZ:
            # When a TIMESTAMP input is truncated to a DateField with an explicit
            # timezone, shift to local time first so the resulting date reflects
            # the local calendar date rather than the UTC calendar date.
            sql = self._shift_to_tz_sql(sql, tzname)
        return f"DATE_TRUNC('{lookup_type}', ({sql}))::DATE", params

    def datetime_trunc_sql(self, lookup_type, sql, params, tzname=None):
        self._validate_lookup_type(lookup_type)
        if tzname and settings.USE_TZ:
            # Truncation must happen in local time so that, e.g., TruncDay in
            # America/New_York yields midnight New York time, not UTC midnight.
            #
            # We shift the UTC-naive value to the target local time, truncate
            # there, and return the naive local result.  We do NOT shift back to
            # UTC because Django's TruncBase.convert_value (a field_converter
            # that runs after our backend converters) strips the UTC marker our
            # convert_datetimefield_value adds and then re-attaches the correct
            # local timezone.  This is the same pattern as the PostgreSQL backend.
            local_sql = self._shift_to_tz_sql(sql, tzname)
            return f"DATE_TRUNC('{lookup_type}', {local_sql})", params
        return f"DATE_TRUNC('{lookup_type}', ({sql}))", params

    def time_trunc_sql(self, lookup_type, sql, params, tzname=None):
        if tzname and settings.USE_TZ:
            # When truncating a TIMESTAMP input to a TimeField with an explicit
            # timezone, shift to local time first so the result reflects the
            # local time of day rather than the UTC time of day.
            # After the shift the value is always a naive TIMESTAMP, so the
            # COALESCE / TRY_CAST fallback for bare TIME columns is not needed.
            local_sql = self._shift_to_tz_sql(sql, tzname)
            return f"DATE_TRUNC('{lookup_type}', ({local_sql}))::TIME", params

        # No timezone: the input may be either a TIMESTAMP or a bare TIME.
        # DuckDB cannot DATE_TRUNC a TIME column directly.  Use TRY_CAST: if
        # the value is already a TIMESTAMP use it as-is; otherwise pin it to a
        # fixed date via ``DATE + TIME`` so a TIME value becomes a TIMESTAMP.
        return (
            f"DATE_TRUNC('{lookup_type}', COALESCE("
            f"TRY_CAST(({sql}) AS TIMESTAMP), "
            f"DATE '2000-01-01' + ({sql})::TIME"
            f"))::TIME",
            params + params,  # sql appears twice
        )

    def datetime_cast_date_sql(self, sql, params, tzname=None):
        # For __date lookups, shift to the target timezone before casting so
        # that a UTC timestamp at 2024-01-16 03:00 correctly maps to the local
        # date 2024-01-15 in timezones behind UTC.
        sql = self._shift_to_tz_sql(sql, tzname)
        return f"({sql})::DATE", params

    def datetime_cast_time_sql(self, sql, params, tzname=None):
        # Same timezone shift for __time lookups.
        sql = self._shift_to_tz_sql(sql, tzname)
        return f"({sql})::TIME", params

    # ------------------------------------------------------------------ #
    # Expression combiners                                                 #
    # ------------------------------------------------------------------ #

    def combine_expression(self, connector, sub_expressions):
        if connector == "#":
            # PostgreSQL-style bitwise XOR; DuckDB uses xor()
            return "xor(%s)" % ", ".join(sub_expressions)
        return super().combine_expression(connector, sub_expressions)

    # ------------------------------------------------------------------ #
    # Value adapters                                                       #
    # ------------------------------------------------------------------ #

    def adapt_datetimefield_value(self, value):
        if value is None:
            return None
        if timezone.is_aware(value):
            if settings.USE_TZ:
                # Normalise to UTC before stripping the timezone so that the
                # stored value is always a UTC-naive TIMESTAMP, matching every
                # other Django backend that supports USE_TZ=True.  Previously
                # this used connection.timezone (the project TIME_ZONE) which
                # caused stored values to drift by the project offset and made
                # timezone-shifted queries produce wrong results.
                value = timezone.make_naive(value, datetime.timezone.utc)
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
        if internal_type == "DateTimeField":
            # Always register the datetime converter.  Two reasons:
            # 1. USE_TZ=True: DuckDB stores TIMESTAMP as UTC-naive; attach UTC on
            #    read-back so Django receives timezone-aware datetimes.
            # 2. USE_TZ=False: DuckDB sometimes promotes a column to TIMESTAMPTZ
            #    when COALESCE-d with CURRENT_TIMESTAMP (which is TIMESTAMPTZ).
            #    The resulting Python datetime gains tzinfo even though the
            #    application expects naive datetimes.  Strip it.
            converters.append(self.convert_datetimefield_value)
        if internal_type == "BinaryField":
            converters.append(self.convert_binaryfield_value)
        if internal_type == "UUIDField":
            converters.append(self.convert_uuidfield_value)
        # JSONField: DuckDB returns JSON columns as Python strings; Django's
        # own JSONField.from_db_value (a field_converter that runs AFTER our
        # backend converters) calls json.loads() on the string.  Adding our
        # own json.loads call here would double-decode: string → dict → crash.
        return converters

    def convert_datetimefield_value(self, value, expression, connection):
        if value is None or not isinstance(value, datetime.datetime):
            return value
        if settings.USE_TZ:
            # Ensure the value is UTC-aware (DuckDB stores as UTC-naive).
            if not timezone.is_aware(value):
                value = timezone.make_aware(value, datetime.timezone.utc)
        else:
            # DuckDB may promote TIMESTAMP to TIMESTAMPTZ when COALESCE-d with
            # CURRENT_TIMESTAMP (which is TIMESTAMPTZ), producing tz-aware values
            # even in USE_TZ=False mode.  Strip the spurious tzinfo while keeping
            # the wall-clock digits (replace, not make_naive which shifts to UTC).
            if timezone.is_aware(value):
                value = value.replace(tzinfo=None)
        return value

    def convert_binaryfield_value(self, value, expression, connection):
        if value is not None:
            return memoryview(bytes(value))
        return value

    def convert_uuidfield_value(self, value, expression, connection):
        if value is not None and not isinstance(value, uuid.UUID):
            return uuid.UUID(str(value))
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

    def _sequence_start_sql(self, seq_name):
        """SQL expression yielding the declared START value of *seq_name*."""
        return (
            "(SELECT start_value FROM duckdb_sequences() "
            "WHERE database_name = current_database() "
            "AND sequence_name = '%s')" % seq_name.replace("'", "''")
        )

    def _setval_sql(self, seq_name, value_sql):
        """
        SQL that makes the next nextval() on *seq_name* return *value_sql*.

        ``setval()`` was added in DuckDB 2.0; callers must check
        ``connection.supports_setval`` first.  The third argument (is_called)
        is false so the value is handed out as-is rather than incremented.
        """
        return "SELECT setval('%s', %s, false);" % (
            seq_name.replace("'", "''"),
            value_sql,
        )

    def _sequence_names_for_tables(self, tables):
        """
        Return the name of every sequence *tables* draw their column defaults
        from.

        Read out of the column defaults rather than derived from the table and
        column names: _remake_table() alternates between ``t_c_seq`` and
        ``t_c_seq_alt``, so the canonical name is not always the one in use.
        """
        tables = list(tables)
        if not tables:
            return []
        placeholders = ", ".join(["?"] * len(tables))
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT column_default FROM information_schema.columns "
                "WHERE table_catalog = current_database() "
                "AND table_schema = 'main' AND column_default IS NOT NULL "
                "AND table_name IN (%s)" % placeholders,
                tables,
            )
            defaults = [row[0] for row in cursor.fetchall()]
        names = []
        for default in defaults:
            match = re.search(r"nextval\('([^']+)'\)", default)
            if match:
                names.append(match.group(1))
        return names

    def _sequence_names_for_columns(self, sequences):
        """
        Return the sequence name behind each ``{"table", "column"}`` entry.

        Entries whose column has no sequence behind it (a UUID or natural
        primary key, or the ``column: None`` placeholder Django emits for m2m
        tables) contribute nothing.
        """
        names = []
        for seq in sequences:
            if not seq.get("column"):
                continue
            seq_name = self._sequence_name_for_column(seq["table"], seq["column"])
            if seq_name is not None:
                names.append(seq_name)
        return names

    def _sequence_reset_sql(self, style, tables):
        """
        Restart the sequences behind *tables*, which sql_flush() has just
        emptied, at their declared START value.

        Needs DuckDB 2.0's setval(): on 1.x a sequence cannot be rewound while
        a table column still references it through DEFAULT nextval(), so
        post-flush primary keys keep counting from the current value.
        """
        if not self.connection.supports_setval:
            return []
        return [
            self._setval_sql(seq_name, self._sequence_start_sql(seq_name))
            for seq_name in self._sequence_names_for_tables(tables)
        ]

    def sequence_reset_by_name_sql(self, style, sequences):
        """
        Restart the named sequences at their declared START value.

        Django calls this from TransactionTestCase.reset_sequences, guarded by
        supports_sequence_reset — so only the setval() branch runs in practice.
        The DROP + CREATE fallback is kept for a caller that ignores the flag;
        it only works for a sequence no table column still references.
        """
        if self.connection.supports_setval:
            return [
                self._setval_sql(seq_name, self._sequence_start_sql(seq_name))
                for seq_name in self._sequence_names_for_columns(sequences)
            ]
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

    def _sequence_name_for_column(self, table, column):
        """
        Return the sequence name in a column's ``DEFAULT nextval('…')``,
        or None if the column has no nextval default (or the lookup fails).
        Shared by ``sequence_reset_sql`` and the schema editor.
        """
        try:
            with self.connection.cursor() as cursor:
                cursor.execute(
                    "SELECT column_default FROM information_schema.columns "
                    "WHERE table_catalog = current_database() "
                    "AND table_schema = 'main' AND table_name = ? AND column_name = ?",
                    [table, column],
                )
                row = cursor.fetchone()
        except Exception:
            return None
        if row and row[0]:
            m = re.search(r"nextval\('([^']+)'\)", row[0])
            if m:
                return m.group(1)
        return None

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
                seq_name = self._sequence_name_for_column(table, col) or (
                    "%s_%s_seq" % (table, col)
                )
                if self.connection.supports_setval:
                    # DuckDB 2.0: hand the sequence the next free value
                    # directly.  GREATEST() keeps an empty table (MAX is NULL)
                    # and a table whose ids all sit below the sequence START
                    # from rewinding it below its declared start.
                    sql.append(
                        self._setval_sql(
                            seq_name,
                            "GREATEST(COALESCE((SELECT MAX(%s) FROM %s), 0) + 1, %s)"
                            % (
                                self.quote_name(col),
                                self.quote_name(table),
                                self._sequence_start_sql(seq_name),
                            ),
                        )
                    )
                    continue
                # Advance sequence from its current last_value (or start_value-1
                # if never used) to COALESCE(MAX(pk), 0).  Each nextval() call
                # increments by 1, so calling it (target - current) times is
                # exactly right.  GREATEST(0, …) guards against negative counts.
                quoted_seq = seq_name.replace("'", "''")
                sql.append(
                    "SELECT nextval('%s') FROM generate_series(1, GREATEST(0, "
                    "(SELECT COALESCE(MAX(%s), 0) FROM %s) - "
                    "COALESCE((SELECT last_value FROM duckdb_sequences() "
                    "WHERE database_name = current_database() "
                    "AND sequence_name = '%s'), "
                    "(SELECT start_value FROM duckdb_sequences() "
                    "WHERE database_name = current_database() "
                    "AND sequence_name = '%s') - 1)));"
                    % (
                        quoted_seq,
                        self.quote_name(col),
                        self.quote_name(table),
                        quoted_seq,
                        quoted_seq,
                    )
                )
        return sql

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
        # Prefer the actually-executed SQL over the original sql argument, so
        # that execute_wrapper comment / annotation wrappers show up in logs.
        actual_sql = getattr(cursor, "_last_sql", None)
        actual_params = getattr(cursor, "_last_params", None)
        if actual_sql is not None and actual_params is None:
            # Executed without params — including inlined ones — so the SQL
            # is complete as-is, and any '?' in it is literal text.
            return actual_sql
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

    def subtract_temporals(self, internal_type, lhs, rhs):
        lhs_sql, lhs_params = lhs
        rhs_sql, rhs_params = rhs
        if internal_type == "TimeField":
            # DuckDB does not support TIME - TIME.  Cast to TIMESTAMP via a
            # fixed date so standard TIMESTAMP subtraction returns INTERVAL.
            return (
                "((DATE '2000-01-01' + (%s)::TIME) - (DATE '2000-01-01' + (%s)::TIME))"
                % (lhs_sql, rhs_sql),
                (*lhs_params, *rhs_params),
            )
        if internal_type == "DateField":
            # DATE - DATE returns INTEGER (days) in DuckDB, not INTERVAL.
            # Cast to TIMESTAMP so subtraction returns a native INTERVAL.
            return (
                "((%s)::TIMESTAMP - (%s)::TIMESTAMP)" % (lhs_sql, rhs_sql),
                (*lhs_params, *rhs_params),
            )
        # DateTimeField: TIMESTAMP - TIMESTAMP returns INTERVAL natively.
        return super().subtract_temporals(internal_type, lhs, rhs)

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
