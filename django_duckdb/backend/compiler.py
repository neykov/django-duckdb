"""
DuckDB-specific SQL compilers.

Overrides the FROM clause generation to support dynamic external file
sources (Parquet, CSV, JSON) set via ``DuckDBQuerySet.from_parquet()``
and friends.  Write operations on source-backed querysets are blocked.
"""

from django.db import NotSupportedError
from django.db.models.sql import compiler as django_compiler


class SQLCompiler(django_compiler.SQLCompiler):

    def get_from_clause(self):
        source = getattr(self.query, "_duckdb_source", None)
        if source is None:
            return super().get_from_clause()

        # Build FROM clause with the file source as the base table.
        table_expr = source.as_sql()
        alias = self.query.base_table
        result = [
            "%s AS %s" % (table_expr, self.connection.ops.quote_name(alias))
        ]
        params = []

        # Append any joins.
        for join_alias, join_clause in tuple(self.query.alias_map.items()):
            if join_alias == self.query.base_table:
                continue
            if not self.query.alias_refcount[join_alias]:
                continue
            clause_sql, clause_params = self.compile(join_clause)
            result.append(clause_sql)
            params.extend(clause_params)

        return result, params


_WRITE_ERROR = "%s is not supported on external data sources."


class SQLInsertCompiler(django_compiler.SQLInsertCompiler):
    def as_sql(self):
        if getattr(self.query, "_duckdb_source", None):
            raise NotSupportedError(_WRITE_ERROR % "INSERT")
        return super().as_sql()


class SQLDeleteCompiler(django_compiler.SQLDeleteCompiler):
    def as_sql(self):
        if getattr(self.query, "_duckdb_source", None):
            raise NotSupportedError(_WRITE_ERROR % "DELETE")
        return super().as_sql()


class SQLUpdateCompiler(django_compiler.SQLUpdateCompiler):
    def as_sql(self):
        if getattr(self.query, "_duckdb_source", None):
            raise NotSupportedError(_WRITE_ERROR % "UPDATE")
        return super().as_sql()


class SQLAggregateCompiler(django_compiler.SQLAggregateCompiler):
    pass
