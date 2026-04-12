import os

from django.db.backends.base.creation import BaseDatabaseCreation


class DatabaseCreation(BaseDatabaseCreation):

    @staticmethod
    def is_in_memory_db(database_name):
        return not database_name or database_name == ":memory:"

    def test_db_signature(self):
        # Each :memory: alias is a distinct in-memory DuckDB connection, so
        # include the alias in the signature to prevent Django from treating
        # them as the same database and skipping schema creation for aliases
        # beyond the first.
        test_database_name = self._get_test_db_name()
        if self.is_in_memory_db(test_database_name):
            return (self.connection.settings_dict["NAME"], self.connection.alias)
        return super().test_db_signature()

    def _get_test_db_name(self):
        name = self.connection.settings_dict["TEST"]["NAME"]
        if name and name != ":memory:":
            return name
        return ":memory:"

    def _create_test_db(self, verbosity, autoclobber, keepdb=False):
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

    def _destroy_test_db(self, test_database_name, verbosity):
        if self.is_in_memory_db(test_database_name):
            return
        self.connection.close()
        if os.path.exists(test_database_name):
            os.remove(test_database_name)
