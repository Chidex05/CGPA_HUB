import os
import re
import sqlite3

class DatabaseError(Exception):
    """Raised when a configured database operation fails."""


class DatabaseUnavailableError(DatabaseError):
    """Raised when the configured database cannot be reached."""


class Database:
    def __init__(
        self,
        connection,
        is_postgres,
        error_types,
        unavailable_error_types=(),
    ):
        self.connection = connection
        self.is_postgres = is_postgres
        self.error_types = error_types
        self.unavailable_error_types = unavailable_error_types

    def _raise_operation_error(self, message, error):
        if isinstance(error, self.unavailable_error_types):
            raise DatabaseUnavailableError(
                "The PostgreSQL connection became unavailable."
            ) from None
        raise DatabaseError(message) from error

    def execute(self, query, parameters=()):
        if self.is_postgres:
            query = re.sub(r"\?", "%s", query)
        try:
            return self.connection.execute(query, parameters)
        except self.error_types as error:
            self._raise_operation_error("The database query failed.", error)

    def executemany(self, query, parameters):
        if self.is_postgres:
            query = re.sub(r"\?", "%s", query)
        try:
            cursor = self.connection.cursor()
            cursor.executemany(query, parameters)
            return cursor
        except self.error_types as error:
            self._raise_operation_error("The database query failed.", error)

    def commit(self):
        try:
            self.connection.commit()
        except self.error_types as error:
            self._raise_operation_error("The database transaction failed.", error)

    def rollback(self):
        try:
            self.connection.rollback()
        except self.error_types as error:
            self._raise_operation_error("The database rollback failed.", error)

    def close(self):
        self.connection.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        try:
            if exc_info[0] is None:
                self.commit()
            else:
                self.rollback()
        finally:
            self.close()


def postgres_row_factory(cursor):
    column_indexes = {
        column.name: index
        for index, column in enumerate(cursor.description or ())
    }

    class HybridRow(tuple):
        def __getitem__(self, key):
            if isinstance(key, str):
                key = column_indexes[key]
            return super().__getitem__(key)

    return HybridRow


def _postgres_connection_diagnostic(error):
    message = str(error).lower()
    if any(
        marker in message
        for marker in (
            "getaddrinfo failed",
            "could not translate host name",
            "name or service not known",
            "temporary failure in name resolution",
            "nodename nor servname provided",
        )
    ):
        return (
            "PostgreSQL hostname resolution failed. Verify the configured host "
            "and local DNS/network access."
        )
    if any(marker in message for marker in ("ssl", "certificate", "tls")):
        return (
            "PostgreSQL SSL negotiation failed. Verify the URL's SSL mode and "
            "certificate trust settings."
        )
    if any(
        marker in message
        for marker in ("password authentication failed", "authentication failed")
    ):
        return (
            "PostgreSQL rejected authentication. Verify the configured database "
            "credentials and role permissions."
        )
    if "timeout" in message or "timed out" in message:
        return (
            "PostgreSQL connection timed out. Verify endpoint availability and "
            "network access."
        )
    if "connection refused" in message:
        return (
            "PostgreSQL refused the connection. Verify endpoint availability "
            "and port access."
        )
    return (
        "PostgreSQL connection failed. Verify the endpoint, SSL configuration, "
        "network access, and database availability."
    )


def connect_database(database_url=None, database_path=None):
    database_url = (database_url or os.environ.get("DATABASE_URL") or "").strip()
    if database_url:
        try:
            import psycopg

            connection = psycopg.connect(
                database_url,
                row_factory=postgres_row_factory,
                prepare_threshold=None,
            )
        except ImportError as error:
            raise RuntimeError(
                "Install psycopg to use the configured PostgreSQL DATABASE_URL."
            ) from error
        except psycopg.Error as error:
            raise DatabaseUnavailableError(
                _postgres_connection_diagnostic(error)
            ) from None
        return Database(
            connection,
            True,
            (psycopg.Error,),
            (psycopg.OperationalError, psycopg.InterfaceError),
        )

    if not database_path:
        raise RuntimeError("A local database path is required when DATABASE_URL is unset.")
    try:
        connection = sqlite3.connect(database_path, timeout=30.0)
    except sqlite3.Error as error:
        raise DatabaseUnavailableError(
            "Could not connect to the configured local database."
        ) from None
    connection.row_factory = sqlite3.Row
    return Database(connection, False, (sqlite3.Error,))
