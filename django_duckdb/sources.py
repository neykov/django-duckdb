"""
Source classes for DuckDB external file queries.

Each source is a value object that holds a file path (or list of paths) and
DuckDB-specific options, and generates the table function call used in the
FROM clause.
"""

import re


def _escape(path):
    """Escape a file path for DuckDB SQL string literals."""
    return path.replace("'", "''")


def _format_path_expr(paths):
    """Format a path or list of paths as a DuckDB expression."""
    if len(paths) == 1:
        return "'%s'" % _escape(paths[0])
    quoted = ", ".join("'%s'" % _escape(p) for p in paths)
    return "[%s]" % quoted


def _format_value(v):
    """Format a Python value as a DuckDB SQL literal."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return "'%s'" % v.replace("'", "''")
    return str(v)


def _collect_parameters(paths):
    """Collect all {placeholder} names from a list of path patterns."""
    params = set()
    for p in paths:
        params.update(re.findall(r"\{(\w+)\}", p))
    return params


def _validate_and_resolve(paths, parameters, kwargs):
    """Validate substitution kwargs against known parameters, return resolved paths."""
    missing = parameters - set(kwargs)
    extra = set(kwargs) - parameters
    if missing:
        names = ", ".join("'%s'" % n for n in sorted(missing))
        raise TypeError("Missing substitution parameter(s): %s" % names)
    if extra:
        names = ", ".join("'%s'" % n for n in sorted(extra))
        raise TypeError("Unknown substitution parameter(s): %s" % names)
    return [p.format_map({k: str(v) for k, v in kwargs.items()}) for p in paths]


class ParquetSource:
    """Represents a ``read_parquet()`` table function call."""

    def __init__(self, path, hive_partitioning=None, **options):
        # ``hive_partitioning=None`` means "let DuckDB decide" (it
        # auto-detects ``key=value`` directory layouts).  Pass True to
        # force on, False to opt out — both are emitted into the SQL.
        self.paths = [path] if isinstance(path, str) else list(path)
        self.hive_partitioning = hive_partitioning
        self.options = options
        self.parameters = _collect_parameters(self.paths)

    def resolve(self, **kwargs):
        resolved = _validate_and_resolve(self.paths, self.parameters, kwargs)
        return ParquetSource(
            resolved[0] if len(resolved) == 1 else resolved,
            hive_partitioning=self.hive_partitioning,
            **self.options,
        )

    def as_sql(self):
        path_expr = _format_path_expr(self.paths)
        opts = dict(self.options)
        if self.hive_partitioning is not None:
            opts["hive_partitioning"] = self.hive_partitioning
        if not opts:
            return "read_parquet(%s)" % path_expr
        parts = ", ".join(
            "%s=%s" % (k, _format_value(v)) for k, v in opts.items()
        )
        return "read_parquet(%s, %s)" % (path_expr, parts)


class CsvSource:
    """Represents a ``read_csv()`` or ``read_csv_auto()`` table function call."""

    def __init__(self, path, **options):
        self.paths = [path] if isinstance(path, str) else list(path)
        self.options = options
        self.parameters = _collect_parameters(self.paths)

    def resolve(self, **kwargs):
        resolved = _validate_and_resolve(self.paths, self.parameters, kwargs)
        return CsvSource(
            resolved[0] if len(resolved) == 1 else resolved,
            **self.options,
        )

    def as_sql(self):
        path_expr = _format_path_expr(self.paths)
        func = "read_csv_auto" if self.options.get("auto_detect") else "read_csv"
        opts = {k: v for k, v in self.options.items() if k != "auto_detect"}
        if not opts:
            return "%s(%s)" % (func, path_expr)
        parts = ", ".join(
            "%s=%s" % (k, _format_value(v)) for k, v in opts.items()
        )
        return "%s(%s, %s)" % (func, path_expr, parts)


class JsonSource:
    """Represents a ``read_json()`` table function call."""

    def __init__(self, path, format="auto", **options):
        self.paths = [path] if isinstance(path, str) else list(path)
        self.format = format
        self.options = options
        self.parameters = _collect_parameters(self.paths)

    def resolve(self, **kwargs):
        resolved = _validate_and_resolve(self.paths, self.parameters, kwargs)
        return JsonSource(
            resolved[0] if len(resolved) == 1 else resolved,
            format=self.format,
            **self.options,
        )

    def as_sql(self):
        path_expr = _format_path_expr(self.paths)
        opts = dict(self.options)
        if self.format != "auto":
            opts["format"] = self.format
        if not opts:
            return "read_json(%s)" % path_expr
        parts = ", ".join(
            "%s=%s" % (k, _format_value(v)) for k, v in opts.items()
        )
        return "read_json(%s, %s)" % (path_expr, parts)
