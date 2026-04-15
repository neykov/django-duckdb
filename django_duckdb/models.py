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

from django.db import models

from .sources import CsvSource, JsonSource, ParquetSource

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
