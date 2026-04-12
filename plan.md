# Django DuckDB Backend — Implementation Plan

## Context

DuckDB is an embedded analytical database with rich SQL support (native types for dates, booleans, UUIDs, decimals, JSON; window functions; CTEs; RETURNING; etc.). The goal is a Django database backend that leverages DuckDB's native capabilities rather than emulating them in Python, as the SQLite backend does.

**Key DuckDB characteristics:**
- **No savepoints** (`SAVEPOINT` syntax not supported)
- **No ALTER TABLE ADD CONSTRAINT** (FK, UNIQUE, CHECK must be in CREATE TABLE)
- **No DEFERRABLE constraints**
- **No IDENTITY columns** — use sequences + `DEFAULT nextval('seq')` for auto-increment
- **`^` is POWER** (not XOR); `xor()` is the scalar XOR function
- **LIKE is case-sensitive** (unlike SQLite); has native `ILIKE`
- **LIMIT -1 is invalid** — omit LIMIT for "no limit"
- **Supports** `RETURNING`, compound selects with parentheses, `FILTER`, window functions, `ON CONFLICT`, `DISTINCT ON`, `regexp_matches()`, `DATE_TRUNC`, `EXTRACT`, native `INTERVAL` arithmetic
- **Returns native Python types** (datetime.date, datetime.time, datetime.datetime, bool, Decimal, UUID, bytes)
- **FK constraints are enforced** (no disable/enable pragma)
- **DDL is transactional** (rollbackable)
- DuckDB Python API: `cursor()` returns `DuckDBPyConnection`; uses `qmark` paramstyle; no `lastrowid`; `rowcount` returns -1

---

## Key DuckDB-Specific Findings (Discovered During Implementation)

### Sequence Management
- **No ALTER SEQUENCE**: `ALTER SEQUENCE RESTART WITH N` and `ALTER SEQUENCE START WITH N` are not implemented. `setval()` does not exist.
- **No CREATE OR REPLACE SEQUENCE when depended on**: `CREATE OR REPLACE SEQUENCE` raises `DependencyException` when a table column references the sequence via `DEFAULT nextval('seq')`.
- **Only way to advance**: Call `nextval()` repeatedly (impractical for large tables). The workaround for M2M through table copies is to skip copying the `id` column and let the sequence generate fresh IDs.
- **Alternating sequence names**: During `_remake_table`, we use `table_col_seq` / `table_col_seq_alt` alternating names to avoid recreating a sequence with the same name in the same transaction (DuckDB MVCC blocks same-name DROP+CREATE in one transaction).

### ALTER TABLE Limitations
- **RENAME COLUMN blocked by indexes**: `ALTER TABLE RENAME COLUMN` raises `DependencyException` if any non-PK user-created index exists on the table. Fix: drop indexes, rename, recreate with substituted column name.
- **DROP COLUMN blocked by indexes**: `ALTER TABLE DROP COLUMN` fails when user indexes exist. Always use `_remake_table` instead.
- **RENAME TABLE blocked by indexes**: `ALTER TABLE RENAME TO` fails when user indexes exist. Drop, rename table, recreate with substituted table name.
- **No ADD CONSTRAINT**: Foreign keys, UNIQUE, and CHECK constraints must be declared inline in `CREATE TABLE`. They cannot be added later via `ALTER TABLE`.

### MVCC / DDL Transactionality
- **Cannot DROP + CREATE same-name index in one transaction**: After dropping an index, creating one with the same name in the same transaction fails with "Catalog Error: already exists". Always use a different name when recreating (substitute table/column prefix).
- **Transactions abort on error**: Any caught DuckDB exception inside a transaction leaves the connection in "aborted" state. All subsequent statements fail. Avoid swallowing DuckDB errors inside transactions.

### index_together in Django 6.x
- `Meta.index_together` is removed in Django 6.x — there is no `model._meta.index_together` attribute.
- `index_together` indexes are created via `CreateModel.database_forwards` calling `schema_editor.alter_index_together()` separately from `create_model`.
- `model._meta.indexes` does NOT include `index_together` indexes.
- `_remake_table` (which rebuilds from `model._meta.indexes`) loses `index_together` indexes.
- Fix: for pure column renames, use the drop-rename-recreate approach using actual DB index SQL rather than model meta.

### FK Constraints
- DuckDB enforces FK constraints at the DB level with no way to disable them.
- FKs block `DROP TABLE` and `ALTER TABLE RENAME` on referenced tables.
- Solution: set `sql_create_fk = sql_create_inline_fk = sql_create_column_inline_fk = None` — never emit FK DDL. Application-level validation still works.
- Without FK enforcement, cascade updates after PK type change must be done manually: after changing a parent PK type, rebuild all FK child tables (transitively, for MTI chains).

### M2M Through Tables
- Auto-created M2M through tables have `unique_together` which generates a UNIQUE INDEX.
- This means `_table_has_user_indexes()` returns True for them; `ALTER TABLE RENAME COLUMN` is blocked.
- When renaming M2M through tables (different-table case): create new table, INSERT without `id` (let sequence generate fresh ids), delete old table. Don't copy `id` because DuckDB sequences can't be reseeded.
- When M2M through table has same name (same-table case): use `_remake_table` with `alter_fields`.

### DuckDB Python API Quirks
- `cursor()` returns an independent connection with its own transaction state — DON'T use it; wrap the main connection directly.
- After DML, DuckDB returns a synthetic result set with a single `Count` column. Must be consumed or it blocks subsequent queries.
- `rowcount` always returns -1; affected rows come from the `Count` result.
- `duckdb_indexes()` returns `expressions` as a string like `[col1, col2]` (unquoted column names).
- Sequences: `nextval('seq_name')` requires a string literal (single quotes), NOT a column reference in DEFAULT expressions — so `DEFAULT nextval('seq')` works but `DEFAULT nextval(seq)` raises `BinderException`.

---

## Phase 0: Project Setup with uv

Start from a clean repo. Discard existing scaffold.

### 0a. Save plan to repo

Write this plan to `plan.md` in the project root for reference.

### 0b. Initialize empty project

```
git reset --hard <initial-commit>   # back to just README.md
```

Create `pyproject.toml` managed by uv:

```toml
[project]
name = "django-duckdb"
version = "0.1.0"
description = "DuckDB backend for Django"
requires-python = ">=3.12"
dependencies = [
    "django>=5.2",
    "duckdb>=1.0",
]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[dependency-groups]
dev = [
    "pytest",
    "pytest-django",
]
```

Run `uv sync` to create `.venv` and lock deps.

### 0c. Create package structure

```
django_duckdb/
├── __init__.py          # empty
└── backend/
    ├── __init__.py      # empty
    ├── base.py
    ├── client.py
    ├── creation.py
    ├── features.py
    ├── introspection.py
    ├── operations.py
    └── schema.py
```

All backend modules start as empty stubs (just the class inheriting from the Django base).

### 0d. Create test infrastructure

- `tests/__init__.py`
- `tests/test_settings_sqlite.py` — SQLite config for baseline comparison
- `tests/test_settings_duckdb.py` — DuckDB config for the backend under development
- `runtests.py` — script that clones matching Django source and runs its test suite

### 0e. Add `.gitignore`

```
.venv/
__pycache__/
*.py[cod]
*.egg-info/
dist/
build/
.pytest_cache/
django-src/
*.db
*.duckdb
```

---

## Phase 1: Verify Test Environment with SQLite

Before touching the DuckDB backend, confirm the test runner works against SQLite.

### 1a. SQLite test settings (`tests/test_settings_sqlite.py`)

```python
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
    },
    "other": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
    },
}
SECRET_KEY = "django_tests_secret_key"
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
DEFAULT_AUTO_FIELD = "django.db.models.AutoField"
USE_TZ = False
```

### 1b. DuckDB test settings (`tests/test_settings_duckdb.py`)

```python
DATABASES = {
    "default": {
        "ENGINE": "django_duckdb.backend",
        "NAME": ":memory:",
    },
    "other": {
        "ENGINE": "django_duckdb.backend",
        "NAME": ":memory:",
    },
}
SECRET_KEY = "django_tests_secret_key"
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
DEFAULT_AUTO_FIELD = "django.db.models.AutoField"
USE_TZ = False
```

### 1c. Run Django `basic` tests with SQLite to validate the runner

```bash
uv run python runtests.py --settings=tests.test_settings_sqlite basic
```

This must pass cleanly before any DuckDB work begins. It proves: Django source is fetched correctly, `PYTHONPATH` is set up, the test runner finds modules, and the test settings work.

### 1d. Comparison workflow

Throughout development, run the same test module against both backends to compare:

```bash
# SQLite baseline
uv run python runtests.py --settings=tests.test_settings_sqlite <module>

# DuckDB implementation
uv run python runtests.py --settings=tests.test_settings_duckdb <module>
```

---

## Phase 2: Backend Implementation

### Package Structure

```
django_duckdb/
├── __init__.py          # empty
└── backend/
    ├── __init__.py      # empty
    ├── base.py          # DatabaseWrapper
    ├── client.py        # DatabaseClient
    ├── creation.py      # DatabaseCreation
    ├── features.py      # DatabaseFeatures
    ├── introspection.py # DatabaseIntrospection
    ├── operations.py    # DatabaseOperations
    └── schema.py        # DatabaseSchemaEditor
```

Usage: `ENGINE: "django_duckdb.backend"`

### Architecture — Native vs. Adapted

```
┌──────────────────────────────────────────────────────────────────┐
│                     DuckDB Native (no emulation)                 │
├──────────────────────────────────────────────────────────────────┤
│ EXTRACT(part FROM col)     DATE_TRUNC('part', col)               │
│ Native BOOLEAN, DATE, TIME, TIMESTAMP, DECIMAL, UUID, BLOB, JSON│
│ RETURNING clause           ON CONFLICT / INSERT OR IGNORE        │
│ Window functions + FILTER  ILIKE for case-insensitive            │
│ regexp_matches()           All math functions (trig, log, etc.)  │
│ LPAD/RPAD/REVERSE/REPEAT   MD5/SHA1/SHA256                      │
│ POWER via ^                ALTER TABLE ADD/DROP/RENAME COLUMN    │
│ Parenthesized compound     DISTINCT ON                           │
│ CHECK/UNIQUE/FK constraints (enforced inline)                    │
│ DDL rollback               Transactional                         │
└──────────────────────────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────────────────┐
│                  Thin Adaptation Layer                            │
├──────────────────────────────────────────────────────────────────┤
│ CursorWrapper: %s → ? param conversion                           │
│ Autoincrement: CREATE SEQUENCE + DEFAULT nextval() + RETURNING   │
│ Autocommit: BEGIN/COMMIT/ROLLBACK explicit management            │
│ week_day extraction: (EXTRACT(dow ...) + 1) % 7 + 1             │
│ Duration: stored as BIGINT microseconds (Django convention)      │
│ TimeTrunc: CAST to TIMESTAMP, DATE_TRUNC, CAST back to TIME     │
│ XOR: xor(a, b) instead of #                                     │
│ no_limit_value: None (omit LIMIT entirely)                       │
└──────────────────────────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────────────────┐
│                  Schema Workarounds                               │
├──────────────────────────────────────────────────────────────────┤
│ _remake_table for operations DuckDB can't do via ALTER TABLE:    │
│   - Add/remove UNIQUE, CHECK, FK constraints after creation      │
│   - Change column type in some cases                             │
│ FKs: inline only (no ALTER TABLE ADD FK)                         │
│ No savepoints: uses_savepoints=False; atomic=full transactions   │
└──────────────────────────────────────────────────────────────────┘
```

### Implementation Order

#### Step 1: `features.py`

Declare capabilities — no dependencies on other modules.

```python
class DatabaseFeatures(BaseDatabaseFeatures):
    minimum_database_version = (1, 0)
    supports_transactions = True
    atomic_transactions = True
    can_rollback_ddl = True
    uses_savepoints = False
    can_release_savepoints = False
    supports_timezones = False
    supports_unspecified_pk = True
    can_create_inline_fk = True
    can_alter_table_drop_column = True
    supports_parentheses_in_compound = True
    can_distinct_on_fields = True
    supports_over_clause = True
    supports_frame_range_fixed_distance = True
    supports_frame_exclusion = True
    supports_aggregate_filter_clause = True
    order_by_nulls_first = True
    supports_json_field = True
    can_introspect_json_field = True
    has_json_object_function = True
    supports_update_conflicts = True
    supports_update_conflicts_with_target = True
    can_return_columns_from_insert = True
    can_return_rows_from_bulk_insert = True
    has_case_insensitive_like = False
    has_native_uuid_field = True
    has_native_duration_field = False
    supports_temporal_subtraction = True
    supports_cast_with_precision = True
    supports_default_keyword_in_insert = True
    supports_unlimited_charfield = True
    test_db_allows_multiple_connections = False
    can_defer_constraint_checks = False
    supports_stored_generated_columns = True
    supports_regex_backreferencing = True
    requires_literal_defaults = True
    can_introspect_default = True
    has_select_for_update = False
    has_select_for_update_of = False
    has_select_for_update_nowait = False
    has_select_for_update_skip_locked = False
    has_select_for_no_key_update = False
```

#### Step 2: `operations.py`

SQL generation helpers. Key methods using native DuckDB SQL:

- `date_extract_sql` → `EXTRACT({lookup} FROM {sql})`, special-case `week_day`
- `date_trunc_sql` → `DATE_TRUNC('{lookup}', {sql})::DATE`
- `datetime_trunc_sql` → `DATE_TRUNC('{lookup}', {sql})`
- `time_trunc_sql` → cast to TIMESTAMP, DATE_TRUNC, cast back to TIME
- `datetime_cast_date_sql` → `({sql})::DATE`
- `datetime_cast_time_sql` → `({sql})::TIME`
- `get_db_converters` → minimal (DuckDB returns native Python types)
- `quote_name` → double-quote identifiers
- `no_limit_value` → `None`
- `combine_expression` → `POWER(a, b)` for `^`; `xor(a, b)` for `#`
- `return_insert_columns` → `RETURNING col1, col2`
- `on_conflict_suffix_sql` → `ON CONFLICT(cols) DO UPDATE SET ...`
- `sql_flush` → `DELETE FROM` or `TRUNCATE`
- `explain_prefix` → `"EXPLAIN"`

#### Step 3: `client.py`

Trivial — `executable_name = "duckdb"`, pass db name to CLI.

#### Step 4: `creation.py`

Test DB lifecycle — delete/create file-based DB, handle `:memory:`.

#### Step 5: `base.py`

Connection wrapper + cursor wrapper. Ties everything together.

- `vendor = "duckdb"`, `Database = duckdb` module
- `data_types` using native DuckDB types
- `get_new_connection` → `duckdb.connect(database=path)`
- `create_cursor` → `DuckDBCursorWrapper(self.connection.cursor())`
- `CursorWrapper` converts `%s` → `?` params
- `_set_autocommit` → explicit `BEGIN`/`COMMIT`/`ROLLBACK`
- `disable_constraint_checking` → no-op (return False)

#### Step 6: `introspection.py`

Use DuckDB system catalogs:

- `get_table_list` → `information_schema.tables`
- `get_table_description` → `PRAGMA table_info` + `information_schema.columns`
- `get_relations` → `duckdb_constraints()`
- `get_constraints` → `duckdb_constraints()` + `duckdb_indexes()`
- `data_types_reverse` → map DuckDB type names to Django field types

#### Step 7: `schema.py`

DDL operations — most complex module.

- `sql_create_fk = None` (no ALTER TABLE ADD FK)
- `sql_create_inline_fk` for CREATE TABLE
- `_remake_table` ported from SQLite (for constraint changes)
- Auto-increment: create sequences, use `DEFAULT nextval('seqname')`
- `quote_value` for Python→DuckDB literal conversion

---

## Phase 3: Verification — Django Test Suite

### Phased test execution

Run test modules in increasing complexity, fixing failures at each stage. Compare against SQLite baseline.

| Phase | Test modules | What it validates |
|-------|-------------|-------------------|
| 1 | `basic` | CRUD, simple queries, model save/delete, pk generation |
| 2 | `queries`, `lookup` | Filtering, LIKE/ILIKE, regex, date lookups, Q objects |
| 3 | `migrations`, `schema` | DDL: create/alter/drop tables, columns, FK, indexes |
| 4 | `aggregation`, `annotations` | Aggregates, GROUP BY, HAVING, Count/Sum/Avg |
| 5 | `expressions`, `db_functions` | F(), Value(), database functions |
| 6 | `bulk_create`, `update` | Bulk insert, ON CONFLICT, RETURNING |
| 7 | `model_fields` | All field types incl. JSONField, UUIDField, DecimalField |
| 8 | `introspection`, `inspectdb` | Schema introspection |
| 9 | `transactions` | BEGIN/COMMIT/ROLLBACK, atomic blocks |
| 10 | `backends` | Backend-specific tests, connection management |

### Smoke test (before the full suite)

```bash
uv run python -c "
import django
from django.conf import settings
settings.configure(
    DATABASES={'default': {'ENGINE': 'django_duckdb.backend', 'NAME': ':memory:'}},
    INSTALLED_APPS=['django.contrib.contenttypes', 'django.contrib.auth'],
    DEFAULT_AUTO_FIELD='django.db.models.AutoField',
)
django.setup()
from django.core.management import call_command
call_command('migrate', '--run-syncdb', verbosity=1)
from django.contrib.auth.models import User
u = User.objects.create_user('test', 'test@example.com', 'pass')
print(f'Created user pk={u.pk}')
assert User.objects.count() == 1
print('Smoke test passed')
"
```

### Expected test skips in `features.py`

Tests for features DuckDB genuinely doesn't support go in `django_test_skips`:
- Savepoint-related tests
- `SELECT FOR UPDATE` tests
- Deferrable constraint tests
- Tests relying on `ALTER TABLE ADD CONSTRAINT`
