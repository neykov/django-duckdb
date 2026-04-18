"""
DuckDB-specific aggregate functions.

These aggregates use SQL syntax or semantics not available in Django's
built-in aggregate library.
"""

from django.db.models import Aggregate, FloatField


class PercentileDisc(Aggregate):
    """
    PERCENTILE_DISC(fraction) WITHIN GROUP (ORDER BY expression).

    Computes the discrete percentile: returns the smallest value in the
    ordered set such that at least `fraction` of the values are <= it.

    Example::

        from django_duckdb.aggregates import PercentileDisc

        ColdSpan.objects.values("op").annotate(
            p95=PercentileDisc("duration", percentile=0.95),
        )
    """

    function = "PERCENTILE_DISC"
    template = (
        "%(function)s(%(percentile)s) WITHIN GROUP (ORDER BY %(expressions)s)"
    )
    output_field = FloatField()
    allow_distinct = False

    def __init__(self, expression, percentile, **extra):
        super().__init__(expression, percentile=percentile, **extra)

    def as_sql(self, compiler, connection, **extra_context):
        extra_context.setdefault("percentile", self.extra["percentile"])
        return super().as_sql(compiler, connection, **extra_context)
