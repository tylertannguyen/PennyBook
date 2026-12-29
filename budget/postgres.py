"""PostgreSQL storage scoped to one verified OIDC identity."""

from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row

from budget.database import BudgetStorageError, BudgetStore


class _PostgresQueries:
    """Run the shared parameterized SQL with psycopg's placeholder syntax."""

    def __init__(self, connection):
        self._connection = connection

    def execute(self, statement, parameters=()):
        return self._connection.execute(statement.replace("?", "%s"), parameters)

    def executemany(self, statement, parameters):
        with self._connection.cursor() as cursor:
            cursor.executemany(statement.replace("?", "%s"), parameters)


class PostgresBudgetDatabase(BudgetStore):
    """Provision a workspace on first sign-in and bind its queries to the identity."""

    _conflict_scope = "account_id, "

    def __init__(self, database_url: str, *, issuer: str, subject: str):
        if not (issuer.strip() and subject.strip()):
            raise ValueError("The sign-in is missing a verified issuer or subject.")
        self._database_url = database_url
        self._identity = (issuer, subject)
        with self._connection() as connection:
            restricted = connection.execute(
                """
                SELECT current_user = 'pennybook_app'
                    AND row_security_active('pennybook.accounts'::regclass) AS active
                """
            ).fetchone()["active"]
            if not restricted:
                raise BudgetStorageError("Hosted storage requires the restricted pennybook_app role.")

            account_id = self._get_account_id(connection)
            if account_id is None:
                connection.execute(
                    "INSERT INTO accounts (issuer, subject) VALUES (%s, %s) ON CONFLICT (issuer, subject) DO NOTHING",
                    self._identity,
                )
                # A parallel first sign-in may have created it while this one was waiting.
                account_id = self._get_account_id(connection)
            if account_id is None:
                raise BudgetStorageError("The personal workspace could not be opened.")
            self._account_id = account_id
            self._ensure_default_account(_PostgresQueries(connection))

    @staticmethod
    def _get_account_id(connection) -> int | None:
        return connection.execute("SELECT current_account_id() AS account_id").fetchone()["account_id"]

    @contextmanager
    def _connection(self, *, read_only: bool = False):
        try:
            with psycopg.connect(
                self._database_url, connect_timeout=6, prepare_threshold=None, row_factory=dict_row,
            ) as connection:
                if read_only:
                    connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                else:
                    connection.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                connection.execute("SET LOCAL search_path TO pg_catalog, pennybook, pg_temp")
                connection.execute(
                    """
                    SELECT set_config('pennybook.oidc_issuer', %s, true),
                           set_config('pennybook.oidc_subject', %s, true)
                    """,
                    self._identity,
                )
                yield connection
        except psycopg.Error:
            # A driver error can contain connection details, SQL values, or receipt data.
            raise BudgetStorageError("The personal workspace is temporarily unavailable. Try again shortly.") from None

    @contextmanager
    def _session(self, *, write: bool = False):
        with self._connection(read_only=not write) as connection:
            if write:
                # Serialize import previews at confirmation, undo, and attachments per account.
                connection.execute("SELECT pg_advisory_xact_lock(%s::bigint)", (self._account_id,))
            yield _PostgresQueries(connection)
