"""SQLite ledger schema and in-place upgrade from single-account databases."""

import sqlite3


_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS financial_accounts (
        financial_account_id TEXT PRIMARY KEY NOT NULL,
        name TEXT NOT NULL UNIQUE CHECK (length(trim(name)) > 0),
        kind TEXT NOT NULL CHECK (kind IN ('checking', 'savings', 'credit_card'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS transactions (
        financial_account_id TEXT NOT NULL DEFAULT 'default' REFERENCES financial_accounts(financial_account_id),
        transaction_id TEXT NOT NULL,
        date TEXT NOT NULL,
        description TEXT NOT NULL,
        amount_cents INTEGER NOT NULL
            CHECK (typeof(amount_cents) = 'integer'),
        category TEXT NOT NULL DEFAULT 'Uncategorized'
            CHECK (category IN (
                'Uncategorized', 'Housing', 'Groceries', 'Dining',
                'Transport', 'Utilities', 'Health', 'Shopping',
                'Entertainment', 'Travel', 'Income', 'Other'
            )),
        PRIMARY KEY (financial_account_id, transaction_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS transactions_date ON transactions(date)
    """,
    """
    CREATE INDEX IF NOT EXISTS transactions_account_date_amount ON transactions(financial_account_id, date, amount_cents)
    """,
    """
    CREATE TABLE IF NOT EXISTS import_batches (
        batch_id INTEGER PRIMARY KEY,
        financial_account_id TEXT NOT NULL DEFAULT 'default' REFERENCES financial_accounts(financial_account_id),
        filename TEXT NOT NULL,
        imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        rows_added INTEGER NOT NULL CHECK (rows_added >= 0),
        rows_skipped INTEGER NOT NULL CHECK (rows_skipped >= 0),
        undone_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS import_batch_transactions (
        batch_id INTEGER NOT NULL REFERENCES import_batches(batch_id),
        transaction_id TEXT NOT NULL,
        PRIMARY KEY (batch_id, transaction_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS recurring_decisions (
        normalized_description TEXT NOT NULL,
        amount_cents INTEGER NOT NULL
            CHECK (typeof(amount_cents) = 'integer' AND amount_cents < 0),
        decision TEXT NOT NULL
            CHECK (decision IN ('confirmed', 'dismissed')),
        PRIMARY KEY (normalized_description, amount_cents)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS category_budgets (
        month TEXT NOT NULL,
        category TEXT NOT NULL,
        limit_cents INTEGER NOT NULL
            CHECK (typeof(limit_cents) = 'integer' AND limit_cents > 0),
        PRIMARY KEY (month, category)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS category_rules (
        description_key TEXT PRIMARY KEY NOT NULL,
        normalized_description TEXT NOT NULL CHECK (length(trim(normalized_description)) > 0),
        category TEXT NOT NULL CHECK (category IN (
            'Housing', 'Groceries', 'Dining', 'Transport', 'Utilities',
            'Health', 'Shopping', 'Entertainment', 'Travel', 'Income', 'Other'
        ))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS receipts (
        financial_account_id TEXT NOT NULL DEFAULT 'default',
        transaction_id TEXT NOT NULL,
        image_hash TEXT NOT NULL,
        merchant TEXT NOT NULL CHECK (length(trim(merchant)) > 0),
        purchase_date TEXT NOT NULL,
        image BLOB NOT NULL CHECK (typeof(image) = 'blob'),
        PRIMARY KEY (financial_account_id, transaction_id, image_hash),
        FOREIGN KEY (financial_account_id, transaction_id)
            REFERENCES transactions(financial_account_id, transaction_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS transfer_pairs (
        outgoing_account_id TEXT NOT NULL,
        outgoing_transaction_id TEXT NOT NULL,
        incoming_account_id TEXT NOT NULL,
        incoming_transaction_id TEXT NOT NULL,
        PRIMARY KEY (outgoing_account_id, outgoing_transaction_id),
        UNIQUE (incoming_account_id, incoming_transaction_id),
        CHECK (outgoing_account_id <> incoming_account_id),
        FOREIGN KEY (outgoing_account_id, outgoing_transaction_id)
            REFERENCES transactions(financial_account_id, transaction_id) ON DELETE CASCADE,
        FOREIGN KEY (incoming_account_id, incoming_transaction_id)
            REFERENCES transactions(financial_account_id, transaction_id) ON DELETE CASCADE
    )
    """,
)


_BILLS_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS manual_bills (
        bill_id TEXT PRIMARY KEY NOT NULL,
        name TEXT NOT NULL CHECK (length(trim(name)) > 0),
        amount_cents INTEGER NOT NULL CHECK (typeof(amount_cents) = 'integer' AND amount_cents > 0),
        due_date TEXT NOT NULL,
        frequency TEXT NOT NULL CHECK (frequency IN ('one-time', 'monthly'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bill_overrides (
        normalized_description TEXT NOT NULL,
        observed_amount_cents INTEGER NOT NULL,
        due_date TEXT,
        observed_charge_date TEXT,
        amount_cents INTEGER CHECK (amount_cents IS NULL OR (typeof(amount_cents) = 'integer' AND amount_cents > 0)),
        CHECK ((due_date IS NULL) = (observed_charge_date IS NULL)),
        CHECK (due_date IS NOT NULL OR amount_cents IS NOT NULL),
        PRIMARY KEY (normalized_description, observed_amount_cents),
        FOREIGN KEY (normalized_description, observed_amount_cents)
            REFERENCES recurring_decisions (normalized_description, amount_cents) ON DELETE CASCADE
    )
    """,
)


_GOALS_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS monthly_plans (
        month TEXT PRIMARY KEY NOT NULL,
        expected_income_cents INTEGER NOT NULL DEFAULT 0
            CHECK (typeof(expected_income_cents) = 'integer' AND expected_income_cents >= 0),
        planned_expenses_cents INTEGER NOT NULL DEFAULT 0
            CHECK (typeof(planned_expenses_cents) = 'integer' AND planned_expenses_cents >= 0)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS savings_goals (
        goal_id TEXT PRIMARY KEY NOT NULL,
        name TEXT NOT NULL CHECK (length(trim(name)) > 0),
        target_cents INTEGER NOT NULL CHECK (typeof(target_cents) = 'integer' AND target_cents > 0),
        deadline TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS plan_allocations (
        allocation_id TEXT PRIMARY KEY NOT NULL,
        month TEXT NOT NULL REFERENCES monthly_plans (month),
        name TEXT NOT NULL CHECK (length(trim(name)) > 0),
        kind TEXT NOT NULL CHECK (kind IN ('savings', 'investing')),
        amount_cents INTEGER NOT NULL CHECK (typeof(amount_cents) = 'integer' AND amount_cents > 0),
        goal_id TEXT REFERENCES savings_goals (goal_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS plan_allocations_month ON plan_allocations (month)",
    """
    CREATE TABLE IF NOT EXISTS goal_contributions (
        contribution_id TEXT PRIMARY KEY NOT NULL,
        goal_id TEXT NOT NULL REFERENCES savings_goals (goal_id),
        contribution_date TEXT NOT NULL,
        amount_cents INTEGER NOT NULL CHECK (typeof(amount_cents) = 'integer' AND amount_cents > 0)
    )
    """,
    "CREATE INDEX IF NOT EXISTS goal_contributions_goal_date ON goal_contributions (goal_id, contribution_date)",
)


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in connection.execute("SELECT name FROM pragma_table_info(?)", (table,))}


def initialize_sqlite(connection: sqlite3.Connection) -> None:
    if not _columns(connection, "transfer_pairs"):
        _initialize_ledger(connection)
    for table, statements in (("bill_overrides", _BILLS_SCHEMA), ("goal_contributions", _GOALS_SCHEMA)):
        if not _columns(connection, table):
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                for statement in statements:
                    connection.execute(statement)


def _initialize_ledger(connection: sqlite3.Connection) -> None:
    # SQLite requires a rebuild to replace a primary key. Suspend foreign key
    # enforcement outside the transaction and check every reference before commit.
    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            if _columns(connection, "transfer_pairs"):
                return
            transaction_columns = _columns(connection, "transactions")
            legacy = bool(transaction_columns and "financial_account_id" not in transaction_columns)
            legacy_receipts = bool(legacy and _columns(connection, "receipts"))
            if legacy_receipts:
                connection.execute("ALTER TABLE receipts RENAME TO legacy_receipts")
            if legacy:
                connection.execute("ALTER TABLE transactions RENAME TO legacy_transactions")
                connection.execute("DROP INDEX IF EXISTS transactions_date")

            for statement in _SCHEMA:
                connection.execute(statement)
            connection.execute(
                "INSERT INTO financial_accounts VALUES ('default', 'Default account', 'checking') "
                "ON CONFLICT (financial_account_id) DO NOTHING"
            )
            if "financial_account_id" not in _columns(connection, "import_batches"):
                connection.execute(
                    """
                    ALTER TABLE import_batches ADD COLUMN financial_account_id TEXT NOT NULL DEFAULT 'default'
                    REFERENCES financial_accounts(financial_account_id)
                    """
                )
            if legacy:
                connection.execute(
                    """
                    INSERT INTO transactions (transaction_id, date, description, amount_cents, category)
                    SELECT transaction_id, date, description, amount_cents, category FROM legacy_transactions
                    """
                )
                if legacy_receipts:
                    connection.execute(
                        """
                        INSERT INTO receipts (transaction_id, image_hash, merchant, purchase_date, image)
                        SELECT transaction_id, image_hash, merchant, purchase_date, image FROM legacy_receipts
                        """
                    )
                    connection.execute("DROP TABLE legacy_receipts")
                connection.execute("DROP TABLE legacy_transactions")
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise sqlite3.IntegrityError("Financial account migration left an invalid reference.")
    finally:
        connection.execute("PRAGMA foreign_keys = ON")
