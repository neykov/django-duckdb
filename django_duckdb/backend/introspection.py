from django.db.backends.base.introspection import BaseDatabaseIntrospection, FieldInfo, TableInfo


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
        cursor.execute(
            "SELECT table_name, table_type "
            "FROM information_schema.tables "
            "WHERE table_schema = 'main' "
            "ORDER BY table_name"
        )
        return [
            TableInfo(row[0], {"BASE TABLE": "t", "VIEW": "v"}.get(row[1], "t"))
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
            "WHERE table_schema = 'main' AND table_name = ? "
            "ORDER BY ordinal_position",
            [table_name],
        )
        rows = cursor.fetchall()
        # Fetch actual column values to determine display sizes.
        field_map = {col[0]: col for col in rows}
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
            "  AND kcu.table_schema = 'main' "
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
            "  AND kcu.table_schema = 'main' "
            "WHERE tc.constraint_type = 'PRIMARY KEY' "
            "  AND tc.table_schema = 'main' "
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

        # --- named constraints from information_schema ---
        cursor.execute(
            "SELECT tc.constraint_name, tc.constraint_type, "
            "       kcu.column_name "
            "FROM information_schema.table_constraints tc "
            "LEFT JOIN information_schema.key_column_usage kcu "
            "  ON tc.constraint_name = kcu.constraint_name "
            "  AND kcu.table_schema = 'main' "
            "WHERE tc.table_schema = 'main' AND tc.table_name = ? "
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
                }
            if col:
                constraints[name]["columns"].append(col)

        # --- FK targets ---
        cursor.execute(
            "SELECT kcu.constraint_name, ccu.table_name, ccu.column_name "
            "FROM information_schema.referential_constraints rc "
            "JOIN information_schema.key_column_usage kcu "
            "  ON rc.constraint_name = kcu.constraint_name "
            "  AND kcu.table_schema = 'main' "
            "JOIN information_schema.constraint_column_usage ccu "
            "  ON rc.unique_constraint_name = ccu.constraint_name "
            "WHERE kcu.table_name = ?",
            [table_name],
        )
        for name, ref_table, ref_col in cursor.fetchall():
            if name in constraints:
                constraints[name]["foreign_key"] = (ref_table, ref_col)

        # --- indexes ---
        # duckdb_indexes() has no column_name column; column information is
        # encoded in the `expressions` field as a string like '[col1, col2]'.
        try:
            cursor.execute(
                "SELECT index_name, is_unique, is_primary, expressions "
                "FROM duckdb_indexes() "
                "WHERE table_name = ? AND schema_name = 'main'",
                [table_name],
            )
            for idx_name, is_unique, is_primary, expressions in cursor.fetchall():
                # Parse columns from expressions like '[col1, col2]'
                cols = []
                if expressions:
                    inner = expressions.strip()
                    if inner.startswith("[") and inner.endswith("]"):
                        cols = [c.strip() for c in inner[1:-1].split(",") if c.strip()]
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
