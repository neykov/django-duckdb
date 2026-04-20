"""
DuckDB-specific queryset and manager for dynamic external file queries.

Usage::

    from django_duckdb.models import DuckDBManager
    from django_duckdb.sources import ParquetSource

    class SensorReading(models.Model):
        timestamp = models.DateTimeField()
        device_id = models.IntegerField()
        temperature = models.FloatField()

        objects = DuckDBManager(
            default_source=ParquetSource("warehouse/sensors/{region}/*.parquet")
        )

        class Meta:
            managed = False

    # Substitution into default pattern
    SensorReading.objects.from_parquet(region="us-east").filter(...)

    # Literal file paths
    SensorReading.objects.from_parquet("path/to/file.parquet").filter(...)
"""

from django.db import connections, models

from .sources import CsvSource, JsonSource, ParquetSource, _format_value

_SOURCE_CLASSES = {
    "parquet": ParquetSource,
    "csv": CsvSource,
    "json": JsonSource,
}


class DuckDBQuerySet(models.QuerySet):

    def from_parquet(self, *paths, **substitutions):
        """
        Set the Parquet file source for this query.

        Positional args: literal file paths (strings).
        Keyword args: substitution values for the default_source pattern.
        Cannot mix positional and keyword arguments.
        """
        return self._with_source("parquet", paths, substitutions)

    def from_csv(self, *paths, **substitutions):
        """Set the CSV file source for this query."""
        return self._with_source("csv", paths, substitutions)

    def from_json(self, *paths, **substitutions):
        """Set the JSON file source for this query."""
        return self._with_source("json", paths, substitutions)

    def to_parquet(self, path, **options):
        """
        Write this queryset to a Parquet file via ``COPY (...) TO``.

        Compiles the queryset to SQL and executes
        ``COPY ({sql}) TO '{path}' (FORMAT PARQUET, ...)`` on the queryset's
        database alias.  Keyword options are passed through to the COPY
        clause, e.g. ``compression="zstd"``, ``row_group_size=100_000``.

        Works on both source-backed querysets (``from_parquet(...).to_parquet()``)
        and managed-table querysets.
        """
        if not isinstance(path, str):
            raise TypeError("to_parquet() path must be a string.")

        qs = self
        source = getattr(qs, "_duckdb_source", None)
        if source is not None and not qs.query.values_select:
            # A source-backed queryset reads from an external file whose
            # columns match the model's declared fields.  Auto-created
            # primary keys (``AutoField``/``BigAutoField``) don't exist in
            # the file, so selecting them would fail at bind time.  Narrow
            # to concrete non-auto fields by default.
            real_fields = [
                f.name for f in qs.model._meta.get_fields()
                if getattr(f, "concrete", False) and not f.auto_created
            ]
            qs = qs.values(*real_fields)

        # Compile via the queryset's actual DB alias, not Query.sql_with_params()
        # which is hard-coded to DEFAULT_DB_ALIAS.
        sql, params = qs.query.get_compiler(qs.db).as_sql()

        opt_parts = ["FORMAT PARQUET"]
        for key, value in options.items():
            opt_parts.append("%s %s" % (key.upper(), _format_value(value)))

        escaped_path = path.replace("'", "''")
        copy_sql = "COPY (%s) TO '%s' (%s)" % (
            sql, escaped_path, ", ".join(opt_parts),
        )

        with connections[self.db].cursor() as cursor:
            cursor.execute(copy_sql, params)

    def _with_source(self, fmt, paths, kwargs):
        if not paths and not kwargs:
            raise TypeError(
                "Pass at least one file path or substitution parameter."
            )

        clone = self._clone()

        if paths:
            # Positional args are literal file paths.  Any remaining kwargs
            # are DuckDB read options (e.g. header=True, auto_detect=True).
            source_cls = _SOURCE_CLASSES[fmt]
            path_arg = paths[0] if len(paths) == 1 else list(paths)
            clone._duckdb_source = source_cls(path_arg, **kwargs)
        else:
            # No positional args — kwargs are substitution parameters for the
            # default_source pattern.
            default = getattr(self, "_default_source", None)
            if default is None:
                raise TypeError(
                    "Keyword arguments require a default_source with "
                    "placeholders on the manager."
                )
            clone._duckdb_source = default.resolve(**kwargs)

        return clone

    def _clone(self):
        clone = super()._clone()
        clone._duckdb_source = getattr(self, "_duckdb_source", None)
        clone._default_source = getattr(self, "_default_source", None)
        return clone

    @property
    def query(self):
        if self._deferred_filter:
            negate, args, kwargs = self._deferred_filter
            self._filter_or_exclude_inplace(negate, args, kwargs)
            self._deferred_filter = None
        q = self._query
        source = getattr(self, "_duckdb_source", None)
        if source is not None:
            q._duckdb_source = source
        return q

    @query.setter
    def query(self, value):
        if value.values_select:
            from django.db.models.query import ValuesIterable
            self._iterable_class = ValuesIterable
        self._query = value


class DuckDBManager(models.Manager):

    def __init__(self, default_source=None):
        super().__init__()
        self._default_source = default_source

    def get_queryset(self):
        qs = DuckDBQuerySet(self.model, using=self._db)
        if self._default_source is not None:
            qs._default_source = self._default_source
        return qs

    def from_parquet(self, *paths, **substitutions):
        return self.get_queryset().from_parquet(*paths, **substitutions)

    def from_csv(self, *paths, **substitutions):
        return self.get_queryset().from_csv(*paths, **substitutions)

    def from_json(self, *paths, **substitutions):
        return self.get_queryset().from_json(*paths, **substitutions)

    def to_parquet(self, path, **options):
        return self.get_queryset().to_parquet(path, **options)
