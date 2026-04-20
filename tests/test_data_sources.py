"""
Tests for the dynamic data sources feature.

Tests source classes, DuckDBQuerySet/DuckDBManager, compiler integration,
and error handling.
"""

import json
import os
import tempfile

import django
from django.conf import settings

# Configure Django settings before anything else.
if not settings.configured:
    settings.configure(
        DATABASES={
            "default": {
                "ENGINE": "django_duckdb.backend",
                "NAME": ":memory:",
            },
        },
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
        USE_TZ=False,
        INSTALLED_APPS=[],
    )
    django.setup()

from unittest import TestCase

from django.db import NotSupportedError, connection, models
from django.test import TestCase as DjangoTestCase

from django_duckdb.models import DuckDBManager, DuckDBQuerySet
from django_duckdb.sources import CsvSource, JsonSource, ParquetSource


# ------------------------------------------------------------------ #
# Source class unit tests                                              #
# ------------------------------------------------------------------ #


class ParquetSourceTests(TestCase):

    def test_single_path(self):
        src = ParquetSource("/data/sales.parquet")
        self.assertEqual(src.as_sql(), "read_parquet('/data/sales.parquet')")

    def test_glob_path(self):
        src = ParquetSource("/data/*.parquet")
        self.assertEqual(src.as_sql(), "read_parquet('/data/*.parquet')")

    def test_multiple_paths(self):
        src = ParquetSource(["/data/a.parquet", "/data/b.parquet"])
        self.assertEqual(
            src.as_sql(),
            "read_parquet(['/data/a.parquet', '/data/b.parquet'])",
        )

    def test_hive_partitioning(self):
        src = ParquetSource("/data/*.parquet", hive_partitioning=True)
        self.assertIn("hive_partitioning=true", src.as_sql())

    def test_options(self):
        src = ParquetSource("/data/f.parquet", union_by_name=True)
        self.assertIn("union_by_name=true", src.as_sql())

    def test_escape_single_quote(self):
        src = ParquetSource("/data/it's.parquet")
        self.assertIn("it''s", src.as_sql())

    def test_resolve_single_placeholder(self):
        src = ParquetSource("/data/region_{region}/*.parquet")
        self.assertEqual(src.parameters, {"region"})
        resolved = src.resolve(region="us-east")
        self.assertEqual(
            resolved.as_sql(), "read_parquet('/data/region_us-east/*.parquet')"
        )

    def test_resolve_multiple_placeholders(self):
        src = ParquetSource("/data/{year}/{month}/*.parquet")
        resolved = src.resolve(year=2026, month="03")
        self.assertEqual(
            resolved.as_sql(), "read_parquet('/data/2026/03/*.parquet')"
        )

    def test_resolve_multiple_patterns(self):
        src = ParquetSource([
            "/data/metrics/{region}/*.parquet",
            "/data/logs/{service}/*.parquet",
        ])
        self.assertEqual(src.parameters, {"region", "service"})
        resolved = src.resolve(region="eu-west", service="api")
        self.assertEqual(
            resolved.as_sql(),
            "read_parquet(['/data/metrics/eu-west/*.parquet', "
            "'/data/logs/api/*.parquet'])",
        )

    def test_resolve_missing_parameter(self):
        src = ParquetSource("/data/region_{region}/*.parquet")
        with self.assertRaises(TypeError) as ctx:
            src.resolve()
        self.assertIn("region", str(ctx.exception))

    def test_resolve_extra_parameter(self):
        src = ParquetSource("/data/region_{region}/*.parquet")
        with self.assertRaises(TypeError) as ctx:
            src.resolve(region="us-east", year=2026)
        self.assertIn("year", str(ctx.exception))

    def test_resolve_preserves_options(self):
        src = ParquetSource(
            "/data/region_{region}/*.parquet",
            hive_partitioning=True,
            union_by_name=True,
        )
        resolved = src.resolve(region="ap-south")
        self.assertIn("hive_partitioning=true", resolved.as_sql())
        self.assertIn("union_by_name=true", resolved.as_sql())

    def test_s3_path(self):
        src = ParquetSource("s3://my-bucket/data/*.parquet")
        self.assertEqual(
            src.as_sql(), "read_parquet('s3://my-bucket/data/*.parquet')"
        )


class CsvSourceTests(TestCase):

    def test_single_path(self):
        src = CsvSource("/data/file.csv")
        self.assertEqual(src.as_sql(), "read_csv('/data/file.csv')")

    def test_auto_detect(self):
        src = CsvSource("/data/file.csv", auto_detect=True)
        self.assertEqual(src.as_sql(), "read_csv_auto('/data/file.csv')")

    def test_options(self):
        src = CsvSource("/data/file.csv", header=True, delim="|")
        sql = src.as_sql()
        self.assertTrue(sql.startswith("read_csv("))
        self.assertIn("header=true", sql)
        self.assertIn("delim='|'", sql)

    def test_auto_detect_with_other_options(self):
        src = CsvSource("/data/file.csv", auto_detect=True, header=True)
        sql = src.as_sql()
        self.assertTrue(sql.startswith("read_csv_auto("))
        self.assertIn("header=true", sql)
        self.assertNotIn("auto_detect", sql)

    def test_resolve(self):
        src = CsvSource("/data/{tenant}/export.csv")
        resolved = src.resolve(tenant="acme")
        self.assertEqual(resolved.as_sql(), "read_csv('/data/acme/export.csv')")

    def test_multiple_paths(self):
        src = CsvSource(["/data/a.csv", "/data/b.csv"])
        self.assertEqual(
            src.as_sql(), "read_csv(['/data/a.csv', '/data/b.csv'])"
        )


class JsonSourceTests(TestCase):

    def test_single_path(self):
        src = JsonSource("/data/file.json")
        self.assertEqual(src.as_sql(), "read_json('/data/file.json')")

    def test_newline_delimited(self):
        src = JsonSource("/data/file.jsonl", format="newline_delimited")
        self.assertIn("format='newline_delimited'", src.as_sql())

    def test_options(self):
        src = JsonSource("/data/file.json", maximum_depth=3)
        self.assertIn("maximum_depth=3", src.as_sql())

    def test_resolve(self):
        src = JsonSource("/data/{app}/logs.json")
        resolved = src.resolve(app="web")
        self.assertEqual(
            resolved.as_sql(), "read_json('/data/web/logs.json')"
        )

    def test_multiple_paths(self):
        src = JsonSource(["/data/a.json", "/data/b.json"])
        self.assertEqual(
            src.as_sql(), "read_json(['/data/a.json', '/data/b.json'])"
        )


# ------------------------------------------------------------------ #
# Integration tests with real DuckDB queries                          #
# ------------------------------------------------------------------ #


class _TempParquetMixin:
    """Creates temporary Parquet files for testing."""

    def _write_parquet(self, path, data_sql):
        """Use DuckDB to create a Parquet file from a SQL expression."""
        connection.cursor().execute(
            "COPY (%s) TO '%s' (FORMAT PARQUET)" % (data_sql, path)
        )

    def _write_csv(self, path, rows, header=None):
        """Write a simple CSV file."""
        import csv
        with open(path, "w", newline="") as f:
            writer = csv.writer(f)
            if header:
                writer.writerow(header)
            writer.writerows(rows)

    def _write_jsonl(self, path, records):
        """Write newline-delimited JSON."""
        with open(path, "w") as f:
            for rec in records:
                f.write(json.dumps(rec) + "\n")


class ParquetFileModel(models.Model):
    id = models.IntegerField(primary_key=True)
    name = models.TextField()
    value = models.IntegerField()

    objects = DuckDBManager()

    class Meta:
        managed = False
        app_label = "tests"


class ParquetWithDefault(models.Model):
    id = models.IntegerField(primary_key=True)
    name = models.TextField()
    value = models.IntegerField()

    objects = DuckDBManager(
        default_source=ParquetSource("/nonexistent/region_{region}/*.parquet")
    )

    class Meta:
        managed = False
        app_label = "tests"


class CsvFileModel(models.Model):
    id = models.IntegerField(primary_key=True)
    name = models.TextField()
    value = models.IntegerField()

    objects = DuckDBManager()

    class Meta:
        managed = False
        app_label = "tests"


class JsonFileModel(models.Model):
    id = models.IntegerField(primary_key=True)
    name = models.TextField()
    value = models.IntegerField()

    objects = DuckDBManager()

    class Meta:
        managed = False
        app_label = "tests"


class AutoIdParquetModel(models.Model):
    """Unmanaged model whose Parquet source has no ``id`` column.

    Django auto-adds a ``BigAutoField`` PK named ``id``.  The Parquet file
    only has ``name`` and ``value`` columns, so the default SELECT must
    skip the auto-created PK.
    """

    name = models.TextField()
    value = models.IntegerField()

    objects = DuckDBManager()

    class Meta:
        managed = False
        app_label = "tests"


class HivePartitionedModel(models.Model):
    """Fields include the hive-partition columns year/month."""

    id = models.IntegerField(primary_key=True)
    name = models.TextField()
    year = models.IntegerField()
    month = models.CharField(max_length=2)

    objects = DuckDBManager()

    class Meta:
        managed = False
        app_label = "tests"


class ParquetQueryTests(DjangoTestCase, _TempParquetMixin):
    """Test querying Parquet files through the ORM."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.parquet_path = os.path.join(self.tmpdir, "test.parquet")
        self._write_parquet(
            self.parquet_path,
            "SELECT * FROM (VALUES (1, 'alice', 10), (2, 'bob', 20), "
            "(3, 'charlie', 30)) AS t(id, name, value)",
        )

    def test_basic_query(self):
        qs = ParquetFileModel.objects.from_parquet(self.parquet_path)
        results = list(qs.order_by("id"))
        self.assertEqual(len(results), 3)
        self.assertEqual(results[0].name, "alice")
        self.assertEqual(results[2].value, 30)

    def test_filter(self):
        qs = ParquetFileModel.objects.from_parquet(self.parquet_path)
        results = list(qs.filter(value__gte=20).order_by("id"))
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0].name, "bob")

    def test_order_by(self):
        qs = ParquetFileModel.objects.from_parquet(self.parquet_path)
        results = list(qs.order_by("-value"))
        self.assertEqual(results[0].name, "charlie")

    def test_slicing(self):
        qs = ParquetFileModel.objects.from_parquet(self.parquet_path)
        results = list(qs.order_by("id")[:2])
        self.assertEqual(len(results), 2)

    def test_values(self):
        qs = ParquetFileModel.objects.from_parquet(self.parquet_path)
        results = list(qs.values("name").order_by("name"))
        self.assertEqual(results[0], {"name": "alice"})

    def test_values_list(self):
        qs = ParquetFileModel.objects.from_parquet(self.parquet_path)
        results = list(qs.values_list("name", flat=True).order_by("name"))
        self.assertEqual(results, ["alice", "bob", "charlie"])

    def test_aggregate(self):
        from django.db.models import Sum
        qs = ParquetFileModel.objects.from_parquet(self.parquet_path)
        result = qs.aggregate(total=Sum("value"))
        self.assertEqual(result["total"], 60)

    def test_count(self):
        qs = ParquetFileModel.objects.from_parquet(self.parquet_path)
        self.assertEqual(qs.count(), 3)

    def test_exists(self):
        qs = ParquetFileModel.objects.from_parquet(self.parquet_path)
        self.assertTrue(qs.exists())
        self.assertFalse(qs.filter(value__gt=100).exists())

    def test_first(self):
        qs = ParquetFileModel.objects.from_parquet(self.parquet_path)
        obj = qs.order_by("id").first()
        self.assertEqual(obj.name, "alice")

    def test_multiple_files(self):
        path2 = os.path.join(self.tmpdir, "test2.parquet")
        self._write_parquet(
            path2,
            "SELECT * FROM (VALUES (4, 'dave', 40), (5, 'eve', 50)) "
            "AS t(id, name, value)",
        )
        qs = ParquetFileModel.objects.from_parquet(
            self.parquet_path, path2
        )
        self.assertEqual(qs.count(), 5)

    def test_glob_pattern(self):
        path2 = os.path.join(self.tmpdir, "test2.parquet")
        self._write_parquet(
            path2,
            "SELECT * FROM (VALUES (4, 'dave', 40)) AS t(id, name, value)",
        )
        glob = os.path.join(self.tmpdir, "*.parquet")
        qs = ParquetFileModel.objects.from_parquet(glob)
        self.assertEqual(qs.count(), 4)

    def test_queryset_chaining(self):
        qs = (
            ParquetFileModel.objects
            .from_parquet(self.parquet_path)
            .filter(value__gte=10)
            .filter(value__lte=20)
            .order_by("id")
        )
        results = list(qs)
        self.assertEqual(len(results), 2)


class CsvQueryTests(DjangoTestCase, _TempParquetMixin):
    """Test querying CSV files through the ORM."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.csv_path = os.path.join(self.tmpdir, "test.csv")
        self._write_csv(
            self.csv_path,
            [(1, "alice", 10), (2, "bob", 20)],
            header=["id", "name", "value"],
        )

    def test_basic_csv_query(self):
        qs = CsvFileModel.objects.from_csv(self.csv_path, auto_detect=True)
        results = list(qs.order_by("id"))
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0].name, "alice")

    def test_csv_filter(self):
        qs = CsvFileModel.objects.from_csv(self.csv_path, auto_detect=True)
        results = list(qs.filter(value__gte=20))
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].name, "bob")


class JsonQueryTests(DjangoTestCase, _TempParquetMixin):
    """Test querying JSON files through the ORM."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.json_path = os.path.join(self.tmpdir, "test.jsonl")
        self._write_jsonl(
            self.json_path,
            [
                {"id": 1, "name": "alice", "value": 10},
                {"id": 2, "name": "bob", "value": 20},
            ],
        )

    def test_basic_json_query(self):
        qs = JsonFileModel.objects.from_json(
            self.json_path, format="newline_delimited"
        )
        results = list(qs.order_by("id"))
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0].name, "alice")

    def test_json_filter(self):
        qs = JsonFileModel.objects.from_json(
            self.json_path, format="newline_delimited"
        )
        results = list(qs.filter(name="bob"))
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].value, 20)


# ------------------------------------------------------------------ #
# Substitution tests                                                   #
# ------------------------------------------------------------------ #


class SubstitutionTests(DjangoTestCase, _TempParquetMixin):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        region_dir = os.path.join(self.tmpdir, "region_us-east")
        os.makedirs(region_dir)
        self.parquet_path = os.path.join(region_dir, "data.parquet")
        self._write_parquet(
            self.parquet_path,
            "SELECT * FROM (VALUES (1, 'alice', 10), (2, 'bob', 20)) "
            "AS t(id, name, value)",
        )

    def test_substitution_query(self):
        src = ParquetSource(
            os.path.join(self.tmpdir, "region_{region}/*.parquet")
        )
        qs = DuckDBQuerySet(model=ParquetFileModel, using="default")
        qs._default_source = src
        results = list(qs.from_parquet(region="us-east").order_by("id"))
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0].name, "alice")


# ------------------------------------------------------------------ #
# Error handling tests                                                 #
# ------------------------------------------------------------------ #


class ErrorHandlingTests(TestCase):

    def test_positional_with_options(self):
        # Positional args are paths; keyword args are DuckDB read options.
        qs = DuckDBQuerySet(model=ParquetFileModel, using="default")
        result = qs.from_parquet("some/path.parquet", hive_partitioning=True)
        self.assertIn("hive_partitioning=true", result._duckdb_source.as_sql())

    def test_no_arguments(self):
        qs = DuckDBQuerySet(model=ParquetFileModel, using="default")
        with self.assertRaises(TypeError) as ctx:
            qs.from_parquet()
        self.assertIn("at least one", str(ctx.exception))

    def test_keyword_without_default_source(self):
        qs = DuckDBQuerySet(model=ParquetFileModel, using="default")
        with self.assertRaises(TypeError) as ctx:
            qs.from_parquet(region="us-east")
        self.assertIn("default_source", str(ctx.exception))

    def test_missing_substitution_parameter(self):
        src = ParquetSource("/data/{region}/{year}/*.parquet")
        qs = DuckDBQuerySet(model=ParquetFileModel, using="default")
        qs._default_source = src
        with self.assertRaises(TypeError) as ctx:
            qs.from_parquet(region="us-east")
        self.assertIn("year", str(ctx.exception))

    def test_extra_substitution_parameter(self):
        src = ParquetSource("/data/{region}/*.parquet")
        qs = DuckDBQuerySet(model=ParquetFileModel, using="default")
        qs._default_source = src
        with self.assertRaises(TypeError) as ctx:
            qs.from_parquet(region="us-east", year=2026)
        self.assertIn("year", str(ctx.exception))


# ------------------------------------------------------------------ #
# Write-blocking tests                                                 #
# ------------------------------------------------------------------ #


class WriteBlockingTests(DjangoTestCase, _TempParquetMixin):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.parquet_path = os.path.join(self.tmpdir, "test.parquet")
        self._write_parquet(
            self.parquet_path,
            "SELECT * FROM (VALUES (1, 'alice', 10)) AS t(id, name, value)",
        )

    def test_delete_blocked(self):
        qs = ParquetFileModel.objects.from_parquet(self.parquet_path)
        with self.assertRaises(NotSupportedError):
            qs.delete()

    def test_update_blocked(self):
        qs = ParquetFileModel.objects.from_parquet(self.parquet_path)
        with self.assertRaises(NotSupportedError):
            qs.update(value=99)


# ------------------------------------------------------------------ #
# Queryset clone tests                                                 #
# ------------------------------------------------------------------ #


class QuerySetCloneTests(TestCase):

    def test_clone_preserves_source(self):
        qs = DuckDBQuerySet(model=ParquetFileModel, using="default")
        qs._duckdb_source = ParquetSource("/data/test.parquet")
        clone = qs._clone()
        self.assertIsNotNone(clone._duckdb_source)
        self.assertEqual(
            clone._duckdb_source.as_sql(),
            "read_parquet('/data/test.parquet')",
        )

    def test_clone_preserves_default_source(self):
        qs = DuckDBQuerySet(model=ParquetFileModel, using="default")
        qs._default_source = ParquetSource("/data/region_{region}/*.parquet")
        clone = qs._clone()
        self.assertIsNotNone(clone._default_source)
        self.assertEqual(clone._default_source.parameters, {"region"})

    def test_filter_preserves_source(self):
        qs = DuckDBQuerySet(model=ParquetFileModel, using="default")
        qs._duckdb_source = ParquetSource("/data/test.parquet")
        filtered = qs.filter(value__gte=10)
        self.assertIsNotNone(filtered._duckdb_source)


class ToParquetTests(DjangoTestCase, _TempParquetMixin):
    """Test writing querysets back to Parquet via COPY ... TO."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.src_path = os.path.join(self.tmpdir, "src.parquet")
        self._write_parquet(
            self.src_path,
            "SELECT * FROM (VALUES (1, 'alice', 10), (2, 'bob', 20), "
            "(3, 'charlie', 30)) AS t(id, name, value)",
        )

    def _read_parquet_rows(self, path):
        cursor = connection.cursor()
        cursor.execute("SELECT id, name, value FROM read_parquet('%s') ORDER BY id" % path)
        return cursor.fetchall()

    def test_basic_write(self):
        out = os.path.join(self.tmpdir, "out.parquet")
        ParquetFileModel.objects.from_parquet(self.src_path).to_parquet(out)
        self.assertTrue(os.path.exists(out))
        rows = self._read_parquet_rows(out)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0][1], "alice")

    def test_filter_then_write(self):
        out = os.path.join(self.tmpdir, "filtered.parquet")
        (ParquetFileModel.objects
         .from_parquet(self.src_path)
         .exclude(name="bob")
         .to_parquet(out))
        rows = self._read_parquet_rows(out)
        self.assertEqual([r[1] for r in rows], ["alice", "charlie"])

    def test_order_then_write(self):
        out = os.path.join(self.tmpdir, "ordered.parquet")
        (ParquetFileModel.objects
         .from_parquet(self.src_path)
         .order_by("-value")
         .to_parquet(out))
        cursor = connection.cursor()
        # Read back in physical row order to confirm ORDER BY was preserved.
        cursor.execute("SELECT value FROM read_parquet('%s')" % out)
        values = [row[0] for row in cursor.fetchall()]
        self.assertEqual(values, [30, 20, 10])

    def test_compression_option(self):
        out = os.path.join(self.tmpdir, "zstd.parquet")
        ParquetFileModel.objects.from_parquet(self.src_path).to_parquet(
            out, compression="zstd"
        )
        # Inspect the file metadata to confirm compression codec.
        cursor = connection.cursor()
        cursor.execute(
            "SELECT DISTINCT compression FROM parquet_metadata('%s')" % out
        )
        codecs = [row[0].upper() for row in cursor.fetchall()]
        self.assertIn("ZSTD", codecs)

    def test_compaction_pattern(self):
        # Mirrors GlitchTip's _compact_org_date: merge multiple chunk files
        # into a single ordered output.
        path2 = os.path.join(self.tmpdir, "src2.parquet")
        self._write_parquet(
            path2,
            "SELECT * FROM (VALUES (4, 'dave', 40), (5, 'eve', 50)) "
            "AS t(id, name, value)",
        )
        out = os.path.join(self.tmpdir, "compacted.parquet")
        (ParquetFileModel.objects
         .from_parquet(self.src_path, path2)
         .order_by("id")
         .to_parquet(out, compression="zstd"))
        rows = self._read_parquet_rows(out)
        self.assertEqual(len(rows), 5)
        self.assertEqual([r[0] for r in rows], [1, 2, 3, 4, 5])

    def test_path_with_single_quote(self):
        out = os.path.join(self.tmpdir, "it's.parquet")
        ParquetFileModel.objects.from_parquet(self.src_path).to_parquet(out)
        self.assertTrue(os.path.exists(out))

    def test_path_must_be_string(self):
        qs = ParquetFileModel.objects.from_parquet(self.src_path)
        with self.assertRaises(TypeError):
            qs.to_parquet(None)

    def test_manager_shortcut(self):
        out = os.path.join(self.tmpdir, "via_manager.parquet")
        ParquetFileModel.objects.from_parquet(self.src_path).to_parquet(out)
        self.assertTrue(os.path.exists(out))

    def test_skips_auto_created_pk_on_source_backed_model(self):
        # Model's declared columns (name, value) exist in the Parquet, but
        # Django auto-adds an ``id`` BigAutoField which does not.  A naive
        # SELECT * would ask DuckDB to bind a non-existent column.
        src = os.path.join(self.tmpdir, "no_id.parquet")
        self._write_parquet(
            src,
            "SELECT * FROM (VALUES ('alice', 10), ('bob', 20)) AS t(name, value)",
        )
        out = os.path.join(self.tmpdir, "no_id_out.parquet")
        AutoIdParquetModel.objects.from_parquet(src).order_by("value").to_parquet(out)
        cursor = connection.cursor()
        cursor.execute(
            "SELECT name, value FROM read_parquet('%s') ORDER BY value" % out
        )
        self.assertEqual(cursor.fetchall(), [("alice", 10), ("bob", 20)])

    def test_explicit_values_overrides_auto_skip(self):
        # If the caller narrowed the SELECT explicitly, respect that.
        src = os.path.join(self.tmpdir, "no_id2.parquet")
        self._write_parquet(
            src,
            "SELECT * FROM (VALUES ('alice', 10), ('bob', 20)) AS t(name, value)",
        )
        out = os.path.join(self.tmpdir, "only_names.parquet")
        (AutoIdParquetModel.objects
         .from_parquet(src)
         .values("name")
         .to_parquet(out))
        cursor = connection.cursor()
        cursor.execute("SELECT * FROM read_parquet('%s')" % out)
        col_names = [d[0] for d in cursor.description]
        self.assertEqual(col_names, ["name"])


# ------------------------------------------------------------------ #
# Hive partitioning passthrough                                        #
# ------------------------------------------------------------------ #


class HivePartitioningTests(DjangoTestCase, _TempParquetMixin):
    """
    DuckDB auto-detects Hive partitioning by default, so a plain
    ``from_parquet(glob)`` over a ``key=value`` directory tree already
    surfaces partition columns to the ORM.  These tests pin that down
    and cover the explicit opt-in / opt-out paths through ParquetSource.
    """

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        apr_dir = os.path.join(self.tmpdir, "year=2026", "month=04")
        dec_dir = os.path.join(self.tmpdir, "year=2025", "month=12")
        os.makedirs(apr_dir)
        os.makedirs(dec_dir)
        self._write_parquet(
            os.path.join(apr_dir, "data.parquet"),
            "SELECT * FROM (VALUES (1, 'alice'), (2, 'bob')) AS t(id, name)",
        )
        self._write_parquet(
            os.path.join(dec_dir, "data.parquet"),
            "SELECT * FROM (VALUES (3, 'charlie')) AS t(id, name)",
        )
        self.glob = os.path.join(self.tmpdir, "**", "*.parquet")

    def test_partition_columns_auto_detected_by_default(self):
        # No explicit hive_partitioning kwarg — DuckDB detects the
        # year=YYYY/month=MM layout and surfaces the columns.
        qs = HivePartitionedModel.objects.from_parquet(self.glob)
        rows = list(
            qs.filter(year=2026)
            .order_by("id")
            .values_list("id", "name", "year", "month")
        )
        self.assertEqual(rows, [(1, "alice", 2026, "04"), (2, "bob", 2026, "04")])

    def test_filter_on_regular_column_across_partitions(self):
        qs = HivePartitionedModel.objects.from_parquet(self.glob)
        rows = list(qs.filter(id=3).values_list("id", "name", "year", "month"))
        self.assertEqual(rows, [(3, "charlie", 2025, "12")])

    def test_explicit_true_passes_through_to_sql(self):
        # Explicit hive_partitioning=True is redundant under DuckDB's
        # auto-detect default but must still produce valid SQL with the
        # option set, for callers that prefer to be explicit.
        qs = HivePartitionedModel.objects.from_parquet(
            self.glob, hive_partitioning=True
        )
        self.assertIn("hive_partitioning=true", qs._duckdb_source.as_sql())
        rows = list(qs.filter(year=2026).values_list("id"))
        self.assertEqual(sorted(r[0] for r in rows), [1, 2])

    def test_disable_with_false_hides_partition_columns(self):
        # Opting out: DuckDB stops projecting the directory components,
        # so referencing them through the ORM raises a database error.
        from django.db import DatabaseError

        qs = HivePartitionedModel.objects.from_parquet(
            self.glob, hive_partitioning=False
        )
        self.assertIn("hive_partitioning=false", qs._duckdb_source.as_sql())
        with self.assertRaises(DatabaseError):
            list(qs.filter(year=2026))

    def test_hive_types_struct_literal(self):
        # hive_types takes a struct {col: TYPE, ...}.  The source formats
        # the dict via Python's str(), which DuckDB accepts for struct
        # literals.  Auto-detect handles partition discovery; hive_types
        # only customises how values are parsed.
        qs = HivePartitionedModel.objects.from_parquet(
            self.glob,
            hive_types={"year": "INTEGER", "month": "VARCHAR"},
        )
        self.assertIn("hive_types=", qs._duckdb_source.as_sql())
        rows = list(qs.filter(year=2025).values_list("id", "name", "year", "month"))
        self.assertEqual(rows, [(3, "charlie", 2025, "12")])


if __name__ == "__main__":
    import unittest
    unittest.main()
