import os

from django.db.backends.base.creation import BaseDatabaseCreation


class DatabaseCreation(BaseDatabaseCreation):

    @staticmethod
    def is_in_memory_db(database_name):
        return not database_name or database_name == ":memory:"

    def test_db_signature(self):
        if self.connection.is_quack:
            return (self.connection.settings_dict["NAME"], self._quack_test_alias())
        # Each :memory: alias is a distinct in-memory DuckDB connection, so
        # include the alias in the signature to prevent Django from treating
        # them as the same database and skipping schema creation for aliases
        # beyond the first.
        test_database_name = self._get_test_db_name()
        if self.is_in_memory_db(test_database_name):
            return (self.connection.settings_dict["NAME"], self.connection.alias)
        return super().test_db_signature()

    def _get_test_db_name(self):
        if self.connection.is_quack:
            # create_test_db() stores this as NAME, so it must stay the
            # server URI; the test database itself is chosen by
            # OPTIONS["quack_database"] (see _create_quack_test_db).
            return self.connection.settings_dict["NAME"]
        name = self.connection.settings_dict["TEST"]["NAME"]
        if name and name != ":memory:":
            return name
        return ":memory:"

    def _create_test_db(self, verbosity, autoclobber, keepdb=False):
        if self.connection.is_quack:
            return self._create_quack_test_db(autoclobber, keepdb)
        test_db_name = self._get_test_db_name()
        if self.is_in_memory_db(test_db_name):
            return test_db_name
        if keepdb and os.path.exists(test_db_name):
            return test_db_name
        if os.path.exists(test_db_name):
            if autoclobber:
                os.remove(test_db_name)
            else:
                self.log(
                    "Tests cancelled — test database %s already exists. "
                    "Pass --keepdb to reuse it or --noinput to destroy it."
                    % test_db_name
                )
                raise SystemExit(1)
        # DuckDB creates the file on first connect; nothing else needed.
        return test_db_name

    # ------------------------------------------------------------------ #
    # Quack client/server mode                                             #
    # ------------------------------------------------------------------ #
    #
    # The test database lives on the server as an ATTACHed database —
    # TEST NAME is a path on the *server* host, or ":memory:" by default —
    # and OPTIONS["quack_database"] makes every new connection USE it.  NAME
    # stays the server URI, which is what create_test_db() stores back.

    def _quack_test_alias(self):
        return "test_%s" % self.connection.alias

    def _create_quack_test_db(self, autoclobber, keepdb):
        options = self.connection.settings_dict.setdefault("OPTIONS", {})
        if not hasattr(self, "_quack_original_database"):
            self._quack_original_database = options.get("quack_database")
        alias = self._quack_test_alias()
        source = self.connection.settings_dict["TEST"].get("NAME") or ":memory:"
        quoted_alias = self.connection.ops.quote_name(alias)
        # Attach from the server's own database, not a stale test database.
        self._use_quack_database(self._quack_original_database)
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM duckdb_databases() WHERE database_name = %s", [alias]
            )
            exists = cursor.fetchone() is not None
            if exists and not keepdb:
                if not autoclobber:
                    self.log(
                        "Tests cancelled — test database %s already exists on "
                        "the Quack server. Pass --keepdb to reuse it or "
                        "--noinput to destroy it." % alias
                    )
                    raise SystemExit(1)
                cursor.execute("DETACH %s" % quoted_alias)
                exists = False
            if not exists:
                cursor.execute(
                    "ATTACH '%s' AS %s" % (source.replace("'", "''"), quoted_alias)
                )
        self._use_quack_database(alias)
        return self.connection.settings_dict["NAME"]

    def _destroy_quack_test_db(self):
        alias = self.connection.settings_dict["OPTIONS"].get("quack_database")
        self._use_quack_database(getattr(self, "_quack_original_database", None))
        if alias:
            with self.connection.cursor() as cursor:
                cursor.execute(
                    "DETACH DATABASE IF EXISTS %s"
                    % self.connection.ops.quote_name(alias)
                )
        self.connection.close()

    def _use_quack_database(self, name):
        """Point new connections at server database *name* (None: default)."""
        self.connection.close()
        options = self.connection.settings_dict["OPTIONS"]
        if name is None:
            options.pop("quack_database", None)
        else:
            options["quack_database"] = name

    def _destroy_test_db(self, test_database_name, verbosity):
        if self.connection.is_quack:
            return self._destroy_quack_test_db()
        if self.is_in_memory_db(test_database_name):
            return
        self.connection.close()
        if os.path.exists(test_database_name):
            os.remove(test_database_name)
