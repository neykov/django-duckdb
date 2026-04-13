"""
DuckDB schema editor.

Key differences from SQLite:
- No DEFERRABLE constraints
- No ALTER TABLE ADD CONSTRAINT (FK, UNIQUE, CHECK inline only)
- DuckDB supports ALTER TABLE DROP COLUMN, RENAME COLUMN, and SET DATA TYPE
- Auto-increment via sequences + DEFAULT nextval('seq')
- _remake_table ported from SQLite for operations not supported via ALTER TABLE

FK constraints are intentionally omitted (sql_create_inline_fk = None).
DuckDB enforces FKs at the DB level and provides no way to disable that
enforcement temporarily.  The enforcement prevents DROP/RENAME TABLE when
FK-referencing child tables exist, which breaks _remake_table.  Django still
validates foreign keys at the application layer.
"""

import copy
import datetime
import re
from decimal import Decimal

from django.apps.registry import Apps
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.backends.ddl_references import Statement
from django.db.backends.utils import strip_quotes
from django.db.models import CompositePrimaryKey, UniqueConstraint


class DatabaseSchemaEditor(BaseDatabaseSchemaEditor):
    # Do NOT create FK constraints.  DuckDB enforces FKs at the DB level and
    # provides no pragma to disable enforcement.  With enforcement active, any
    # table that is referenced by a child FK becomes undeletable/unalterable,
    # which breaks _remake_table.  Application-level validation still works.
    sql_create_fk = None
    sql_create_inline_fk = None
    sql_create_column_inline_fk = None

    # Unique indexes (not inline constraints)
    sql_create_unique = "CREATE UNIQUE INDEX %(name)s ON %(table)s (%(columns)s)"
    sql_delete_unique = "DROP INDEX IF EXISTS %(name)s"

    _AUTO_FIELD_TYPES = ("AutoField", "BigAutoField", "SmallAutoField")

    def _auto_field_sequence_name(self, model, field):
        """Return the canonical sequence name for an auto field on the given model."""
        # Strip surrounding quotes from table/column names so the sequence
        # name is a valid plain identifier even when db_table or db_column
        # uses quoting (e.g. db_table='"foo"', db_column='"quoted_id"').
        # Also replace dots and spaces with underscores: DuckDB parses a dot
        # in an unquoted identifier as a schema separator (e.g.
        # "schema.seqname"), which would cause the sequence lookup to search
        # in the wrong catalog schema.
        table = strip_quotes(model._meta.db_table).replace(".", "_").replace(" ", "_")
        col = strip_quotes(field.column).replace(".", "_").replace(" ", "_")
        return "%s_%s_seq" % (table, col)

    # ------------------------------------------------------------------ #
    # Column SQL                                                           #
    # ------------------------------------------------------------------ #

    def column_sql(self, model, field, include_default=False):
        """
        Generate column definition SQL.  For auto fields, emit
        ``DEFAULT nextval('seq')``.  During _remake_table, ``self._remake_seq_map``
        maps ``(temp_table_name, col)`` to the pre-created sequence name.
        """
        if field.get_internal_type() in self._AUTO_FIELD_TYPES:
            db_type = field.db_type(connection=self.connection)
            remake_map = getattr(self, "_remake_seq_map", {})
            key = (model._meta.db_table, field.column)
            seq = remake_map.get(key) or self._auto_field_sequence_name(model, field)
            parts = ["%s DEFAULT nextval('%s')" % (db_type, seq)]
            if not field.null:
                parts.append("NOT NULL")
            if field.primary_key:
                parts.append("PRIMARY KEY")
            return " ".join(parts), []
        return super().column_sql(model, field, include_default)

    # ------------------------------------------------------------------ #
    # Quoting                                                              #
    # ------------------------------------------------------------------ #

    def quote_value(self, value):
        if isinstance(value, bool):
            return "TRUE" if value else "FALSE"
        if isinstance(value, (Decimal, float, int)):
            return str(value)
        if isinstance(value, str):
            return "'%s'" % value.replace("'", "''")
        if value is None:
            return "NULL"
        if isinstance(value, (bytes, bytearray, memoryview)):
            return "from_hex('%s')" % bytes(value).hex()
        if isinstance(value, datetime.datetime):
            return "'%s'" % value.isoformat(sep=" ")
        if isinstance(value, datetime.date):
            return "'%s'" % value.isoformat()
        if isinstance(value, datetime.time):
            return "'%s'" % value.isoformat()
        if isinstance(value, datetime.timedelta):
            total_us = int(value.total_seconds() * 1_000_000)
            return "to_microseconds(%d)" % total_us
        raise ValueError(
            "Cannot quote parameter value %r of type %s" % (value, type(value))
        )

    def prepare_default(self, value):
        return self.quote_value(value)

    # ------------------------------------------------------------------ #
    # Sequence helpers                                                     #
    # ------------------------------------------------------------------ #

    def _get_current_sequence_name(self, table, column):
        """Return the sequence name referenced in a column's DEFAULT, or None."""
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT column_default FROM information_schema.columns "
                "WHERE table_schema = 'main' AND table_name = ? AND column_name = ?",
                [table, column],
            )
            row = cursor.fetchone()
        if row and row[0]:
            m = re.search(r"nextval\('([^']+)'\)", row[0])
            if m:
                return m.group(1)
        return None

    def _next_sequence_name(self, table, column):
        """
        Return a sequence name for an auto field that does NOT conflict with
        the sequence currently in use.  We alternate between the canonical
        name (``t_c_seq``) and an alternate (``t_c_seq_alt``).
        """
        table = strip_quotes(table)
        column = strip_quotes(column)
        primary = "%s_%s_seq" % (table, column)
        alternate = "%s_%s_seq_alt" % (table, column)
        current = self._get_current_sequence_name(table, column)
        return alternate if current == primary else primary

    def _create_sequences(self, model):
        """Create sequences for all auto fields on a model (skip temp tables)."""
        if model._meta.db_table.startswith("new__"):
            return
        for field in model._meta.local_fields:
            if field.get_internal_type() in self._AUTO_FIELD_TYPES:
                seq = self._auto_field_sequence_name(model, field)
                self.execute("CREATE SEQUENCE IF NOT EXISTS %s" % self.quote_name(seq))

    def _drop_sequences(self, model):
        """
        Drop all sequences (canonical + alternate) for auto fields on a model.
        Called from delete_model — skipped when inside _remake_table (the
        remake manages sequence cleanup itself).
        """
        if getattr(self, "_in_remake_table", False):
            return
        for field in model._meta.local_fields:
            if field.get_internal_type() in self._AUTO_FIELD_TYPES:
                seq = self._auto_field_sequence_name(model, field)
                # CASCADE handles the case where another table was renamed
                # (keeping the sequence dependency) but not yet dropped.
                self.execute(
                    "DROP SEQUENCE IF EXISTS %s CASCADE" % self.quote_name(seq)
                )
                self.execute(
                    "DROP SEQUENCE IF EXISTS %s CASCADE"
                    % self.quote_name(seq + "_alt")
                )

    # ------------------------------------------------------------------ #
    # Model creation / deletion overrides                                 #
    # ------------------------------------------------------------------ #

    def create_model(self, model):
        self._create_sequences(model)
        super().create_model(model)

    def delete_model(self, model, handle_autom2m=True):
        if handle_autom2m:
            super().delete_model(model)
            self._drop_sequences(model)
        else:
            self.execute(
                self.sql_delete_table
                % {"table": self.quote_name(model._meta.db_table)}
            )
            for sql in list(self.deferred_sql):
                if isinstance(sql, Statement) and sql.references_table(
                    model._meta.db_table
                ):
                    self.deferred_sql.remove(sql)
            self._drop_sequences(model)

    def alter_db_table(self, model, old_db_table, new_db_table):
        """
        Rename a table.  DuckDB cannot rename a table while user-created
        indexes exist on it, so we drop those indexes first, rename, then
        recreate them against the new table name.
        """
        if old_db_table == new_db_table:
            return
        # Collect user index SQL before dropping them.
        index_sqls = []
        with self.connection.cursor() as cursor:
            try:
                cursor.execute(
                    "SELECT index_name, sql FROM duckdb_indexes() "
                    "WHERE table_name = ? AND schema_name = 'main' AND is_primary = false",
                    [strip_quotes(old_db_table)],
                )
                for _idx_name, idx_sql in cursor.fetchall():
                    if idx_sql:
                        index_sqls.append(idx_sql)
            except Exception:
                pass
        # Drop user indexes.
        for idx_sql in index_sqls:
            m = re.search(r"CREATE (?:UNIQUE )?INDEX (\S+)", idx_sql, re.IGNORECASE)
            if m:
                idx_name = m.group(1).strip('"')
                self.execute(
                    "DROP INDEX IF EXISTS %s" % self.quote_name(idx_name)
                )
        # Rename the table.
        self.execute(
            self.sql_rename_table
            % {
                "old_table": self.quote_name(old_db_table),
                "new_table": self.quote_name(new_db_table),
            }
        )
        # Recreate indexes on the renamed table.
        # DuckDB does not allow creating an index with the same name as a
        # dropped one in the same transaction (MVCC conflict), so we rename
        # the index by substituting the old table prefix with the new one
        # in both the index name and the ON <table>(...) clause.
        old_unquoted = strip_quotes(old_db_table)
        new_unquoted = strip_quotes(new_db_table)
        for idx_sql in index_sqls:
            # Strip trailing semicolon if present to avoid double-;.
            idx_sql = idx_sql.rstrip("; ").rstrip(";")
            # Replace table name in the ON clause (unquoted in DuckDB output).
            new_idx_sql = re.sub(
                r"\bON %s\b" % re.escape(old_unquoted),
                "ON %s" % new_unquoted,
                idx_sql,
                flags=re.IGNORECASE,
            )
            # Replace old table prefix in the index name so the new name
            # doesn't conflict with the just-dropped one.
            new_idx_sql = re.sub(
                r"(INDEX )(%s)" % re.escape(old_unquoted),
                r"\g<1>%s" % new_unquoted,
                new_idx_sql,
                flags=re.IGNORECASE,
            )
            self.execute(new_idx_sql)
        # Update deferred SQL references to the old table name.
        for sql in self.deferred_sql:
            if hasattr(sql, "rename_table_references"):
                sql.rename_table_references(old_db_table, new_db_table)

    # ------------------------------------------------------------------ #
    # Table rebuild (port from SQLite)                                    #
    # ------------------------------------------------------------------ #

    def _remake_table(
        self, model, create_field=None, delete_field=None, alter_fields=None
    ):
        """
        Rebuild a table with a new schema.  Used for schema changes that DuckDB
        cannot perform via ALTER TABLE — adding/removing constraints, type
        changes, etc.

        Sequence strategy
        -----------------
        Before building the temp table we pre-create a *new* sequence using
        the alternating ``_seq`` / ``_seq_alt`` naming convention so the temp
        table's CREATE TABLE can embed ``DEFAULT nextval('…')``.  After the
        rename, we manually drop only the sequences that were freed by dropping
        the old table; the new sequence (now backing the renamed table) is kept.
        """

        def is_self_referential(f):
            return f.is_relation and f.remote_field.model is model

        body = {
            f.name: f.clone() if is_self_referential(f) else f
            for f in model._meta.local_concrete_fields
        }
        pk = model._meta.pk
        if isinstance(pk, CompositePrimaryKey):
            body[pk.name] = pk.clone()

        mapping = {
            f.column: self.quote_name(f.column)
            for f in model._meta.local_concrete_fields
            if f.generated is False
        }
        rename_mapping = {}
        restore_pk_field = None
        alter_fields = alter_fields or []

        if getattr(create_field, "primary_key", False) or any(
            getattr(new_field, "primary_key", False) for _, new_field in alter_fields
        ):
            for name, field in list(body.items()):
                if field.primary_key and not any(
                    name == new_field.name for _, new_field in alter_fields
                ):
                    field.primary_key = False
                    restore_pk_field = field
                    if field.auto_created:
                        del body[name]
                        del mapping[field.column]

        if create_field:
            body[create_field.name] = create_field
            if (
                not create_field.has_db_default()
                and not create_field.generated
                and create_field.concrete
            ):
                mapping[create_field.column] = self.prepare_default(
                    self.effective_default(create_field)
                )

        for alter_field in alter_fields:
            old_field, new_field = alter_field
            popped = body.pop(old_field.name, None)
            mapping.pop(old_field.column, None)
            # If body.pop was a no-op (the field name doesn't match anything in
            # model._meta), the field was renamed at the DB level before this
            # call.  The body/mapping still hold the OLD meta field (under the
            # original meta name and column).  We need to remove it so the
            # INSERT SELECT doesn't reference a non-existent column.
            if popped is None:
                # The field was renamed at the DB level before this call, so
                # old_field.name isn't in model._meta (body).  Find the
                # corresponding field in body by looking for the one that has
                # the same primary_key status and whose DB column is NOT the
                # same as old_field.column (since the DB rename already
                # happened, meta still carries the pre-rename column name).
                new_names = {nf.name for _, nf in alter_fields}
                for meta_name, meta_field in list(body.items()):
                    if (
                        meta_name not in new_names
                        and meta_field.primary_key == old_field.primary_key
                        and meta_field.column != old_field.column
                        # meta_field.column must not exist in the old table;
                        # it was the column that was renamed to old_field.column
                        and meta_field.column not in (
                            mf.column
                            for _, mf in alter_fields
                        )
                    ):
                        body.pop(meta_name, None)
                        mapping.pop(meta_field.column, None)
                        break
            body[new_field.name] = new_field
            rename_mapping[old_field.name] = new_field.name
            if new_field.generated:
                continue
            if old_field.null and not new_field.null:
                if not new_field.has_db_default():
                    default = self.prepare_default(self.effective_default(new_field))
                else:
                    default, _ = self.db_default_sql(new_field)
                mapping[new_field.column] = "coalesce(%(col)s, %(default)s)" % {
                    "col": self.quote_name(old_field.column),
                    "default": default,
                }
            else:
                mapping[new_field.column] = self.quote_name(old_field.column)

        if delete_field:
            del body[delete_field.name]
            mapping.pop(delete_field.column, None)
            if (
                delete_field.many_to_many
                and delete_field.remote_field.through._meta.auto_created
            ):
                return self.delete_model(delete_field.remote_field.through)

        apps = Apps()

        unique_together = [
            [rename_mapping.get(n, n) for n in unique]
            for unique in model._meta.unique_together
        ]
        indexes = model._meta.indexes
        if delete_field:
            indexes = [
                index for index in indexes if delete_field.name not in index.fields
            ]
        constraints = list(model._meta.constraints)

        body_copy = copy.deepcopy(body)
        meta_contents = {
            "app_label": model._meta.app_label,
            "db_table": model._meta.db_table,
            "unique_together": unique_together,
            "indexes": indexes,
            "constraints": constraints,
            "apps": apps,
        }
        meta = type("Meta", (), meta_contents)
        body_copy["Meta"] = meta
        body_copy["__module__"] = model.__module__
        type(model._meta.object_name, model.__bases__, body_copy)

        body_copy = copy.deepcopy(body)
        meta_contents = {
            "app_label": model._meta.app_label,
            "db_table": "new__%s" % strip_quotes(model._meta.db_table),
            "unique_together": unique_together,
            "indexes": indexes,
            "constraints": constraints,
            "apps": apps,
        }
        meta = type("Meta", (), meta_contents)
        body_copy["Meta"] = meta
        body_copy["__module__"] = model.__module__
        new_model = type(
            "New%s" % model._meta.object_name, model.__bases__, body_copy
        )

        if delete_field and delete_field.attname == new_model._meta.pk.attname:
            auto_pk = new_model._meta.pk
            delattr(new_model, auto_pk.attname)
            new_model._meta.local_fields.remove(auto_pk)
            new_model.pk = None

        # ---- Pre-create sequences for the temp table -----------------------
        # Pick sequence names that don't conflict with what the old table uses,
        # fetch the current max to seed them, and store the mapping so that
        # column_sql() can emit the correct DEFAULT nextval(…).
        self._remake_seq_map = {}
        old_table = model._meta.db_table
        # Build the set of columns that actually exist in the old table so we
        # don't SELECT from non-existent columns (which would abort the
        # DuckDB transaction and corrupt subsequent statements).
        try:
            with self.connection.cursor() as cursor:
                cursor.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'main' AND table_name = ?",
                    [strip_quotes(old_table)],
                )
                old_table_cols = {row[0] for row in cursor.fetchall()}
        except Exception:
            old_table_cols = None  # unknown: allow the MAX query to try anyway
        for field in model._meta.local_concrete_fields:
            if field.get_internal_type() not in self._AUTO_FIELD_TYPES:
                continue
            col = field.column
            seq_name = self._next_sequence_name(old_table, col)
            # Only run MAX() if the column actually exists in the old table.
            # If the column was DB-renamed before this _remake_table call,
            # model._meta still carries the old column name, which no longer
            # exists.  Running MAX() against it would raise a BinderError that
            # aborts the DuckDB transaction and corrupts subsequent DDL.
            if old_table_cols is not None and col not in old_table_cols:
                start = 1
            else:
                try:
                    with self.connection.cursor() as cursor:
                        cursor.execute(
                            "SELECT COALESCE(MAX(%s), 0) + 1 FROM %s"
                            % (self.quote_name(col), self.quote_name(old_table))
                        )
                        start = cursor.fetchone()[0]
                except Exception:
                    # Column may have been altered to a non-integer type (e.g.
                    # UUID) in a previous operation in the same transaction;
                    # seed from 1.
                    start = 1
            # Ensure the chosen name is free (e.g. leftover from a failed remake).
            self.execute("DROP SEQUENCE IF EXISTS %s CASCADE" % self.quote_name(seq_name))
            self.execute(
                "CREATE SEQUENCE %s START %d" % (self.quote_name(seq_name), start)
            )
            self._remake_seq_map[(new_model._meta.db_table, col)] = seq_name

        # Also handle alter_fields that introduce a new auto field where the
        # old field was not auto (e.g., reverting IntegerField → AutoField).
        for old_f, new_f in alter_fields:
            if (
                new_f.get_internal_type() in self._AUTO_FIELD_TYPES
                and old_f.get_internal_type() not in self._AUTO_FIELD_TYPES
            ):
                col = new_f.column
                key = (new_model._meta.db_table, col)
                if key not in self._remake_seq_map:
                    seq_name = self._next_sequence_name(old_table, col)
                    self.execute(
                        "DROP SEQUENCE IF EXISTS %s" % self.quote_name(seq_name)
                    )
                    self.execute("CREATE SEQUENCE %s" % self.quote_name(seq_name))
                    self._remake_seq_map[key] = seq_name

        # Also handle create_field being an auto field not already in the map.
        if create_field and create_field.get_internal_type() in self._AUTO_FIELD_TYPES:
            col = create_field.column
            key = (new_model._meta.db_table, col)
            if key not in self._remake_seq_map:
                seq_name = self._next_sequence_name(old_table, col)
                self.execute("DROP SEQUENCE IF EXISTS %s CASCADE" % self.quote_name(seq_name))
                self.execute("CREATE SEQUENCE %s" % self.quote_name(seq_name))
                self._remake_seq_map[key] = seq_name

        # If the new model has auto-created auto fields (e.g. Django's metaclass
        # auto-added an `id` pk because body has no explicit PK), pre-create
        # sequences for those too so column_sql() doesn't fall back to the
        # temp-table-named sequence which doesn't exist.
        for field in new_model._meta.local_concrete_fields:
            if field.get_internal_type() not in self._AUTO_FIELD_TYPES:
                continue
            key = (new_model._meta.db_table, field.column)
            if key not in self._remake_seq_map:
                seq_name = self._next_sequence_name(old_table, field.column)
                self.execute("DROP SEQUENCE IF EXISTS %s CASCADE" % self.quote_name(seq_name))
                self.execute("CREATE SEQUENCE %s" % self.quote_name(seq_name))
                self._remake_seq_map[key] = seq_name
        # --------------------------------------------------------------------

        self.create_model(new_model)

        self.execute(
            "INSERT INTO %s (%s) SELECT %s FROM %s"
            % (
                self.quote_name(new_model._meta.db_table),
                ", ".join(self.quote_name(x) for x in mapping),
                ", ".join(mapping.values()),
                self.quote_name(old_table),
            )
        )

        # Drop the old table.  Suppress sequence cleanup here — we handle it
        # manually below to avoid dropping the sequences the new table needs.
        self._in_remake_table = True
        try:
            self.delete_model(model, handle_autom2m=False)
        finally:
            self._in_remake_table = False

        # Drop the sequences that were owned by the old table (they are now
        # free because the old table was just dropped).  Do NOT drop the new
        # sequences stored in _remake_seq_map — those back the new table.
        new_seq_names = set(self._remake_seq_map.values())
        for field in model._meta.local_concrete_fields:
            if field.get_internal_type() not in self._AUTO_FIELD_TYPES:
                continue
            for seq in (
                self._auto_field_sequence_name(model, field),
                self._auto_field_sequence_name(model, field) + "_alt",
            ):
                if seq not in new_seq_names:
                    self.execute("DROP SEQUENCE IF EXISTS %s CASCADE" % self.quote_name(seq))

        self.alter_db_table(
            new_model,
            new_model._meta.db_table,
            model._meta.db_table,
        )

        for sql in self.deferred_sql:
            self.execute(sql)
        self.deferred_sql = []

        if restore_pk_field:
            restore_pk_field.primary_key = True

        del self._remake_seq_map

    # ------------------------------------------------------------------ #
    # Field operations                                                     #
    # ------------------------------------------------------------------ #

    def add_field(self, model, field):
        from django.db.models.expressions import Value

        if field.many_to_many and field.remote_field.through._meta.auto_created:
            self.create_model(field.remote_field.through)
        elif isinstance(field, CompositePrimaryKey):
            return
        elif (
            field.primary_key
            or field.unique
            or not field.null
            or self.effective_default(field) is not None
            or (field.has_db_default() and not isinstance(field.db_default, Value))
        ):
            self._remake_table(model, create_field=field)
        else:
            super().add_field(model, field)

    def remove_field(self, model, field):
        if field.many_to_many:
            if field.remote_field.through._meta.auto_created:
                self.delete_model(field.remote_field.through)
        else:
            if field.db_parameters(connection=self.connection)["type"] is None:
                return
            # DuckDB bug (https://github.com/duckdb/duckdb/issues/17015):
            # ALTER TABLE DROP COLUMN inside a transaction sees stale catalog
            # state — even after DROP INDEX in the same tx, DuckDB still reports
            # the index dependency and raises:
            #   "Cannot drop this column: an index depends on it!"
            #   "Cannot drop this column: an index depends on a column after it!"
            # To avoid this entirely, always use _remake_table for DROP COLUMN.
            self._remake_table(model, delete_field=field)

    def _table_has_user_indexes(self, table_name):
        """Return True if the table has any non-PK user-created indexes."""
        try:
            with self.connection.cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*) FROM duckdb_indexes() "
                    "WHERE table_name = ? AND schema_name = 'main' AND is_primary = false",
                    [strip_quotes(table_name)],
                )
                row = cursor.fetchone()
                return bool(row and row[0] > 0)
        except Exception:
            return True  # Conservative: assume indexes exist if query fails

    def _alter_field(
        self,
        model,
        old_field,
        new_field,
        old_type,
        new_type,
        old_db_params,
        new_db_params,
        strict=False,
    ):
        """
        Alter a column.

        For pure column renames (same type, no structural change), use
        ALTER TABLE RENAME COLUMN when the table has no user-created indexes.
        DuckDB raises a DependencyException if indexes exist when renaming.
        Unlike the SQLite backend, we do not block on FK db_constraint since
        we never emit FK constraints (sql_create_fk = None).

        All other changes go through _remake_table.
        """
        # Pure rename: same column SQL, only the name changed.
        # DuckDB raises DependencyException when renaming a column that has
        # any user-created index.  We work around this by temporarily dropping
        # all non-PK indexes, executing the RENAME COLUMN, and then recreating
        # the indexes with the old column name substituted by the new one (in
        # both the ON clause and index name).  This correctly handles
        # index_together, unique_together, and Meta.indexes alike.
        if (
            old_field.column != new_field.column
            and self.column_sql(model, old_field) == self.column_sql(model, new_field)
        ):
            table = model._meta.db_table
            table_unquoted = strip_quotes(table)
            # Collect all user (non-PK) index SQL before dropping.
            index_sqls = []
            with self.connection.cursor() as cursor:
                try:
                    cursor.execute(
                        "SELECT index_name, sql FROM duckdb_indexes() "
                        "WHERE table_name = ? AND schema_name = 'main' AND is_primary = false",
                        [table_unquoted],
                    )
                    for _idx_name, idx_sql in cursor.fetchall():
                        if idx_sql:
                            index_sqls.append(idx_sql)
                except Exception:
                    pass
            # Drop user indexes so RENAME COLUMN succeeds.
            for idx_sql in index_sqls:
                m = re.search(
                    r"CREATE (?:UNIQUE )?INDEX (\S+)", idx_sql, re.IGNORECASE
                )
                if m:
                    idx_name = m.group(1).strip('"')
                    self.execute(
                        "DROP INDEX IF EXISTS %s" % self.quote_name(idx_name)
                    )
            # Rename the column.
            self.execute(
                self._rename_field_sql(table, old_field, new_field, new_type)
            )
            # Update any deferred SQL that references the old column name.
            old_col = old_field.column
            new_col = new_field.column
            for sql in self.deferred_sql:
                if hasattr(sql, "rename_column_references"):
                    sql.rename_column_references(table, old_col, new_col)
            # Recreate indexes with the old column name replaced by the new.
            for idx_sql in index_sqls:
                idx_sql = idx_sql.rstrip("; ").rstrip(";")
                # Replace column name where it appears as a standalone SQL word
                # (column list: surrounded by (, ), comma, space).
                new_idx_sql = re.sub(
                    r"\b%s\b" % re.escape(old_col),
                    new_col,
                    idx_sql,
                    flags=re.IGNORECASE,
                )
                # Also replace the column name inside the index name where it is
                # surrounded by underscores (Django-generated names like
                # tbl_pink_weight_<hash>_uniq).  This avoids a DuckDB MVCC
                # conflict that prevents creating an index with the same name as
                # one that was just dropped in the same transaction.
                new_idx_sql = new_idx_sql.replace(
                    "_%s_" % old_col, "_%s_" % new_col
                )
                self.execute(new_idx_sql)
            return

        # If only Python-level attributes changed (e.g., default, help_text)
        # and nothing about the actual column SQL, indexes, or uniqueness
        # differs, skip the remake entirely.
        old_col_sql, old_col_params = self.column_sql(model, old_field, include_default=False)
        new_col_sql, new_col_params = self.column_sql(model, new_field, include_default=False)
        # DuckDB does not preserve VARCHAR(n) lengths in the catalog — both
        # varchar(50) and varchar(75) are stored as plain VARCHAR.  Normalise
        # the SQL before comparing so that a length-only change (e.g. SlugField
        # max_length=50 → 75) is correctly identified as a no-op.
        _varchar_re = re.compile(r"\bvarchar\(\d+\)", re.IGNORECASE)
        old_col_sql_norm = _varchar_re.sub("varchar", old_col_sql or "")
        new_col_sql_norm = _varchar_re.sub("varchar", new_col_sql or "")
        comment_changed = getattr(old_field, "db_comment", None) != getattr(
            new_field, "db_comment", None
        )
        if (
            old_field.column == new_field.column
            and old_col_sql_norm == new_col_sql_norm
            and old_col_params == new_col_params
            and bool(old_field.db_index) == bool(new_field.db_index)
            and bool(old_field.unique) == bool(new_field.unique)
            and old_db_params.get("check") == new_db_params.get("check")
        ):
            # Column structure unchanged.  If only the comment changed, apply
            # it via COMMENT ON COLUMN (no need for _remake_table).
            if comment_changed:
                self._alter_column_comment(model, new_field)
            return

        # All other changes go through _remake_table.
        self._remake_table(model, alter_fields=[(old_field, new_field)])

        # _remake_table drops and recreates the table, losing any column
        # comments.  Re-apply the comment on the new field if present.
        if getattr(new_field, "db_comment", None):
            self._alter_column_comment(model, new_field)

        # Rebuild tables with FKs pointing to this field when the type changed.
        # DuckDB enforces strict column types, so FK columns in child tables
        # must match the referenced column type exactly.  We do a transitive
        # BFS so that MTI chains (GrandchildModel → ChildModel → ParentModel)
        # are all updated when the parent PK type changes.
        old_collation = old_db_params.get("collation")
        new_collation = new_db_params.get("collation")
        if new_field.unique and (
            old_type != new_type or old_collation != new_collation
        ):
            related_models = set()
            opts = new_field.model._meta
            for remote_field in opts.related_objects:
                if remote_field.related_model == model:
                    continue
                if not remote_field.many_to_many:
                    if remote_field.field_name == new_field.name:
                        related_models.add(remote_field.related_model)
                elif new_field.primary_key and remote_field.through._meta.auto_created:
                    related_models.add(remote_field.through)
            if new_field.primary_key:
                for m2m in opts.many_to_many:
                    if m2m.related_model == model:
                        continue
                    if m2m.remote_field.through._meta.auto_created:
                        related_models.add(m2m.remote_field.through)
            # Transitively collect models that have FK to any already-included
            # model's PK — handles MTI chains like ShetlandRider.pony_id →
            # ShetlandPony.pony_ptr_id after changing Pony.id type.
            seen = related_models | {model}
            queue = list(related_models)
            while queue:
                current = queue.pop()
                for remote_field in current._meta.related_objects:
                    dep = remote_field.related_model
                    if (
                        dep not in seen
                        and dep != current
                        and not remote_field.many_to_many
                        and remote_field.field_name == current._meta.pk.name
                    ):
                        related_models.add(dep)
                        seen.add(dep)
                        queue.append(dep)
            for related_model in related_models:
                self._remake_table(related_model)

    def _alter_column_comment(self, model, field):
        """Issue COMMENT ON COLUMN for a field's db_comment."""
        comment = getattr(field, "db_comment", None)
        if comment:
            comment_sql = self._comment_sql(comment)
        else:
            comment_sql = "NULL"
        self.execute(
            self.sql_alter_column_comment
            % {
                "table": self.quote_name(model._meta.db_table),
                "column": self.quote_name(field.column),
                "comment": comment_sql,
            }
        )

    # ------------------------------------------------------------------ #
    # Constraints                                                          #
    # ------------------------------------------------------------------ #

    def add_constraint(self, model, constraint):
        # DuckDB supports CREATE UNIQUE INDEX for simple unique constraints.
        # All others require a table rebuild because ALTER TABLE ADD CONSTRAINT
        # is not supported.
        if isinstance(constraint, UniqueConstraint) and (
            constraint.condition
            or constraint.contains_expressions
            or constraint.include
            or constraint.deferrable
        ):
            super().add_constraint(model, constraint)
        else:
            self._remake_table(model)

    def remove_constraint(self, model, constraint):
        if isinstance(constraint, UniqueConstraint) and (
            constraint.condition
            or constraint.contains_expressions
            or constraint.include
            or constraint.deferrable
        ):
            super().remove_constraint(model, constraint)
        else:
            self._remake_table(model)

    # ------------------------------------------------------------------ #
    # M2M alterations                                                      #
    # ------------------------------------------------------------------ #

    def _alter_many_to_many(self, model, old_field, new_field, strict):
        """Alter M2Ms to repoint their to= endpoints."""
        if (
            old_field.remote_field.through._meta.db_table
            == new_field.remote_field.through._meta.db_table
        ):
            # Same through table name — only the FK columns changed.
            self._remake_table(
                old_field.remote_field.through,
                alter_fields=[
                    (
                        old_field.remote_field.through._meta.get_field(
                            old_field.m2m_reverse_field_name()
                        ),
                        new_field.remote_field.through._meta.get_field(
                            new_field.m2m_reverse_field_name()
                        ),
                    ),
                    (
                        old_field.remote_field.through._meta.get_field(
                            old_field.m2m_field_name()
                        ),
                        new_field.remote_field.through._meta.get_field(
                            new_field.m2m_field_name()
                        ),
                    ),
                ],
            )
            return

        # Different through table: create new, copy data, delete old.
        # We deliberately omit the 'id' column so the new table's sequence
        # generates fresh IDs — DuckDB provides no way to reseed a sequence
        # that a table column depends on (ALTER SEQUENCE not implemented,
        # CREATE OR REPLACE raises DependencyException).  M2M through-table
        # ids are never referenced by other tables, so this is safe.
        self.create_model(new_field.remote_field.through)
        new_db_table = new_field.remote_field.through._meta.db_table
        old_db_table = old_field.remote_field.through._meta.db_table
        self.execute(
            "INSERT INTO %s (%s) SELECT %s FROM %s"
            % (
                self.quote_name(new_db_table),
                ", ".join(
                    [
                        new_field.m2m_column_name(),
                        new_field.m2m_reverse_name(),
                    ]
                ),
                ", ".join(
                    [
                        old_field.m2m_column_name(),
                        old_field.m2m_reverse_name(),
                    ]
                ),
                self.quote_name(old_db_table),
            )
        )
        self.delete_model(old_field.remote_field.through)
