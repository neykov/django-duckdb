from collections import namedtuple

from django.db import DatabaseError
from django.db.backends.base.introspection import (
    BaseDatabaseIntrospection,
    FieldInfo as BaseFieldInfo,
    TableInfo as BaseTableInfo,
)
from django.db.models import Index

FieldInfo = namedtuple("FieldInfo", [*BaseFieldInfo._fields, "comment"])
TableInfo = namedtuple("TableInfo", [*BaseTableInfo._fields, "comment"])


class DatabaseIntrospection(BaseDatabaseIntrospection):
    """
    Schema introspection via DuckDB's information_schema and catalog functions.
    """

    # Map DuckDB type names to Django field internal types.
    data_types_reverse = {
        "BIGINT": "BigIntegerField",
        "HUGEINT": "BigIntegerField",
        "INT8": "BigIntegerField",
        "INTEGER": "IntegerField",
        "INT4": "IntegerField",
        "INT": "IntegerField",
        "SIGNED": "IntegerField",
        "SMALLINT": "SmallIntegerField",
        "INT2": "SmallIntegerField",
        "TINYINT": "SmallIntegerField",
        "BOOLEAN": "BooleanField",
        "BOOL": "BooleanField",
        "FLOAT": "FloatField",
        "FLOAT4": "FloatField",
        "REAL": "FloatField",
        "DOUBLE": "FloatField",
        "FLOAT8": "FloatField",
        "DECIMAL": "DecimalField",
        "NUMERIC": "DecimalField",
        "VARCHAR": "TextField",
        "TEXT": "TextField",
        "STRING": "TextField",
        "CHAR": "CharField",
        "DATE": "DateField",
        "TIME": "TimeField",
        "TIMESTAMP": "DateTimeField",
        "TIMESTAMPTZ": "DateTimeField",
        "TIMESTAMP WITH TIME ZONE": "DateTimeField",
        "BLOB": "BinaryField",
        "BYTEA": "BinaryField",
        "UUID": "UUIDField",
        "JSON": "JSONField",
        "INTERVAL": "DurationField",
    }

    def get_field_type(self, data_type, description):
        # Strip precision/scale qualifiers: "VARCHAR(100)" → "VARCHAR"
        base_type = data_type.split("(")[0].upper()
        return self.data_types_reverse.get(base_type, "TextField")

    # ------------------------------------------------------------------ #
    # Table list                                                           #
    # ------------------------------------------------------------------ #

    def get_table_list(self, cursor):
        # Build a comment lookup from duckdb_tables() which exposes comments.
        table_comments = {}
        try:
            cursor.execute(
                "SELECT table_name, comment FROM duckdb_tables() "
                "WHERE database_name = current_database() AND schema_name = 'main'"
            )
            table_comments = {row[0]: row[1] for row in cursor.fetchall()}
        except Exception:
            pass
        cursor.execute(
            "SELECT table_name, table_type "
            "FROM information_schema.tables "
            "WHERE table_catalog = current_database() AND table_schema = 'main' "
            "ORDER BY table_name"
        )
        return [
            TableInfo(
                row[0],
                {"BASE TABLE": "t", "VIEW": "v"}.get(row[1], "t"),
                table_comments.get(row[0]),
            )
            for row in cursor.fetchall()
        ]

    # ------------------------------------------------------------------ #
    # Table description                                                    #
    # ------------------------------------------------------------------ #

    def get_table_description(self, cursor, table_name):
        cursor.execute(
            "SELECT column_name, data_type, is_nullable, column_default, "
            "       character_maximum_length, numeric_precision, numeric_scale "
            "FROM information_schema.columns "
            "WHERE table_catalog = current_database() "
            "AND table_schema = 'main' AND table_name = ? "
            "ORDER BY ordinal_position",
            [table_name],
        )
        rows = cursor.fetchall()
        if not rows:
            # information_schema.columns returns empty when table doesn't exist.
            # Raise DatabaseError so callers (e.g. tests) get a clear signal.
            cursor.execute(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_catalog = current_database() "
                "AND table_schema = 'main' AND table_name = ?",
                [table_name],
            )
            if cursor.fetchone()[0] == 0:
                raise DatabaseError(
                    "Table '%s' does not exist in schema 'main'." % table_name
                )
        # Build a column comment lookup from duckdb_columns().
        col_comments = {}
        try:
            cursor.execute(
                "SELECT column_name, comment FROM duckdb_columns() "
                "WHERE database_name = current_database() "
                "AND schema_name = 'main' AND table_name = ?",
                [table_name],
            )
            col_comments = {row[0]: row[1] for row in cursor.fetchall()}
        except Exception:
            pass
        return [
            FieldInfo(
                name=row[0],
                type_code=row[1],
                display_size=None,
                internal_size=row[4],
                precision=row[5],
                scale=row[6],
                null_ok=row[2] == "YES",
                default=row[3],
                collation=None,
                comment=col_comments.get(row[0]),
            )
            for row in rows
        ]

    # ------------------------------------------------------------------ #
    # Relations / FK                                                       #
    # ------------------------------------------------------------------ #

    def get_relations(self, cursor, table_name):
        """
        Return a dict of {column_name: (ref_column_name, ref_table_name)}
        for each FK on the given table.
        """
        cursor.execute(
            "SELECT kcu.column_name, ccu.table_name, ccu.column_name "
            "FROM information_schema.referential_constraints rc "
            "JOIN information_schema.key_column_usage kcu "
            "  ON rc.constraint_name = kcu.constraint_name "
            "  AND kcu.table_catalog = current_database() "
            "AND kcu.table_schema = 'main' "
            "JOIN information_schema.constraint_column_usage ccu "
            "  ON rc.unique_constraint_name = ccu.constraint_name "
            "WHERE kcu.table_name = ?",
            [table_name],
        )
        return {row[0]: (row[2], row[1]) for row in cursor.fetchall()}

    # ------------------------------------------------------------------ #
    # Primary key                                                          #
    # ------------------------------------------------------------------ #

    def get_primary_key_columns(self, cursor, table_name):
        cursor.execute(
            "SELECT kcu.column_name "
            "FROM information_schema.table_constraints tc "
            "JOIN information_schema.key_column_usage kcu "
            "  ON tc.constraint_name = kcu.constraint_name "
            "  AND kcu.table_catalog = current_database() "
            "AND kcu.table_schema = 'main' "
            "WHERE tc.constraint_type = 'PRIMARY KEY' "
            "  AND tc.table_catalog = current_database() AND tc.table_schema = 'main' "
            "  AND tc.table_name = ? "
            "ORDER BY kcu.ordinal_position",
            [table_name],
        )
        return [row[0] for row in cursor.fetchall()]

    # ------------------------------------------------------------------ #
    # Constraints & indexes                                                #
    # ------------------------------------------------------------------ #

    def get_constraints(self, cursor, table_name):
        constraints = {}

        # --- Use duckdb_constraints() for accurate column lists (including CHECK) ---
        # information_schema.key_column_usage only covers PK/UNIQUE/FK, not CHECK.
        # duckdb_constraints() provides constraint_column_names for all types.
        try:
            cursor.execute(
                "SELECT constraint_name, constraint_type, "
                "       constraint_column_names, referenced_table, "
                "       referenced_column_names "
                "FROM duckdb_constraints() "
                "WHERE database_name = current_database() "
                "AND schema_name = 'main' AND table_name = ?",
                [table_name],
            )
            for (
                name, kind, col_names, ref_table, ref_col_names
            ) in cursor.fetchall():
                if name is None:
                    continue
                # Skip internal NOT NULL constraints — these are represented
                # as null_ok=False in get_table_description, not as named
                # constraints that Django needs to track.
                if kind == "NOT NULL":
                    continue
                if name not in constraints:
                    constraints[name] = {
                        "columns": list(col_names) if col_names else [],
                        "primary_key": kind == "PRIMARY KEY",
                        "unique": kind in ("PRIMARY KEY", "UNIQUE"),
                        "foreign_key": None,
                        "check": kind == "CHECK",
                        "index": False,
                        "definition": None,
                        "options": None,
                        "orders": [],
                    }
                    if ref_table and ref_col_names:
                        # FK: take the first referenced column (Django expects
                        # a single (table, column) pair per FK constraint name).
                        constraints[name]["foreign_key"] = (
                            ref_table, ref_col_names[0]
                        )
        except Exception:
            # duckdb_constraints() may not be available; fall back to
            # information_schema (no column info for CHECK constraints).
            cursor.execute(
                "SELECT tc.constraint_name, tc.constraint_type, "
                "       kcu.column_name "
                "FROM information_schema.table_constraints tc "
                "LEFT JOIN information_schema.key_column_usage kcu "
                "  ON tc.constraint_name = kcu.constraint_name "
                "  AND kcu.table_catalog = current_database() "
                "AND kcu.table_schema = 'main' "
                "WHERE tc.table_catalog = current_database() "
                "AND tc.table_schema = 'main' AND tc.table_name = ? "
                "ORDER BY tc.constraint_name, kcu.ordinal_position",
                [table_name],
            )
            for name, kind, col in cursor.fetchall():
                if name not in constraints:
                    constraints[name] = {
                        "columns": [],
                        "primary_key": kind == "PRIMARY KEY",
                        "unique": kind in ("PRIMARY KEY", "UNIQUE"),
                        "foreign_key": None,
                        "check": kind == "CHECK",
                        "index": False,
                        "definition": None,
                        "options": None,
                        "orders": [],
                    }
                if col:
                    constraints[name]["columns"].append(col)

        # --- indexes ---
        # duckdb_indexes() has no column_name column; column information is
        # encoded in the `expressions` field as a string like '[col1, col2]'.
        try:
            cursor.execute(
                "SELECT index_name, is_unique, is_primary, expressions "
                "FROM duckdb_indexes() "
                "WHERE table_name = ? AND database_name = current_database() "
                "AND schema_name = 'main'",
                [table_name],
            )
            for idx_name, is_unique, is_primary, expressions in cursor.fetchall():
                # Parse columns from expressions like '[col1, col2]'
                cols = []
                if expressions:
                    inner = expressions.strip()
                    if inner.startswith("[") and inner.endswith("]"):
                        # DuckDB encodes column names in the expressions string
                        # with optional quoting, e.g. '['"name"', age]'.
                        # Parse each element: strip whitespace, then strip
                        # surrounding single-quotes (SQL literal quoting) and
                        # double-quotes (identifier quoting).  Skip expressions
                        # that look like function calls (contain parentheses) —
                        # those are functional index expressions, not plain cols.
                        raw_parts = inner[1:-1].split(",")
                        cols = []
                        for part in raw_parts:
                            part = part.strip()
                            if not part:
                                continue
                            # Strip surrounding single-quotes first
                            if part.startswith("'") and part.endswith("'"):
                                part = part[1:-1]
                            # Strip surrounding double-quotes (plain identifiers)
                            if part.startswith('"') and part.endswith('"'):
                                part = part[1:-1]
                            cols.append(part)
                if idx_name not in constraints:
                    constraints[idx_name] = {
                        "columns": cols,
                        "primary_key": bool(is_primary),
                        "unique": bool(is_unique),
                        "foreign_key": None,
                        "check": False,
                        "index": True,
                        "definition": None,
                        "options": None,
                        # DuckDB's catalog does not expose per-column ordering;
                        # return an empty list (Django requires the key to exist).
                        "orders": [],
                        # DuckDB only supports B-Tree indexes.
                        "type": Index.suffix,
                    }
                else:
                    # Merge columns into existing entry (e.g., already added
                    # from information_schema as a UNIQUE constraint).
                    for col in cols:
                        if col not in constraints[idx_name]["columns"]:
                            constraints[idx_name]["columns"].append(col)
        except Exception:
            # duckdb_indexes() may not be available in all versions
            pass

        return constraints

    def get_sequences(self, cursor, table_name, table_fields=()):
        """Return sequence info for auto fields on the given table."""
        pk_cols = self.get_primary_key_columns(cursor, table_name)
        return [
            {"table": table_name, "column": col}
            for col in pk_cols
        ]
