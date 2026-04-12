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

    # ALTER TABLE operations (DROP COLUMN, ALTER COLUMN, RENAME TABLE/COLUMN)
    # all fail when the table has any non-PK index.  We use _remake_table
    # instead, so disable the feature flags that would try direct ALTER TABLE.
    can_alter_table_drop_column = False
    can_alter_table_drop_column = True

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

    # No DEFERRABLE constraints
    can_defer_constraint_checks = False

    # Embedded DB: test runner must not attempt multiple connections
    test_db_allows_multiple_connections = False

    django_test_skips = {
        # DuckDB's NOW() / CURRENT_TIMESTAMP returns the transaction start time
        # (same as PostgreSQL's transaction_timestamp()).  Within a test that
        # wraps all statements in a single transaction, two successive NOW()
        # calls return identical values even after a time.sleep(), so
        # assertGreater(t2, t1) fails.  Django maps Now() to STATEMENT_TIMESTAMP
        # on PostgreSQL; DuckDB has no equivalent per-statement clock.
        "DuckDB NOW() is frozen at transaction start time": {
            "basic.tests.ModelTest.test_save_expressions",
        },
    }

    @cached_property
    def introspected_field_types(self):
        return {
            **super().introspected_field_types,
            "DurationField": "BigIntegerField",
            "GenericIPAddressField": "CharField",
        }
