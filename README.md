# django-duckdb

> ⚠️ **Proof of concept — not production-ready.** A functional POC that has had only limited testing.

A Django database backend for [DuckDB](https://duckdb.org/) — an embedded analytical database with native support for boolean, UUID, JSON, decimal, date/time types, window functions, CTEs, `RETURNING`, and much more.

## Requirements

- Python 3.12+
- Django 5.2+
- duckdb 1.0+ — tested against 1.5.x and 2.0.x (see [DuckDB version support](#duckdb-version-support))

## Installation

Not published to PyPI — install from the repository:

```bash
pip install git+https://github.com/neykov/django-duckdb
```

Or with [uv](https://github.com/astral-sh/uv):

```bash
uv add git+https://github.com/neykov/django-duckdb
```

## Configuration

### In-memory database

```python
DATABASES = {
    "default": {
        "ENGINE": "django_duckdb.backend",
        "NAME": ":memory:",
    }
}
```

### File-based database

```python
DATABASES = {
    "default": {
        "ENGINE": "django_duckdb.backend",
        "NAME": "/path/to/myproject.duckdb",
    }
}
```

### Recommended project settings

```python
DATABASES = {
    "default": {
        "ENGINE": "django_duckdb.backend",
        "NAME": BASE_DIR / "db.duckdb",
    }
}

USE_TZ = True   # Supported: datetimes stored as UTC, timezone shifts via AT TIME ZONE
```

## DuckDB version support

The backend runs on DuckDB 1.x and 2.0. It detects what the engine can do
rather than comparing version numbers — pre-release 2.0 builds reported
themselves as `1.6.0-dev` — so moving between them needs no configuration. `connection.get_database_version()` returns the engine version
as a `(major, minor, patch)` tuple.

Three DuckDB 2.0 changes are visible in day-to-day use:

- **Sequences can be reset.** 2.0 adds `setval()`, so `manage.py flush`
  restarts primary keys and `manage.py sqlsequencereset`, `loaddata` and
  `TransactionTestCase.reset_sequences` all work. On 1.x none of that is
  possible — see [Auto-increment via sequences](#auto-increment-via-sequences).

- **A database file written by DuckDB 2.0 cannot be opened by DuckDB 1.x.**
  2.0 defaults to the new v2.0.0 storage format; pin it if an older client
  needs to read the file:

  ```python
  "OPTIONS": {"storage_compatibility_version": "v1.2.0"}
  ```

- **Integer modulo by zero raises.** `F("a") % F("b")` and `Mod()` with a zero
  divisor return `NULL` on 1.x but raise `DataError` on 2.0, as PostgreSQL
  does. (`/` by zero is unchanged and still returns `inf`.) To get `NULL`
  back:

  ```python
  "OPTIONS": {"error_on_division_by_zero": False}
  ```

  The backend does not use DuckDB's `error_on_division_by_zero` setting,
  which DuckDB deprecated and will remove. It compiles the divisor of `%` and
  `Mod()` as `NULLIF(divisor, 0)` instead, so the option works on every DuckDB
  version but covers only expressions the ORM builds, not raw SQL. Float
  modulo by zero is `NaN` either way. On 1.x the result is already `NULL`.

On 2.0 the backend also sets `default_transaction_invalidation_policy` to
`SYNTACTIC_ERRORS_DO_NOT_INVALIDATE`, which keeps DuckDB 1.x's behaviour of
leaving a transaction usable after a failed catalog probe — the migration code
depends on it. Set the option to `ALL_ERRORS_INVALIDATE_TRANSACTION` yourself
to take 2.0's stricter default instead.

DuckDB 2.0's `httpfs` still honours `SET s3_access_key_id` and the other
`s3_*` settings the backend applies, but no longer lists them in
`duckdb_settings()`; read them back with `current_setting('s3_region')`.

## Client/server mode (Quack, experimental)

> **Testing only for now.** DuckDB's Quack protocol cannot forward bound query
> parameters yet ([duckdb-quack#323](https://github.com/duckdb/duckdb-quack/issues/323)),
> and Django binds parameters on nearly every query. Until that is fixed this
> mode only runs with `OPTIONS["inline_parameters_for_testing"] = True`, which
> renders parameters into the SQL text. That option is a temporary workaround
> for trying the mode out and running tests — **do not use it in production** —
> and it will be removed once a DuckDB release ships the fix. Without it, the
> backend refuses to connect to a server that cannot bind parameters.

Embedded, only one process can write to a `.duckdb` file. DuckDB 2.0's Quack
protocol lets one server process own the file while every Django process —
web workers, task workers, `manage.py shell` — connects to it. Set `NAME` to
the server's URI:

```python
DATABASES = {
    "default": {
        "ENGINE": "django_duckdb.backend",
        "NAME": "quack:localhost:9494",
        "OPTIONS": {
            "quack_token": "a-long-random-token",
            # TODO(#323): testing only; see the note above.
            "inline_parameters_for_testing": True,
        },
        # Opening a client connection takes ~90 ms; keep connections around.
        "CONN_MAX_AGE": 600,
        "CONN_HEALTH_CHECKS": True,
    },
}
```

Other Quack options: `quack_database` (a database on the server to `USE`
instead of its default), `quack_disable_ssl`, `quack_ssl_fingerprint` and
`quack_client_id`, which map to the `ATTACH` options of the same name.

### Running the server

You run the server yourself — any DuckDB 2.0 process that calls
`quack_serve()` and stays alive, for example the DuckDB CLI on the database
file:

```sql
-- Required: the backend refuses servers left at 2.0's default policy.
SET default_transaction_invalidation_policy = 'SYNTACTIC_ERRORS_DO_NOT_INVALIDATE';
CALL quack_serve('quack:localhost:9494', token = 'a-long-random-token');
```

The server listens on localhost only and speaks plain HTTP. To serve other
hosts, pass `allow_other_hostname = true` and put it behind a TLS-terminating
reverse proxy.

### What runs where

Every statement is routed to the server with `CONNECT`, so:

- **Files are resolved on the server host.** Paths given to
  `from_parquet()`, `from_csv()`, `from_json()` and `to_parquet()`, extensions in
  `OPTIONS["extensions"]`, and S3 credentials all act on the server.
  `s3_*` settings stay per client connection.
- **Server-wide settings belong on the server.** `memory_limit`, `threads`,
  `temp_directory`, `preserve_insertion_order` and
  `default_transaction_invalidation_policy` apply to every client of a Quack
  server, so the backend raises `ImproperlyConfigured` if they appear in
  `OPTIONS`. So do `storage_compatibility_version` and `read_only`, which
  configure the server's file.
- **Transactions are the server's.** Clients get the same isolation and
  write-conflict errors as two connections to one embedded database.

### Tests

The test database is created on the server: `ATTACH ':memory:' AS
test_<alias>` by default, or the server-side path in `TEST["NAME"]`. Django's
`--parallel` runner, which clones test databases, is not supported.
`runtests.py --quack` starts a throwaway server for Django's own suite (see
[Running Django's test suite](#running-djangos-test-suite)).

## Running migrations

```bash
python manage.py migrate
```

Auto-increment fields use DuckDB sequences (`CREATE SEQUENCE` + `DEFAULT nextval('seq')`). Each model with an auto field causes two DDL statements to be emitted: a `CREATE SEQUENCE` followed by the `CREATE TABLE`.

---

## Integrating with external data sources

DuckDB can query Parquet, CSV, and JSON files directly without importing data into tables first. This makes it possible to build Django applications that explore and serve external datasets with no ETL pipeline.

### Unmanaged models for external files

When the schema of an external file is known ahead of time, define an unmanaged Django model that points to it:

```python
class SalesData(models.Model):
    date = models.DateField()
    revenue = models.DecimalField(max_digits=12, decimal_places=2)
    region = models.CharField(max_length=100)

    class Meta:
        managed = False
        db_table = "read_parquet('/data/sales/*.parquet')"
```

Django will not create or migrate this table. DuckDB resolves the file reference at query time, and standard ORM operations work:

```python
SalesData.objects.filter(region="EMEA").aggregate(total=Sum("revenue"))
SalesData.objects.order_by("-date")[:100]
```

This also works with CSV and JSON files:

```python
class Meta:
    managed = False
    db_table = "read_csv('/data/logs.csv', auto_detect=true)"
```

### Querying unknown schemas with raw SQL

When the file schema is not known in advance — for example, a user-uploaded CSV — use a raw cursor:

```python
from django.db import connection

def explore_file(path):
    with connection.cursor() as cursor:
        cursor.execute("SELECT * FROM read_csv_auto(%s) LIMIT 100", [path])
        columns = [col[0] for col in cursor.description]
        rows = cursor.fetchall()
    return columns, rows
```

This bypasses the ORM but gives full access to DuckDB's file-reading functions. Useful for building data exploration UIs where the schema is discovered at runtime.

### Dynamic model generation

For a middle ground — ORM features on top of schema-on-read data — you can generate Django models at runtime by introspecting the file:

```python
from django.db import models, connection

DUCKDB_TO_DJANGO = {
    "INTEGER": lambda: models.IntegerField(),
    "BIGINT": lambda: models.BigIntegerField(),
    "VARCHAR": lambda: models.TextField(),
    "DOUBLE": lambda: models.FloatField(),
    "DATE": lambda: models.DateField(),
    "TIMESTAMP": lambda: models.DateTimeField(),
    "BOOLEAN": lambda: models.BooleanField(),
}

def model_from_parquet(path, model_name="DynamicModel"):
    with connection.cursor() as cursor:
        cursor.execute("DESCRIBE SELECT * FROM read_parquet(%s)", [path])
        columns = cursor.fetchall()

    meta = type("Meta", (), {"managed": False, "db_table": f"read_parquet('{path}')"})
    attrs = {"__module__": __name__, "Meta": meta}

    for name, dtype, *_ in columns:
        field_factory = DUCKDB_TO_DJANGO.get(dtype, lambda: models.TextField())
        attrs[name] = field_factory()

    return type(model_name, (models.Model,), attrs)
```

```python
ReportModel = model_from_parquet("/data/quarterly_report.parquet")
ReportModel.objects.filter(date__year=2025).values("region").annotate(total=Sum("revenue"))
```

### Building a data catalog

A common pattern is to use strict Django models for catalog metadata (ownership, permissions, tags) while querying the actual data through DuckDB's file functions:

```python
class DataSource(models.Model):
    name = models.CharField(max_length=200)
    path = models.FilePathField(path="/data", recursive=True)
    format = models.CharField(choices=[("parquet", "Parquet"), ("csv", "CSV")])
    description = models.TextField(blank=True)
    owner = models.ForeignKey("auth.User", on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

    def query(self, sql_where="", limit=100):
        reader = {"parquet": "read_parquet", "csv": "read_csv_auto"}[self.format]
        with connection.cursor() as cursor:
            query = f"SELECT * FROM {reader}('{self.path}')"
            if sql_where:
                query += f" WHERE {sql_where}"
            query += f" LIMIT {int(limit)}"
            cursor.execute(query)
            return cursor.description, cursor.fetchall()
```

Django handles authentication, permissions, and the catalog UI. DuckDB handles the analytical queries over external files. Each layer does what it is good at.

### Querying remote files

DuckDB can also read files from HTTP endpoints and S3-compatible storage:

```python
class Meta:
    managed = False
    db_table = "read_parquet('s3://my-bucket/data/events/*.parquet')"
```

```python
class Meta:
    managed = False
    db_table = "read_parquet('https://example.com/public/dataset.parquet')"
```

S3 access requires configuring DuckDB's `httpfs` extension. You can load it at connection time by adding to your database configuration or running `INSTALL httpfs; LOAD httpfs;` via a raw cursor.

#### S3 credentials

Static credentials go in `OPTIONS`:

```python
DATABASES = {
    "default": {
        "ENGINE": "django_duckdb.backend",
        "NAME": ":memory:",
        "OPTIONS": {
            "extensions": ["httpfs"],
            "s3_region": "us-east-1",
            "s3_access_key_id": "AKIA...",
            "s3_secret_access_key": "...",
        },
    }
}
```

For rotating credentials (IAM/IRSA, instance profiles, STS), subclass `DatabaseWrapper` and override `get_s3_credentials()`. The method is called from `init_connection_state()` on every (re)connect, so each new connection picks up fresh credentials:

```python
# myapp/db/backend.py
from django_duckdb.backend.base import DatabaseWrapper as Base


class DatabaseWrapper(Base):
    def get_s3_credentials(self):
        import boto3

        creds = boto3.Session().get_credentials().get_frozen_credentials()
        return {
            "s3_access_key_id": creds.access_key,
            "s3_secret_access_key": creds.secret_key,
            "s3_session_token": creds.token,
        }
```

```python
# settings.py
DATABASES["cold"] = {
    "ENGINE": "myapp.db.backend",
    "NAME": ":memory:",
}
```

Recognised keys: `s3_access_key_id`, `s3_secret_access_key`, `s3_session_token`. Non-credential S3 settings (`s3_region`, `s3_endpoint`, `s3_url_style`, `s3_use_ssl`) continue to live in `OPTIONS` and are applied alongside.

### Dynamic data sources

The static `db_table` approach works for fixed file paths, but real applications often need to query different files at runtime — for example, per-tenant data warehouses or date-partitioned archives. The `DuckDBManager` and `DuckDBQuerySet` classes let you set the file source dynamically while keeping the full queryset API.

```python
from django.db import models
from django_duckdb.models import DuckDBManager
from django_duckdb.sources import ParquetSource

class SensorReading(models.Model):
    id = models.BigIntegerField(primary_key=True)
    timestamp = models.DateTimeField()
    device_id = models.IntegerField()
    region = models.CharField(max_length=50)
    temperature = models.FloatField()

    objects = DuckDBManager(
        default_source=ParquetSource(
            "warehouse/sensors/{region}/*.parquet"
        )
    )

    class Meta:
        managed = False
```

#### Querying with literal file paths

Pass file paths as positional arguments. Single files, globs, and multiple files are all supported:

```python
# Single file
SensorReading.objects.from_parquet(
    "warehouse/sensors/us-east/20260101.parquet"
).filter(temperature__gt=100).order_by("-timestamp")[:100]

# Glob pattern
SensorReading.objects.from_parquet(
    "warehouse/sensors/us-east/*.parquet"
).filter(device_id=42)

# Multiple files
SensorReading.objects.from_parquet(
    "warehouse/sensors/us-east/20260101.parquet",
    "warehouse/sensors/us-east/20260102.parquet",
)

# S3
SensorReading.objects.from_parquet(
    "s3://my-bucket/warehouse/sensors/us-east/*.parquet"
)
```

DuckDB-specific read options can be passed as keyword arguments alongside file paths:

```python
# CSV with options
UploadedData.objects.from_csv(
    "/uploads/user_42/data.csv",
    header=True,
    auto_detect=True,
)

# JSON newline-delimited
LogEntry.objects.from_json(
    "/var/log/app/*.jsonl",
    format="newline_delimited",
)
```

#### Hive-partitioned directories

For Parquet files laid out in Hive-style directories — where directory names encode column values — DuckDB auto-detects the layout and surfaces the partition columns as regular fields:

```
events/year=2026/month=04/part-0001.parquet
events/year=2026/month=05/part-0002.parquet
events/year=2025/month=12/part-0003.parquet
```

```python
class Event(models.Model):
    id = models.IntegerField(primary_key=True)
    name = models.TextField()
    year = models.IntegerField()      # partition column
    month = models.CharField(...)     # partition column

    objects = DuckDBManager()

    class Meta:
        managed = False

Event.objects.from_parquet(
    "s3://bucket/events/**/*.parquet",
).filter(year=2026, month="04")
```

ORM filters on partition columns behave like filters on any other field, and DuckDB prunes unscanned partitions at the scan level — no Python-side enumeration.

The `hive_partitioning` option is auto-detected; pass `hive_partitioning=False` to opt out (e.g. when directory names happen to look like Hive partitions but should be ignored). Pass `hive_types` to override DuckDB's inferred partition column types:

```python
Event.objects.from_parquet(
    "s3://bucket/events/**/*.parquet",
    hive_types={"year": "INTEGER", "month": "VARCHAR"},
)
```

#### Querying with pattern substitution

When the manager has a `default_source` with `{placeholder}` patterns, pass keyword arguments to substitute into the pattern:

```python
# Substitution — fills the {region} placeholder
SensorReading.objects.from_parquet(region="us-east")
# -> read_parquet('warehouse/sensors/us-east/*.parquet')
```

All placeholders must be filled. Missing or extra parameters raise `TypeError`:

```python
SensorReading.objects.from_parquet()
# -> TypeError: Pass at least one file path or substitution parameter.

SensorReading.objects.from_parquet(region="us-east", year=2026)
# -> TypeError: Unknown substitution parameter(s): 'year'
```

Positional arguments bypass the default pattern entirely — the caller takes full control of which files to query.

#### Composable with the ORM

Once the source is set, all standard queryset operations work: `.filter()`, `.order_by()`, `.values()`, `.aggregate()`, slicing, `.count()`, `.exists()`, and async iteration.

```python
SensorReading.objects.from_parquet(region="us-east").filter(
    timestamp__gte="2026-01-01",
).values("device_id").annotate(
    avg_temp=models.Avg("temperature")
).order_by("-avg_temp")[:10]
```

#### Read-only by design

External file sources do not support row-level writes. `INSERT`, `UPDATE`, and `DELETE` on a source-backed queryset raise `NotSupportedError`:

```python
SensorReading.objects.from_parquet(region="us-east").delete()
# -> NotSupportedError: DELETE is not supported on external data sources.
```

#### Writing a queryset back to Parquet

`to_parquet(path, **options)` compiles the queryset to SQL and writes the result to a single Parquet file via DuckDB's `COPY ... TO`. Filtering, ordering, and column selection are preserved.

```python
# Filter out one project's events and rewrite the file.
(SensorReading.objects
 .from_parquet(region="us-east")
 .exclude(device_id=42)
 .to_parquet("data/cleaned.parquet", compression="zstd"))

# Compact several chunk files into a single ordered output.
(SensorReading.objects
 .from_parquet("data/chunks/2026-04-19/*.parquet")
 .order_by("timestamp")
 .to_parquet("data/2026-04-19.parquet", compression="zstd"))
```

Keyword options are passed through to the `COPY` clause (`compression`, `row_group_size`, etc.). The whole result is materialised in memory before being written; for streaming PostgreSQL → Parquet exports use a streaming writer such as `arro3` or `pyarrow` instead.

#### Source classes

Three source classes are provided, corresponding to DuckDB's file-reading functions:

| Class | DuckDB function | Import |
|---|---|---|
| `ParquetSource` | `read_parquet()` | `from django_duckdb.sources import ParquetSource` |
| `CsvSource` | `read_csv()` / `read_csv_auto()` | `from django_duckdb.sources import CsvSource` |
| `JsonSource` | `read_json()` | `from django_duckdb.sources import JsonSource` |

Each accepts a path (string or list of strings), optional `{placeholder}` patterns, and DuckDB-specific options:

```python
ParquetSource("data/*.parquet", hive_partitioning=True)
CsvSource("data/{tenant}/export.csv", auto_detect=True)
JsonSource("logs/*.jsonl", format="newline_delimited")
```

---

## Known limitations and behavioral differences

DuckDB is not a drop-in replacement for PostgreSQL or SQLite. Every place where this backend deviates from standard Django behavior is documented below.

### No foreign key enforcement

**FK constraints are not created at the database level.** Django's application-layer FK validation still works (queryset traversal, `on_delete`, `protect`, etc.), but there is no database-level referential integrity.

**Why:** DuckDB enforces FK constraints strictly and provides no way to temporarily disable them (there is no `PRAGMA foreign_keys = OFF` equivalent). This enforcement prevents Django's `_remake_table` operation — which recreates a table under a temporary name — from completing when other tables reference it. Rather than make schema migrations unreliable, FK constraints are omitted entirely.

```python
# Application-level traversal still works:
author = Author.objects.get(pk=1)
books = author.book_set.all()

# But an invalid FK value does NOT raise DatabaseError at the DB level:
Book.objects.create(author_id=99999)  # succeeds even if author 99999 doesn't exist
```

If you need referential integrity, enforce it in your application (e.g. via model `clean()`) or use PostgreSQL.

---

### No savepoints

DuckDB has no `SAVEPOINT` syntax. Nested `transaction.atomic()` calls that would normally create a savepoint instead share the outer transaction. If the inner block raises an exception and the outer block catches it, the **entire outer transaction is rolled back**, not just the inner work.

```python
with transaction.atomic():       # begins a transaction
    do_something()
    try:
        with transaction.atomic():   # would be a savepoint on Postgres/SQLite
            may_fail()               # if this raises, the outer tx is gone too
    except Exception:
        pass                         # catching the error does not save outer tx
    do_more()                        # this runs but may find an empty DB
```

`transaction.atomic(savepoint=False)` is the explicit way to opt into this behavior on other backends. On DuckDB it is always the case for nested blocks.

---

### No SELECT FOR UPDATE

`queryset.select_for_update()` raises `NotSupportedError`. DuckDB is an embedded database with no concurrent-writer model, so row-level locking does not apply.

---

### Timezones and aware datetimes

DuckDB stores `TIMESTAMP` without timezone information, but the backend implements full timezone-aware datetime support using DuckDB's `AT TIME ZONE` operator and its bundled ICU extension (which enables IANA timezone names such as `America/New_York`).

**How it works:**

- Timezone-aware `datetime` values are converted to UTC before storage. Reading them back restores the UTC timezone.
- `USE_TZ = True` is fully supported: `__date` and `__time` lookups, `TruncDate`, `TruncHour`, and all `Extract*` functions shift values to the correct timezone before operating.
- `USE_TZ = False` is also supported. Timezone-aware `datetime` objects are rejected with `ValueError` in that mode.

**Requirement:** The ICU extension must be available (it is bundled and auto-loaded in DuckDB 1.x). An `ImproperlyConfigured` error is raised at connection time if `USE_TZ = True` and ICU is absent.

**Remaining limitation:** `TIMESTAMP` columns have no explicit timezone stored in the schema. The backend always interprets stored values as UTC. If you read the database file with another tool that does not apply the same UTC convention, values will appear as naive local times.

---

### Transaction error recovery

When a SQL statement fails inside a DuckDB transaction, DuckDB **automatically rolls back the transaction** and returns to autocommit mode. (Which errors do this differs between DuckDB versions — see [DuckDB version support](#duckdb-version-support).) PostgreSQL instead keeps the transaction open in an error state until you issue a `ROLLBACK`.

This backend silently rolls back and resumes rather than letting Django raise `TransactionManagementError` ("You can't execute queries until the end of the 'atomic' block"). Code that catches an exception inside `atomic()` and continues querying will find a new, empty transaction rather than the broken one.

```python
with transaction.atomic():
    Model.objects.create(value="good")
    try:
        Model.objects.create(value=None)  # violates NOT NULL
    except IntegrityError:
        pass
    # On Postgres: TransactionManagementError is raised here.
    # On DuckDB:   a new transaction started; the "good" row was lost.
    Model.objects.create(value="also good")  # succeeds, but first row is gone
```

---

### NOW() is frozen at transaction start time

`django.db.models.functions.Now()` maps to DuckDB's `NOW()` / `CURRENT_TIMESTAMP`, which returns the **transaction start time** — the same value for every statement in the same transaction. PostgreSQL has `STATEMENT_TIMESTAMP()` which advances per statement; DuckDB has no equivalent.

Code that calls `Now()` twice in the same atomic block and expects the second value to be greater than the first will see equal values.

---

### Auto-increment via sequences

Auto fields use DuckDB sequences rather than an `IDENTITY` column type:

```sql
CREATE SEQUENCE "myapp_mymodel_id_seq";
CREATE TABLE "myapp_mymodel" (
    "id" bigint DEFAULT nextval('myapp_mymodel_id_seq') NOT NULL PRIMARY KEY,
    ...
);
```

**Consequences:**

- `manage.py sqlmigrate` output starts with `CREATE SEQUENCE` before `CREATE TABLE`.
- **Sequences cannot be reset after `flush` on DuckDB 1.x.** `manage.py flush` deletes all rows but post-flush PKs continue from the last sequence value rather than restarting at 1. `ALTER SEQUENCE … RESTART` is not implemented on 1.x, and `DROP SEQUENCE CASCADE` would also drop the referencing table, so `supports_sequence_reset = False` there. DuckDB 2.0's `setval()` lifts this — see [DuckDB version support](#duckdb-version-support).
- `connection.ops.last_insert_id()` relies on `RETURNING id` (via `can_return_columns_from_insert`), not `cursor.lastrowid`.

---

### Column removal rebuilds the table

DuckDB has a bug ([duckdb/duckdb#17015](https://github.com/duckdb/duckdb/issues/17015)) where `ALTER TABLE DROP COLUMN` fails inside a transaction even after related indexes are dropped in the same transaction. DuckDB's catalog still reports the index dependency. To work around this, `remove_field()` always rebuilds the table using `_remake_table` (the same strategy the SQLite backend uses for unsupported operations).

`can_alter_table_drop_column = False`.

Dropping a column is slower than on PostgreSQL: a new table is created, all data is copied, and the old table is dropped. For large tables this is a significant operation.

---

### No partial indexes

`supports_partial_indexes = False`. Adding a `condition=` argument to `Meta.indexes` raises `NotSupportedError`.

---

### LIKE is case-sensitive

DuckDB's `LIKE` is case-sensitive. The `icontains`, `istartswith`, and `iendswith` lookups use DuckDB's `ILIKE` operator instead, which works correctly.

`has_case_insensitive_like = False`.

---

### No regex backreferences

DuckDB uses the RE2 regex engine, which does not support backreferences (`\1`, `\2`, …), lookahead, or lookbehind assertions. The `__regex` and `__iregex` lookups will raise an error or silently mismatch if the pattern uses these features.

`supports_regex_backreferencing = False`.

---

### JSON field behavior

JSON fields use DuckDB's native `JSON` type. Most lookups work, with the following caveats:

**Extraction always returns VARCHAR, not native types.** `json_extract_string()` returns a string for every value. Filtering on a JSON numeric value or ordering by one uses lexicographic (string) ordering rather than numeric ordering.

```python
# Works correctly:
MyModel.objects.filter(data__name="Alice")

# May produce wrong results for numeric JSON values:
MyModel.objects.filter(data__count__gt=5)  # compares strings: "9" > "10" is True
MyModel.objects.order_by("data__score")    # lexicographic order
```

**`__contains` is not supported.** DuckDB has no equivalent of PostgreSQL's `@>` JSON containment operator. `queryset.filter(data__contains={"key": "value"})` raises `NotSupportedError`. `supports_json_field_contains = False`.

**CASE WHEN for JSON null.** Filtering `field__key=None` is handled via a `CASE WHEN json_type(...) = 'NULL' THEN 'null' ...` expression. Updating a JSON field where a key is null inside a `Case/When` expression is not fully supported.

---

### Decimal arithmetic returns float

DuckDB returns `DOUBLE` (Python `float`) when a `DECIMAL` column is involved in arithmetic with an integer. Code that annotates with decimal expressions and then compares to `Decimal` objects may encounter floating-point imprecision.

```python
# May return float 3.3333333333333335 instead of Decimal("3.33"):
Product.objects.annotate(unit=F("total_price") / 3).first().unit
```

---

### ON CONFLICT requires a composite unique constraint

`bulk_create(..., update_conflicts=True, unique_fields=["a", "b"])` generates `ON CONFLICT (a, b) DO UPDATE SET ...`. DuckDB requires that the listed columns form a **single composite unique constraint or index**. Two separate single-column unique constraints on `a` and `b` do not satisfy this requirement.

```python
class MyModel(models.Model):
    a = models.IntegerField(unique=True)   # separate unique constraint
    b = models.IntegerField(unique=True)   # separate unique constraint

# Fails on DuckDB — there is no composite unique constraint on (a, b):
MyModel.objects.bulk_create(objs, update_conflicts=True,
                             unique_fields=["a", "b"], update_fields=["c"])

# Fix: add a composite constraint:
class Meta:
    constraints = [UniqueConstraint(fields=["a", "b"], name="mymodel_a_b_uniq")]
```

---

### Stored generated columns not supported

DuckDB 1.x supports `VIRTUAL` generated columns but not `STORED` generated columns.

`supports_stored_generated_columns = False`, `supports_virtual_generated_columns = True`.

---

### No database collations

DuckDB does not support database-level or column-level collations. `Meta.ordering` by case-insensitive string fields falls back to byte-order comparison.

---

### Hash functions

DuckDB provides `MD5`, `SHA1`, and `SHA256` but not `SHA224`, `SHA384`, or `SHA512`. Using `django.db.models.functions.SHA224`, `SHA384`, or `SHA512` raises `OperationalError`.

---

### Float-to-string casting

DuckDB formats whole-number floats with a trailing decimal point: `4.0` → `'4.0'`. PostgreSQL formats the same value as `'4'`. Code that converts a float annotation to a string and compares to an integer-formatted string will see a discrepancy.

---

### Single connection per file

DuckDB allows only one writer connection per file at a time. `test_db_allows_multiple_connections = False`. Configuring two `DATABASES` entries pointing to the same `.duckdb` file will cause the second connection to block or fail.

DuckDB 2.0's Quack protocol lifts this by putting one server in front of the file — see [Client/server mode](#clientserver-mode-quack-experimental), which is for testing only until Quack can bind parameters.

---

### `BEGIN` does not appear in the query log

The backend calls `connection.begin()` via the DuckDB native Python API rather than executing a `BEGIN` SQL statement. As a result:

- `BEGIN` is absent from `connection.queries` (even with `DEBUG = True`).
- `assertNumQueries(N)` counts INSERT/SELECT/COMMIT but not BEGIN; tests that count BEGIN explicitly will see N−1.
- `manage.py` `--verbosity=3` SQL output will not show `BEGIN`.

---

### Schema introspection limitations

DuckDB does not preserve column lengths in its catalog views. `inspectdb` and schema introspection return less specific types:

| Django field type | Introspected as |
|---|---|
| `CharField(max_length=N)` | `TextField` |
| `CharField(max_length=None)` | `TextField` |
| `SlugField`, `EmailField`, `URLField`, `FileField`, `FilePathField` | `TextField` |
| `GenericIPAddressField` | `TextField` |
| `AutoField` | `IntegerField` |
| `BigAutoField` | `BigIntegerField` |
| `SmallAutoField` | `SmallIntegerField` |
| `PositiveIntegerField` | `IntegerField` |
| `PositiveBigIntegerField` | `BigIntegerField` |
| `PositiveSmallIntegerField` | `SmallIntegerField` |
| `DurationField` | `BigIntegerField` |

Additional introspection limitations:

- **No FK detection:** `inspectdb` shows foreign-key columns as plain integer fields because no FK constraints exist at the DB level.
- **CHECK constraint names not preserved:** DuckDB auto-generates names like `{table}_{col}_check`; user-specified names are discarded.
- **UNIQUE constraint names not preserved:** DuckDB may merge or rename unique constraints.
- **No index ordering:** The catalog does not expose ASC/DESC per index column. `supports_index_column_ordering = False`.

---

## Emulated features

The following Django features work but are implemented differently from a native SQL database:

| Feature | Implementation |
|---|---|
| Auto-increment PK | `CREATE SEQUENCE` + `DEFAULT nextval('seq')` |
| `DurationField` | Stored as `BIGINT` microseconds; converted in Python |
| `BinaryField` | Stored as DuckDB `BLOB` |
| JSON null lookups | `CASE WHEN json_type(...) = 'NULL' THEN 'null' END` |
| JSON key lookups | `json_extract_string(col, '$.key')` — returns VARCHAR |
| `__iexact`, `__icontains` etc. | Use `ILIKE` (DuckDB native) |
| `__regex`, `__iregex` | `regexp_matches(col, pat)` via RE2 (no backreferences) |
| Bitwise XOR (`^`) | `xor(a, b)` (DuckDB uses `^` for power) |
| Power (`**`) | `a ^ b` (DuckDB syntax) |
| `LIMIT … OFFSET` with no limit | `OFFSET N` only (DuckDB rejects `LIMIT -1`) |

---

## Supported features summary

| Feature | Status |
|---|---|
| `transaction.atomic()` | Supported (no savepoints) |
| DDL rollback | Supported |
| Savepoints | **Not supported** |
| Foreign key DB constraints | **Not supported** (app-layer only) |
| `select_for_update()` | **Not supported** |
| `RETURNING` (insert / bulk insert) | Supported |
| `ON CONFLICT` (upsert) | Supported (composite unique target required) |
| Window functions / `OVER` | Supported |
| `DISTINCT ON` | Supported |
| Aggregate `FILTER` clause | Supported |
| `JSONField` | Supported (VARCHAR extraction, no `__contains`) |
| Dynamic data sources (`from_parquet` / `from_csv` / `from_json`) | Supported (read-only) |
| Parquet write (`to_parquet`) | Supported (`COPY ... TO`, in-memory) |
| `UUIDField` | Supported (native type) |
| `BooleanField` | Supported (native type) |
| `DecimalField` | Supported (division may return float) |
| `DurationField` | Emulated (BIGINT microseconds) |
| Partial indexes | **Not supported** |
| Stored generated columns | **Not supported** |
| Virtual generated columns | Supported |
| Database collations | **Not supported** |
| Timezone-aware datetimes | Supported (`AT TIME ZONE` via ICU; stored as UTC-naive `TIMESTAMP`) |
| Regex backreferences | **Not supported** (RE2 engine) |
| SHA224 / SHA384 / SHA512 | **Not supported** |
| Sequence reset after flush | Supported on DuckDB 2.0+ (`setval()`); **not supported** on 1.x |
| `inspectdb` FK detection | **Not supported** |
| VARCHAR(n) length in catalog | **Not supported** |
| `assertNumQueries` counts BEGIN | **Not supported** |

---

## Running Django's test suite

The repository ships a test runner that clones the matching Django source and executes the official test suite:

```bash
# Single module
uv run python runtests.py --settings=tests.test_settings_duckdb basic

# Multiple modules
uv run python runtests.py --settings=tests.test_settings_duckdb \
    basic queries lookup migrations schema aggregation model_fields

# Compare against SQLite baseline
uv run python runtests.py --settings=tests.test_settings_sqlite basic
uv run python runtests.py --settings=tests.test_settings_duckdb basic
```

`--quack` runs the suite in [client/server mode](#clientserver-mode-quack-experimental)
instead: it starts a Quack server in a child process, points
`tests.test_settings_quack` at it and stops it afterwards. Quack needs DuckDB
2.0.

```bash
uv run python runtests.py --quack basic
```

The lockfile pins DuckDB 2.0. To run the suite against 1.x instead, install
it over the locked version and run the same commands:

```bash
uv pip install "duckdb~=1.5.0"
```
