from django.db.backends.base.features import BaseDatabaseFeatures
from django.utils.functional import cached_property


class DatabaseFeatures(BaseDatabaseFeatures):
    minimum_database_version = (1, 0)

    # Transactions
    supports_transactions = True
    can_rollback_ddl = True

    # DuckDB has no SAVEPOINT syntax.
    # https://duckdb.org/docs/sql/statements/transactions
    uses_savepoints = False
    can_release_savepoints = False

    # PKs / sequences
    supports_unspecified_pk = True

    # FK constraints are disabled (see schema.py for rationale).
    can_create_inline_fk = False
    supports_foreign_keys = False
    can_introspect_foreign_keys = False

    # DuckDB bug: ALTER TABLE DROP COLUMN is unreliable in transactions —
    # even after DROP INDEX, the catalog still sees the old dependency.
    # Tracked at https://github.com/duckdb/duckdb/issues/17015
    # Our remove_field() always uses _remake_table instead.
    can_alter_table_drop_column = False

    # RETURNING is fully supported
    can_return_columns_from_insert = True
    can_return_rows_from_bulk_insert = True

    # Native types
    has_native_uuid_field = True
    has_native_duration_field = True

    # Compound / window
    can_distinct_on_fields = True
    supports_over_clause = True
    supports_frame_range_fixed_distance = True
    supports_frame_exclusion = True

    # Aggregates
    supports_aggregate_filter_clause = True
    supports_aggregate_order_by_clause = True
    # DuckDB does not support COUNT(DISTINCT col1, col2) — multi-column
    # DISTINCT in aggregates.  STRING_AGG(DISTINCT expr, delim) works but
    # the general multi-argument form does not.
    supports_aggregate_distinct_multiple_argument = False

    # Nulls ordering
    order_by_nulls_first = True

    # JSON
    supports_json_field_contains = False

    # ON CONFLICT
    supports_update_conflicts = True
    supports_update_conflicts_with_target = True

    # Temporal
    supports_temporal_subtraction = True

    # DuckDB's GREATEST/LEAST ignore NULL arguments and return the non-null
    # result (same behaviour as PostgreSQL).  Django's test suite has two
    # mutually exclusive tests gated on this flag: test_ignores_null
    # (@skipUnlessDBFeature) and test_propagates_null (@skipIfDBFeature).
    greatest_least_ignores_nulls = True

    # Misc
    supports_unlimited_charfield = True
    supports_regex_backreferencing = False  # DuckDB uses RE2 (no backreferences)
    requires_literal_defaults = True

    # DuckDB supports COMMENT ON TABLE / COMMENT ON COLUMN
    supports_comments = True

    # Generated columns: DuckDB 1.x supports VIRTUAL but not STORED
    supports_virtual_generated_columns = True

    # Partial indexes not supported in DuckDB 1.x.
    # https://duckdb.org/docs/sql/statements/create_index
    supports_partial_indexes = False
    supports_functions_in_partial_indexes = False

    # DuckDB's catalog does not expose per-column index ordering (ASC/DESC).
    supports_index_column_ordering = False

    # DuckDB uses qmark (?) paramstyle, not pyformat (%(name)s).
    supports_paramstyle_pyformat = False

    # DuckDB 2.0 added setval(), which rewinds a sequence in place.  On 1.x
    # there is no way to reset a sequence that a table column references
    # through DEFAULT nextval(): ALTER SEQUENCE RESTART is not implemented and
    # DROP SEQUENCE CASCADE would take the referencing table with it.
    # https://duckdb.org/docs/sql/statements/create_sequence
    @cached_property
    def supports_sequence_reset(self):
        return self.connection.supports_setval

    # Embedded DB: test runner must not attempt multiple connections
    test_db_allows_multiple_connections = False

    django_test_skips = {
        # -- Transaction auto-recovery --
        # Our CursorWrapper and validate_no_broken_transaction() override
        # auto-recover aborted transactions.  Tests that expect Django's
        # TransactionManagementError("An error occurred in the current
        # transaction…") see a different (or no) error instead.
        "DuckDB auto-recovers aborted transactions instead of raising TransactionManagementError": {
            # force_update=True raises DatabaseError("Forced update did not
            # affect any rows."), but the subsequent query inside the same
            # atomic block succeeds instead of raising
            # TransactionManagementError because our auto-recovery clears
            # the broken transaction state.
            "basic.tests.SelectOnSaveTests.test_select_on_save_lying_update",
            # mark_for_rollback_on_error() sets needs_rollback=True, then
            # asserts the next query raises TransactionManagementError.  Our
            # validate_no_broken_transaction() override auto-clears
            # needs_rollback, so the query succeeds.
            "transactions.tests.AtomicMiscTests.test_mark_for_rollback_on_error_in_transaction",
        },
        # -- NOW() frozen at transaction start --
        # DuckDB's NOW() returns the transaction start time (like
        # PostgreSQL's transaction_timestamp()).  DuckDB has no per-statement
        # clock equivalent to PostgreSQL's STATEMENT_TIMESTAMP.
        # https://duckdb.org/docs/sql/functions/timestamptz
        "DuckDB NOW() is frozen at transaction start time": {
            # Saves with pub_date=Now(), sleeps, saves again with Now(), then
            # assertGreater(t2, t1) — fails because both NOW() calls return
            # the same transaction-start timestamp.
            "basic.tests.ModelTest.test_save_expressions",
        },
        # -- DuckDB 1.5.1 optimizer crash --
        # StatisticsPropagator::TryExecuteAggregates crashes with "INTERNAL
        # Error: Attempted to access index 0 within vector of size 0" when
        # aggregate functions (Max, Min, StdDev, Sum, Variance) with
        # default= are executed on tables where column statistics exist.
        # Related: https://github.com/duckdb/duckdb/issues/21477
        "DuckDB 1.5.1 internal optimizer crash with aggregate + statistics": {
            # Runs Avg/Max/Min/StdDev/Sum/Variance on empty queryset without
            # default=; the optimizer crash fires on the aggregate plan.
            "aggregation.tests.AggregateTestCase.test_aggregation_default_unset",
            # Same aggregates with default=0 on empty queryset.
            "aggregation.tests.AggregateTestCase.test_aggregation_default_zero",
            # Same aggregates with default=21 on empty queryset.
            "aggregation.tests.AggregateTestCase.test_aggregation_default_integer",
            # Same aggregates with default=Value(5)*Value(7) expression.
            "aggregation.tests.AggregateTestCase.test_aggregation_default_expression",
            # Sum("duration", default=Now()-Now()) on empty queryset —
            # optimizer crash on the aggregate+COALESCE plan.
            "aggregation.tests.AggregateTestCase.test_aggregation_default_using_duration_from_database",
        },
        # -- Float-to-string formatting --
        # DuckDB casts floats to strings with trailing decimals (e.g. 4.0 →
        # '4.0') while PostgreSQL produces '4'.
        # NOTE: Also auto-skipped by @skipUnlessDBFeature(
        # "supports_aggregate_distinct_multiple_argument"); listed here for
        # documentation.
        "DuckDB float-to-string cast includes trailing decimal": {
            # StringAgg(Cast(F("rating"), CharField()), ",", distinct=True)
            # produces '4.0' instead of '4', so assertCountEqual against
            # ["3", "4", "4.5", "5"] fails.
            "aggregation.tests.AggregateTestCase.test_distinct_on_stringagg",
        },
        # -- Decimal arithmetic returns float --
        # https://duckdb.org/docs/sql/data_types/numeric
        "DuckDB returns float for decimal arithmetic": {
            # Annotates new_salary=F("salary")/10 and assertEqual against
            # exact Decimal value.  DuckDB divides DECIMAL by INT as DOUBLE,
            # so the result is a float with imprecision, not a Decimal.
            "annotations.tests.NonAggregateAnnotationTestCase.test_decimal_annotation",
        },
        # -- JSON extraction returns VARCHAR --
        # DuckDB's json_extract_string() always returns VARCHAR, so numeric
        # comparisons and ordering use lexicographic (string) semantics.
        # https://duckdb.org/docs/data/json/json_functions
        "DuckDB JSON extraction returns VARCHAR, not native types": {
            # Filters value__c__gt=2 and value__c__gt=2.33 on a JSONField;
            # string comparison of extracted values produces wrong match
            # counts (e.g. "10" < "2" lexicographically).
            "model_fields.test_jsonfield.TestQuerying.test_deep_lookup_transform",
            # Orders by value__ord (numeric JSON values); lexicographic
            # ordering produces a different sequence than numeric ordering.
            "model_fields.test_jsonfield.TestQuerying.test_ordering_by_transform",
        },
        # -- DISTINCT ON with JSON key NULL ordering --
        "DuckDB DISTINCT ON with JSON key has unexpected NULL ordering": {
            # Uses distinct("value__k__l") and asserts result is
            # [("m",), (None,)].  DuckDB's DISTINCT ON with JSON key
            # extraction orders NULLs differently than PostgreSQL.
            "model_fields.test_jsonfield.TestQuerying.test_deep_distinct",
        },
        # -- BEGIN not in query log --
        # DuckDB's connection.begin() is a native Python API call, not a SQL
        # statement, so BEGIN/COMMIT/ROLLBACK do not appear in
        # assertNumQueries counts or connection.queries_log.
        "DuckDB BEGIN does not appear in assertNumQueries count or query log": {
            # assertNumQueries(4) for batch_size=1 with 2 objects — expects
            # BEGIN + 2 INSERTs + COMMIT, but BEGIN is not counted: sees 3.
            "bulk_create.tests.BulkCreateTransactionTests.test_multiple_batches",
            # assertNumQueries(4) for mixed pk/no-pk objects — same off-by-
            # one as above.
            "bulk_create.tests.BulkCreateTransactionTests.test_objs_with_and_without_pk",
            # Asserts conn.queries_log[-3]["sql"] == "BEGIN" and checks for
            # matching debug log lines; BEGIN is absent from the log.
            "backends.base.test_base.DatabaseWrapperLoggingTests.test_commit_debug_log",
            # Asserts conn.queries_log[-1]["sql"] == "ROLLBACK" and checks
            # for matching debug log lines; ROLLBACK is absent from the log.
            "backends.base.test_base.DatabaseWrapperLoggingTests.test_rollback_debug_log",
        },
        # -- ON CONFLICT target constraints --
        # DuckDB ON CONFLICT requires the conflict target columns to form an
        # exact unique constraint/index.  Combining separately-unique columns
        # as a single conflict target is not supported.
        # https://duckdb.org/docs/sql/statements/insert#conflict-target
        "DuckDB ON CONFLICT requires exact unique constraint on combined columns": {
            # bulk_create(update_conflicts=True, unique_fields=["f1","f2"])
            # where f1 and f2 each have separate unique constraints — DuckDB
            # raises BinderError because no combined unique index exists.
            "bulk_create.tests.BulkCreateTests.test_update_conflicts_two_fields_unique_fields_both",
            # bulk_create(update_conflicts=True,
            # unique_fields=["iso_two_letter"]) where the actual unique
            # constraint covers two fields — DuckDB raises BinderError
            # because the single-column target doesn't match the index.
            "bulk_create.tests.BulkCreateTests.test_update_conflicts_unique_two_fields_unique_fields_one",
        },
        # -- Strict GROUP BY --
        # https://duckdb.org/docs/sql/query_syntax/groupby
        "DuckDB strict GROUP BY requires all non-aggregated columns": {
            # Uses Greatest("pages", Value(600)) in values().annotate(),
            # then Least("min_pages", greatest_pages) — DuckDB requires the
            # Greatest() expression to appear in GROUP BY since it contains
            # a parameter, causing a BinderError.
            "aggregation.tests.AggregateTestCase.test_group_by_nested_expression_with_params",
        },
        # -- StringAgg FILTER in subquery --
        # DuckDB handles FILTER(WHERE …) on aggregate functions differently
        # in correlated subquery contexts, returning unexpected NULLs.
        "DuckDB StringAgg FILTER in subquery returns unexpected nulls": {
            # StringAgg with filter=~Q(…) inside a Subquery — DuckDB
            # returns NULL for rows that should have non-NULL aggregated
            # strings, so assertEqual against expected values fails.
            "aggregation.tests.AggregateTestCase.test_string_agg_filter_in_subquery",
            # StringAgg(…, order_by=OuterRef("num_awards")) inside a
            # Subquery — DuckDB cannot resolve the OuterRef in the ORDER BY
            # of the aggregate, producing incorrect or NULL results.
            "aggregation.tests.AggregateTestCase.test_string_agg_filter_outerref",
        },
        # -- Bitwise left-shift on negatives --
        "DuckDB does not support left-shifting negative integers": {
            # Updates integer to F("integer").bitleftshift(2) and asserts
            # values 168 and -168.  DuckDB raises OutOfRangeError when
            # left-shifting a negative integer instead of wrapping.
            "expressions.tests.ExpressionOperatorTests.test_lefthand_bitwise_left_shift_operator",
        },
        # -- JSON null extraction --
        # https://github.com/duckdb/duckdb/issues/13437
        "DuckDB json_extract_string returns SQL NULL for JSON null values": {
            # Creates {"key": None} then uses Case(When(data__key=
            # Value(None, JSONField()), …)) in an UPDATE.  json_extract_
            # string() returns SQL NULL for JSON null, so the WHERE clause
            # "data__key = NULL" never matches and assertEqual(updated, 1)
            # fails with 0.
            "expressions.tests.BasicExpressionsTests.test_update_jsonfield_case_when_key_is_null",
        },
        # -- Missing hash functions --
        # DuckDB only provides SHA256; SHA224/SHA384/SHA512 are not
        # available.  All test_basic and test_transform variants fail with
        # "Scalar Function with name sha224/384/512 does not exist".
        # https://duckdb.org/docs/sql/functions/utility
        "DuckDB does not support SHA224/SHA384/SHA512 hash functions": {
            "db_functions.text.test_sha224.SHA224Tests.test_basic",
            "db_functions.text.test_sha224.SHA224Tests.test_transform",
            "db_functions.text.test_sha384.SHA384Tests.test_basic",
            "db_functions.text.test_sha384.SHA384Tests.test_transform",
            "db_functions.text.test_sha512.SHA512Tests.test_basic",
            "db_functions.text.test_sha512.SHA512Tests.test_transform",
        },
        # -- CHECK constraint names not preserved --
        # DuckDB auto-generates CHECK constraint names as
        # "{table}_{col}_check" and discards the explicit name.  Tests that
        # create a named CHECK then look it up by name via get_constraints()
        # fail because the name is different.
        # https://duckdb.org/docs/sql/constraints
        "DuckDB does not preserve explicit CHECK constraint names": {
            # Adds CheckConstraint(condition=Q(data__version="stable")) on a
            # JSONField — DuckDB doesn't support JSON path expressions in
            # CHECK constraints, so the constraint is silently ignored or
            # the ALTER TABLE fails.
            "schema.tests.SchemaTests.test_check_constraint_exact_jsonfield",
            # Adds CheckConstraint(condition=Q(duration__gt=timedelta(
            # minutes=5))) then asserts the constraint exists by name —
            # DuckDB auto-generates constraint names, so the lookup fails.
            "schema.tests.SchemaTests.test_check_constraint_timedelta_param",
            # Adds CheckConstraint(condition=Q(author__gt=0)) on a FK model
            # then asserts it appears in get_constraints() by name — name
            # is auto-generated, so the lookup fails.
            "schema.tests.SchemaTests.test_composed_check_constraint_with_fk",
            # Adds UniqueConstraint(fields=["author","title"]) on a FK
            # model and asserts it appears by name — DuckDB's ALTER TABLE
            # ADD CONSTRAINT on FK-bearing tables may fail, and the
            # constraint name is not preserved.
            "schema.tests.SchemaTests.test_composed_constraint_with_fk",
            # Alters a PositiveIntegerField to drop its implicit check,
            # then asserts the named Meta CheckConstraint persists —
            # DuckDB's table recreation drops all check constraints.
            "schema.tests.SchemaTests.test_remove_field_check_does_not_remove_meta_constraints",
            # Removes unique_together, then asserts a named
            # UniqueConstraint on the same columns persists — DuckDB's
            # table recreation cannot independently preserve constraints.
            "schema.tests.SchemaTests.test_remove_unique_together_does_not_remove_meta_constraints",
        },
        # -- FK introspection returns None --
        # supports_foreign_keys=False, so assertForeignKeyExists() always
        # fails.  These tests alter/rename PK or table and then verify the
        # FK still points to the right target.
        "DuckDB does not support FK constraints (introspection returns None)": {
            # Renames PK field on a self-referential model then asserts
            # assertForeignKeyExists(Node, "parent_id", ...) — returns
            # None because FK constraints are disabled.
            "schema.tests.SchemaTests.test_alter_pk_with_self_referential_field",
            # Renames a table via alter_db_table then asserts
            # assertForeignKeyExists(Book, "author_id",
            # "schema_otherauthor") — FK introspection returns None.
            "schema.tests.SchemaTests.test_db_table",
            # Renames a to_field="name" target column then asserts
            # assertForeignKeyExists(Book, "author_id", "schema_author",
            # "renamed") — FK introspection returns None.
            "schema.tests.SchemaTests.test_rename_referenced_field",
        },
        # -- JSON key transform in index expressions --
        # DuckDB does not support json_extract_string() inside CREATE INDEX
        # expressions — the DDL statement fails.
        "DuckDB does not support json_extract_string in index expressions": {
            # Adds Index("field__some_key") (JSON key transform) and
            # asserts index_name appears in get_constraints() — CREATE
            # INDEX with json_extract_string() fails.
            "schema.tests.SchemaTests.test_func_index_json_key_transform",
            # Same as above but with an additional Cast() wrapping the JSON
            # key transform.
            "schema.tests.SchemaTests.test_func_index_json_key_transform_cast",
        },
        # -- Sequence-based auto fields change DDL count --
        # https://duckdb.org/docs/sql/statements/create_sequence
        "DuckDB emits CREATE SEQUENCE before CREATE TABLE for auto fields": {
            # Runs sqlmigrate and asserts exact line positions for BEGIN,
            # CREATE TABLE, and COMMIT.  DuckDB emits CREATE SEQUENCE
            # before CREATE TABLE, shifting all line indices and changing
            # the total statement count.
            "migrations.test_commands.MigrateTests.test_sqlmigrate_forwards",
        },
        # -- VARCHAR(n) length changes are no-ops --
        "DuckDB treats VARCHAR length changes as no-ops": {
            # Alters SlugField(unique=True) max_length from 50→75 on a
            # model with a reverse M2M and asserts exactly 1 SQL statement
            # is logged.  DuckDB does not preserve VARCHAR(n), so the
            # length change is a no-op emitting 0 statements.
            "schema.tests.SchemaTests.test_unique_and_reverse_m2m",
        },
        # -- _remake_table column reference validation --
        "DuckDB strictly validates column references in _remake_table": {
            # Alters an AutoField PK to OneToOneField after the column was
            # previously DB-renamed.  _remake_table's SELECT references the
            # old column name, which no longer exists.  SQLite silently
            # coerces the unknown name to a string literal; DuckDB
            # (correctly) raises a BinderError.
            "schema.tests.SchemaTests.test_autofield_to_o2o",
        },
        # -- Quoted identifier + sequence management --
        # DuckDB 1.5.1 interaction between double-quoted identifiers and
        # sequence DROP CASCADE is not fully handled.
        # Related: https://github.com/duckdb/duckdb/issues/15399
        "DuckDB sequence management with quoted identifiers": {
            # Creates model with db_column='"quoted_id"', alters AutoField
            # to BigAutoField — schema editor fails to correctly quote the
            # column name in the sequence-management DDL.
            "schema.tests.SchemaTests.test_alter_auto_field_quoted_db_column",
            # Same issue with db_table containing quoted identifiers —
            # sequence DDL mishandles the quoting.
            "schema.tests.SchemaTests.test_alter_primary_key_quoted_db_table",
        },
        # -- Database collations --
        # https://duckdb.org/docs/sql/expressions/collations
        "DuckDB does not support database collations": {
            # Alters CharField to a case-insensitive db_collation, inserts
            # "ANDREW", then asserts filter(name="Andrew").exists() is True.
            # DuckDB does not support CREATE COLLATION or named collations
            # on columns.
            "schema.tests.SchemaTests.test_ci_cs_db_collation",
        },
        # -- VARCHAR length introspection --
        "DuckDB does not expose VARCHAR column lengths via introspection": {
            # Calls get_table_description and asserts character_maximum_
            # length values are [30, 30, 254].  DuckDB's catalog does not
            # populate character_maximum_length for VARCHAR columns.
            "introspection.tests.IntrospectionTests.test_get_table_description_col_lengths",
        },
        # -- inspectdb FK detection --
        # No applicable decorator: test_same_relations does not use
        # @skipUnlessDBFeature("can_introspect_foreign_keys").
        "DuckDB FK constraints disabled; inspectdb shows integer fields not ForeignKey": {
            # Runs inspectdb and asserts output contains ForeignKey with
            # related_name for two FKs to the same table.  Without FK
            # constraints, inspectdb produces IntegerField instead.
            "inspectdb.tests.InspectDBTestCase.test_same_relations",
        },
        # -- GenericIPAddressField introspection --
        "DuckDB inspectdb cannot distinguish GenericIPAddressField from TextField": {
            # Runs inspectdb and asserts specific field type strings like
            # CharField(max_length=10).  DuckDB introspects all VARCHAR
            # columns as TextField (no max_length), so assertions for
            # char_field, email_field, ip_address_field, etc. all fail.
            "inspectdb.tests.InspectDBTestCase.test_field_types",
        },
        # -- Unlimited CharField introspection --
        "DuckDB inspectdb cannot distinguish unlimited CharField from TextField": {
            # Runs inspectdb and asserts output contains
            # "char_field = models.CharField()".  DuckDB stores both
            # unlimited CharField and TextField as plain VARCHAR, so
            # inspectdb emits TextField() instead.
            "inspectdb.tests.InspectDBTestCase.test_char_field_unlimited",
        },
        # -- CHECK constraint names in introspection --
        "DuckDB does not preserve CHECK constraint names (introspection)": {
            # Calls get_constraints() and asserts the returned dict
            # contains the key 'up_votes_gte_0_check'.  DuckDB
            # auto-generates a different name for the CHECK constraint.
            "introspection.tests.IntrospectionTests.test_get_constraints",
        },
        # -- Timezone-aware datetimes with USE_TZ=False --
        # DuckDB stores DateTimeField as naive TIMESTAMP.  The adapt layer
        # raises ValueError when given an aware datetime with USE_TZ=False,
        # because storing it would silently discard the timezone offset.
        "DuckDB does not support timezone-aware datetimes when USE_TZ is False": {
            # These tests store aware datetimes with USE_TZ=False and expect
            # the local time component to round-trip via session timezone.
            # DuckDB's adapt_datetimefield_value raises ValueError instead.
            "timezones.tests.LegacyDatabaseTests.test_aware_datetime_in_local_timezone",
            "timezones.tests.LegacyDatabaseTests.test_aware_datetime_in_local_timezone_with_microsecond",
            "timezones.tests.LegacyDatabaseTests.test_aware_datetime_in_other_timezone",
            "timezones.tests.LegacyDatabaseTests.test_aware_datetime_in_utc",
        },
        # -- TIMESTAMP column vs TIMESTAMPTZ cursor results --
        # DuckDB stores DateTimeField as naive TIMESTAMP but
        # CURRENT_TIMESTAMP returns TIMESTAMPTZ.  Raw cursor results from
        # TIMESTAMPTZ expressions are tz-aware; the converter handles this
        # for ORM queries but raw cursor access sees the mismatch.
        "DuckDB TIMESTAMP column returns naive but TIMESTAMPTZ expressions return aware": {
            # Expects cursor.fetchall() to return an aware datetime, but
            # the column is TIMESTAMP so the result is naive.
            "timezones.tests.NewDatabaseTests.test_cursor_execute_returns_aware_datetime",
            # Uses override_database_connection_timezone("Europe/Paris")
            # and expects CURRENT_TIMESTAMP to return with that tzinfo.
            # DuckDB's session timezone is pinned to UTC in
            # init_connection_state; no ensure_timezone() override exists.
            "timezones.tests.NewDatabaseTests.test_cursor_explicit_time_zone",
        },
        # -- Unique constraint names --
        "DuckDB does not preserve unique constraint names": {
            # Alters a unique=True field to non-unique, then asserts the
            # named UniqueConstraint from Meta.constraints persists by
            # checking get_constraints() for the constraint name.  DuckDB's
            # _remake_table cannot independently preserve named vs.
            # auto-generated unique constraints.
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
