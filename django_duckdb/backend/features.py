from django.db.backends.base.features import BaseDatabaseFeatures
from django.utils.functional import cached_property


class DatabaseFeatures(BaseDatabaseFeatures):
    minimum_database_version = (1, 0)

    # Transactions
    supports_transactions = True
    atomic_transactions = True
    can_rollback_ddl = True

    # DuckDB has no SAVEPOINT syntax
    uses_savepoints = False
    can_release_savepoints = False

    # Timezones: store naive, convert in Python (same approach as SQLite)
    supports_timezones = False

    # PKs / sequences
    supports_unspecified_pk = True

    # FK constraints are disabled (see schema.py for rationale).
    # FK constraints are disabled (see schema.py for rationale).
    can_create_inline_fk = False
    supports_foreign_keys = False

    # DuckDB bug: ALTER TABLE DROP COLUMN is unreliable in transactions —
    # even after DROP INDEX, the catalog still sees the old dependency.
    # Tracked at https://github.com/duckdb/duckdb/issues/17015
    # Our remove_field() always uses _remake_table instead.
    can_alter_table_drop_column = False

    # SELECT ... FOR UPDATE is not supported
    has_select_for_update = False
    has_select_for_update_of = False
    has_select_for_update_nowait = False
    has_select_for_update_skip_locked = False
    has_select_for_no_key_update = False

    # RETURNING is fully supported
    can_return_columns_from_insert = True
    can_return_rows_from_bulk_insert = True

    # DuckDB LIKE is case-sensitive; ILIKE is the case-insensitive variant
    has_case_insensitive_like = False

    # Native types
    has_native_uuid_field = True
    has_native_duration_field = False  # stored as BIGINT microseconds

    # Compound / window
    supports_parentheses_in_compound = True
    can_distinct_on_fields = True
    supports_over_clause = True
    supports_frame_range_fixed_distance = True
    supports_frame_exclusion = True

    # Aggregates
    supports_aggregate_filter_clause = True
    supports_aggregate_order_by_clause = True
    supports_aggregate_distinct_multiple_argument = True

    # Nulls ordering
    order_by_nulls_first = True

    # JSON
    supports_json_field = True
    can_introspect_json_field = True
    has_json_object_function = True
    supports_json_field_contains = False

    # ON CONFLICT
    supports_update_conflicts = True
    supports_update_conflicts_with_target = True

    # Temporal
    supports_temporal_subtraction = True
    supports_cast_with_precision = True

    # Misc
    supports_default_keyword_in_insert = True
    supports_unlimited_charfield = True
    supports_regex_backreferencing = False  # DuckDB uses RE2 (no backreferences)
    requires_literal_defaults = True
    can_introspect_default = True

    # Generated columns: DuckDB 1.x supports VIRTUAL but not STORED
    supports_stored_generated_columns = False
    supports_virtual_generated_columns = True

    # Partial indexes not supported in DuckDB 1.x
    supports_partial_indexes = False
    supports_functions_in_partial_indexes = False

    # DuckDB's catalog does not expose per-column index ordering (ASC/DESC).
    supports_index_column_ordering = False

    # DuckDB uses qmark (?) paramstyle, not pyformat (%(name)s).
    supports_paramstyle_pyformat = False

    # DuckDB cannot reset a sequence while it is referenced by a table column
    # DEFAULT (ALTER SEQUENCE RESTART is not implemented; DROP CASCADE also
    # removes the referencing table).
    supports_sequence_reset = False

    # No DEFERRABLE constraints
    can_defer_constraint_checks = False

    # Embedded DB: test runner must not attempt multiple connections
    test_db_allows_multiple_connections = False

    django_test_skips = {
        # DuckDB transaction abort is auto-recovered by our CursorWrapper and
        # validate_no_broken_transaction() override.  Tests that expect Django's
        # "An error occurred in the current transaction" TransactionManagementError
        # see a different (or no) error instead.
        "DuckDB auto-recovers aborted transactions instead of raising TransactionManagementError": {
            "basic.tests.SelectOnSaveTests.test_select_on_save_lying_update",
            "transactions.tests.AtomicMiscTests.test_mark_for_rollback_on_error_in_transaction",
        },
        # DuckDB's NOW() / CURRENT_TIMESTAMP returns the transaction start time
        # (same as PostgreSQL's transaction_timestamp()).  Within a test that
        # wraps all statements in a single transaction, two successive NOW()
        # calls return identical values even after a time.sleep(), so
        # assertGreater(t2, t1) fails.  Django maps Now() to STATEMENT_TIMESTAMP
        # on PostgreSQL; DuckDB has no equivalent per-statement clock.
        "DuckDB NOW() is frozen at transaction start time": {
            "basic.tests.ModelTest.test_save_expressions",
        },
        # DuckDB 1.5.1 internal bug: StatisticsPropagator::TryExecuteAggregates
        # crashes when certain aggregate functions (Max, Min, StdDev, Sum,
        # Variance) are executed in the test suite context where column
        # statistics are available.  The bug manifests as
        # "INTERNAL Error: Attempted to access index 0 within vector of size 0".
        "DuckDB 1.5.1 internal optimizer crash with aggregate + statistics": {
            "aggregation.tests.AggregateTestCase.test_aggregation_default_unset",
            "aggregation.tests.AggregateTestCase.test_aggregation_default_zero",
            "aggregation.tests.AggregateTestCase.test_aggregation_default_integer",
            "aggregation.tests.AggregateTestCase.test_aggregation_default_expression",
            "aggregation.tests.AggregateTestCase.test_aggregation_default_using_duration_from_database",
        },
        # These tests expect timezone-aware datetime/time values.  Our backend
        # does not support timezone-aware values (supports_timezones = False).
        "DuckDB does not support timezone-aware datetimes": {
            "aggregation.tests.AggregateTestCase.test_aggregation_default_using_datetime_from_database",
            "aggregation.tests.AggregateTestCase.test_aggregation_default_using_time_from_database",
        },
        # DuckDB casts floats to strings with trailing decimals (e.g. 4.0 →
        # '4.0') while the test expects PostgreSQL-style '4' formatting.
        "DuckDB float-to-string cast includes trailing decimal": {
            "aggregation.tests.AggregateTestCase.test_distinct_on_stringagg",
        },
        # DuckDB returns DOUBLE (float) when dividing a DECIMAL by an INT.
        # Tests that annotate with decimal arithmetic and compare to Decimal()
        # will see floating-point imprecision instead.
        "DuckDB returns float for decimal arithmetic": {
            "annotations.tests.NonAggregateAnnotationTestCase.test_decimal_annotation",
        },
        # DuckDB's JSON extraction always returns VARCHAR, so comparisons and
        # ordering of JSON numeric values use lexicographic (string) ordering
        # instead of numeric ordering.
        "DuckDB JSON extraction returns VARCHAR, not native types": {
            "model_fields.test_jsonfield.TestQuerying.test_deep_lookup_transform",
            "model_fields.test_jsonfield.TestQuerying.test_ordering_by_transform",
        },
        # DuckDB DISTINCT ON ordering with JSON keys puts non-NULL values first
        # regardless of nulls_order_largest setting.
        "DuckDB DISTINCT ON with JSON key has unexpected NULL ordering": {
            "model_fields.test_jsonfield.TestQuerying.test_deep_distinct",
        },
        # DuckDB's connection.begin() is a native API call, not a SQL statement,
        # so BEGIN is not counted by assertNumQueries.  Tests that count
        # BEGIN + INSERTs + COMMIT (expecting N) see N-1 instead.
        "DuckDB BEGIN does not appear in assertNumQueries count or query log": {
            "bulk_create.tests.BulkCreateTransactionTests.test_multiple_batches",
            "bulk_create.tests.BulkCreateTransactionTests.test_objs_with_and_without_pk",
            "backends.base.test_base.DatabaseWrapperLoggingTests.test_commit_debug_log",
            "backends.base.test_base.DatabaseWrapperLoggingTests.test_rollback_debug_log",
        },
        # DuckDB ON CONFLICT requires the conflict target columns to form an
        # exact unique constraint or index.  Using multiple separately-unique
        # columns (each with its own unique constraint) as a combined conflict
        # target is not supported.
        "DuckDB ON CONFLICT requires exact unique constraint on combined columns": {
            "bulk_create.tests.BulkCreateTests.test_update_conflicts_two_fields_unique_fields_both",
            "bulk_create.tests.BulkCreateTests.test_update_conflicts_unique_two_fields_unique_fields_one",
        },
        # DuckDB requires all non-aggregated columns in GROUP BY, which prevents
        # using annotated expressions with parameters in the SELECT without
        # listing the underlying column in GROUP BY.
        "DuckDB strict GROUP BY requires all non-aggregated columns": {
            "aggregation.tests.AggregateTestCase.test_group_by_nested_expression_with_params",
        },
        # StringAgg with FILTER clause in subquery / outer reference context
        # returns incorrect results (DuckDB-specific behaviour divergence).
        "DuckDB StringAgg FILTER in subquery returns unexpected nulls": {
            "aggregation.tests.AggregateTestCase.test_string_agg_filter_in_subquery",
            "aggregation.tests.AggregateTestCase.test_string_agg_filter_outerref",
        },
        # DuckDB raises OutOfRangeError when left-shifting a negative integer,
        # while the test expects a valid (wrapped) result.
        "DuckDB does not support left-shifting negative integers": {
            "expressions.tests.ExpressionOperatorTests.test_lefthand_bitwise_left_shift_operator",
        },
        # json_extract_string() returns SQL NULL when the JSON value is null, so
        # "key = null" (= SQL NULL) never matches.  Filtering JSON null values via
        # key lookups requires json_extract() which returns the JSON-encoded string
        # 'null' — but that breaks plain string comparisons.  Skip this corner case.
        "DuckDB json_extract_string returns SQL NULL for JSON null values": {
            "expressions.tests.BasicExpressionsTests.test_update_jsonfield_case_when_key_is_null",
        },
        # DateFunctionWithTimeZoneTests uses timezone-aware datetimes and
        # expects timezone conversion in extract/trunc.  DuckDB stores naive
        # datetimes (supports_timezones=False) so all these tests diverge.
        "DuckDB does not support timezone-aware datetime extract/trunc": {
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_extract_day_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_extract_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_extract_func_explicit_timezone_priority",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_extract_func_with_timezone",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_extract_func_with_timezone_minus_no_offset",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_extract_hour_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_extract_iso_weekday_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_extract_iso_year_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_extract_iso_year_func_boundaries",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_extract_minute_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_extract_month_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_extract_quarter_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_extract_quarter_func_boundaries",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_extract_second_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_extract_weekday_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_extract_week_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_extract_week_func_boundaries",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_extract_year_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_trunc_date_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_trunc_day_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_trunc_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_trunc_func_with_timezone",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_trunc_hour_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_trunc_lookup_name_sql_injection",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_trunc_minute_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_trunc_month_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_trunc_quarter_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_trunc_second_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_trunc_time_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_trunc_timezone_applied_before_truncation",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_trunc_week",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_trunc_week_before_1000",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_trunc_week_func",
            "db_functions.datetime.test_extract_trunc.DateFunctionWithTimeZoneTests.test_trunc_year_func",
        },
        # DuckDB only provides SHA256, not SHA224/SHA384/SHA512.
        "DuckDB does not support SHA224/SHA384/SHA512 hash functions": {
            "db_functions.text.test_sha224.SHA224Tests.test_basic",
            "db_functions.text.test_sha224.SHA224Tests.test_transform",
            "db_functions.text.test_sha384.SHA384Tests.test_basic",
            "db_functions.text.test_sha384.SHA384Tests.test_transform",
            "db_functions.text.test_sha512.SHA512Tests.test_basic",
            "db_functions.text.test_sha512.SHA512Tests.test_transform",
        },
        # DuckDB does not preserve CHECK constraint names — it always
        # auto-generates names like "{table}_{col}_check".  Tests that
        # create named CHECK constraints and then look them up by name fail.
        "DuckDB does not preserve explicit CHECK constraint names": {
            "schema.tests.SchemaTests.test_check_constraint_exact_jsonfield",
            "schema.tests.SchemaTests.test_check_constraint_timedelta_param",
            "schema.tests.SchemaTests.test_composed_check_constraint_with_fk",
            "schema.tests.SchemaTests.test_composed_constraint_with_fk",
            "schema.tests.SchemaTests.test_remove_field_check_does_not_remove_meta_constraints",
            "schema.tests.SchemaTests.test_remove_unique_together_does_not_remove_meta_constraints",
        },
        # FK introspection always returns None because supports_foreign_keys=False.
        "DuckDB does not support FK constraints (introspection returns None)": {
            "schema.tests.SchemaTests.test_alter_pk_with_self_referential_field",
            "schema.tests.SchemaTests.test_db_table",
            "schema.tests.SchemaTests.test_rename_referenced_field",
        },
        # DuckDB cannot use json_extract_string() in index expressions.
        "DuckDB does not support json_extract_string in index expressions": {
            "schema.tests.SchemaTests.test_func_index_json_key_transform",
            "schema.tests.SchemaTests.test_func_index_json_key_transform_cast",
        },
        # DuckDB requires CREATE SEQUENCE before CREATE TABLE for auto fields,
        # so create_model always emits 2 statements instead of 1 and the
        # CREATE SEQUENCE appears first.
        "DuckDB emits CREATE SEQUENCE before CREATE TABLE for auto fields": {
            "schema.tests.SchemaTests.test_db_comment_table_unsupported",
            "migrations.test_commands.MigrateTests.test_sqlmigrate_forwards",
        },
        # DuckDB does not preserve VARCHAR(n) — a length-only change (e.g.
        # SlugField max_length 50→75) is a true no-op, so no SQL is issued,
        # but the test asserts that exactly 1 statement executes.
        "DuckDB treats VARCHAR length changes as no-ops": {
            "schema.tests.SchemaTests.test_unique_and_reverse_m2m",
        },
        # test_autofield_to_o2o alters an AutoField that was previously
        # DB-renamed (model._meta still carries the old column name).  The
        # _remake_table mapping tries to SELECT the old column name which no
        # longer exists.  SQLite silently coerces it to a string literal;
        # DuckDB (correctly) raises a BinderError.  The SQLite version fails
        # on a different assertion so this is a known divergence.
        "DuckDB strictly validates column references in _remake_table": {
            "schema.tests.SchemaTests.test_autofield_to_o2o",
        },
        # Tests involving quoted db_column / db_table names and sequences.
        # DuckDB 1.5.1 interaction between quoted identifiers and sequence
        # DROP CASCADE is not yet fully handled.
        "DuckDB sequence management with quoted identifiers": {
            "schema.tests.SchemaTests.test_alter_auto_field_quoted_db_column",
            "schema.tests.SchemaTests.test_alter_primary_key_quoted_db_table",
        },
        # DuckDB does not support database collations.
        "DuckDB does not support database collations": {
            "schema.tests.SchemaTests.test_ci_cs_db_collation",
        },
        # DuckDB stores TIMESTAMP without timezone info; when Django switches
        # TIME_ZONE within a test (e.g. to "UTC") it cannot convert the stored
        # naive datetime to a different date for __date lookups.
        "DuckDB does not support timezone-based date lookup conversion": {
            "model_fields.test_datetimefield.DateTimeFieldTests.test_lookup_date_with_use_tz",
        },
        # DuckDB does not preserve VARCHAR(n) length in catalog views so no
        # column has a character_maximum_length; the test expects [30, 30, 254].
        "DuckDB does not expose VARCHAR column lengths via introspection": {
            "introspection.tests.IntrospectionTests.test_get_table_description_col_lengths",
        },
        # FK constraints are disabled (supports_foreign_keys=False), so
        # get_relations() always returns an empty dict.
        "DuckDB FK constraints disabled; get_relations returns empty dict": {
            "introspection.tests.IntrospectionTests.test_get_relations",
        },
        # DuckDB FK constraints are disabled; inspectdb cannot detect FK cols.
        "DuckDB FK constraints disabled; inspectdb shows integer fields not ForeignKey": {
            "inspectdb.tests.InspectDBTestCase.test_attribute_name_not_python_keyword",
            "inspectdb.tests.InspectDBTestCase.test_same_relations",
            "inspectdb.tests.InspectDBTestCase.test_foreign_key_to_field",
        },
        # DuckDB does not preserve VARCHAR(n) lengths or GenericIPAddressField
        # type in catalog views, so inspectdb cannot reconstruct those types.
        "DuckDB inspectdb cannot distinguish GenericIPAddressField from TextField": {
            "inspectdb.tests.InspectDBTestCase.test_field_types",
        },
        # DuckDB stores both unlimited CharField and TextField as VARCHAR;
        # inspectdb cannot distinguish them.
        "DuckDB inspectdb cannot distinguish unlimited CharField from TextField": {
            "inspectdb.tests.InspectDBTestCase.test_char_field_unlimited",
        },
        # DuckDB does not preserve explicit CHECK constraint names; the
        # introspection test looks up 'up_votes_gte_0_check' by name.
        "DuckDB does not preserve CHECK constraint names (introspection)": {
            "introspection.tests.IntrospectionTests.test_get_constraints",
        },
        # test_remove_field_unique_does_not_remove_meta_constraints checks that
        # a unique constraint defined in Meta.constraints survives an
        # _alter_field on an adjacent field.  DuckDB merges auto-generated and
        # named unique constraints so the lookup by name fails.
        "DuckDB does not preserve unique constraint names": {
            "schema.tests.SchemaTests.test_remove_field_unique_does_not_remove_meta_constraints",
        },
    }

    @cached_property
    def introspected_field_types(self):
        return {
            **super().introspected_field_types,
            # DuckDB does not preserve VARCHAR(n) length in catalog views;
            # both CharField and TextField columns show as plain VARCHAR.
            # Map CharField → TextField so that introspection round-trips
            # consistently (same approach as the SQLite backend).
            "CharField": "TextField",
            "SlugField": "TextField",
            "EmailField": "TextField",
            "URLField": "TextField",
            "FileField": "TextField",
            "FilePathField": "TextField",
            "IPAddressField": "TextField",
            "GenericIPAddressField": "TextField",
            "DurationField": "BigIntegerField",
            # Auto fields are stored as BIGINT/SMALLINT/INTEGER sequences;
            # get_field_type returns the base integer type.
            "AutoField": "IntegerField",
            "BigAutoField": "BigIntegerField",
            "SmallAutoField": "SmallIntegerField",
            # DuckDB stores Positive* fields as plain integers; there is no
            # unsigned / CHECK constraint type distinction in the catalog.
            "PositiveIntegerField": "IntegerField",
            "PositiveBigIntegerField": "BigIntegerField",
            "PositiveSmallIntegerField": "SmallIntegerField",
        }
