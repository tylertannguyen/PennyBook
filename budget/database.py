"""Persistent budgeting data, with atomic imports and integer-cent arithmetic."""

from collections.abc import Collection
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
import re
import sqlite3
from typing import Literal

from budget.importer import CsvMapping, Transaction, amount_to_cents, parse_csv
from budget.receipts import ReceiptAttachment, ReceiptFields, validate_receipt_image
from budget.recurring import RecurringCharge, detect_recurring_charges, normalize_description


CATEGORIES = (
    "Uncategorized",
    "Housing",
    "Groceries",
    "Dining",
    "Transport",
    "Utilities",
    "Health",
    "Shopping",
    "Entertainment",
    "Travel",
    "Income",
    "Other",
)


@dataclass(frozen=True)
class ImportResult:
    added: int
    skipped: int


@dataclass(frozen=True)
class ImportBatch:
    batch_id: int
    filename: str
    imported_at: str
    rows_added: int
    rows_skipped: int
    undone_at: str | None


@dataclass(frozen=True)
class ImportUndoPreview:
    batch: ImportBatch
    transaction_count: int
    protected_transactions: list[dict]


class BudgetStorageError(RuntimeError):
    """A storage failure that can be reported without exposing driver details."""


class ImportUndoBlockedError(ValueError):
    """The selected batch owns transactions with receipt attachments."""

    def __init__(self, transactions: list[dict]):
        self.transactions = transactions
        super().__init__("This import includes transactions with attached receipts.")


@dataclass(frozen=True)
class ImportPreviewRow:
    transaction: Transaction
    status: Literal["new", "same_id", "possible_duplicate"]


@dataclass(frozen=True)
class ImportConflict:
    row_number: int
    transaction_id: str
    existing: dict
    incoming: dict


class ImportConflictError(ValueError):
    """One or more IDs have different original transaction details."""

    def __init__(self, conflicts: list[ImportConflict]):
        self.conflicts = conflicts
        super().__init__(f"{len(conflicts)} conflicting transaction ID(s); nothing saved.")


class ImportPreviewChangedError(ValueError):
    """The stored transactions affecting a preview changed before confirmation."""


@dataclass(frozen=True)
class MonthlySummary:
    credits_cents: int
    spending_cents: int
    net_cents: int


def _import_batch(row) -> ImportBatch:
    values = dict(row)
    for key in ("imported_at", "undone_at"):
        if isinstance(values[key], datetime):
            values[key] = values[key].astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
    return ImportBatch(**values)


def _original_fields(transaction: Transaction) -> dict:
    return {
        "transaction_id": transaction.transaction_id,
        "date": transaction.date,
        "description": transaction.description,
        "amount_cents": transaction.amount_cents,
    }


def _month_bounds(month: str) -> tuple[str, str]:
    if (
        not isinstance(month, str)
        or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", month)
        or month.startswith("0000-")
    ):
        raise ValueError("Month must be a valid YYYY-MM value.")
    # Imported dates are valid ISO dates, so inclusive lexical bounds also work
    # for February, December, and the largest supported year (9999).
    return f"{month}-01", f"{month}-31"


def _validate_budget_key(month: str, category: str) -> None:
    _month_bounds(month)
    if category not in CATEGORIES:
        raise ValueError(f"Unknown category {category!r}.")


class BudgetStore:
    """Budget operations shared by SQLite and PostgreSQL."""

    _conflict_scope = ""

    def _session(self, *, write: bool = False):
        raise NotImplementedError

    def preview_csv(self, data: bytes, mapping: CsvMapping | None = None) -> list[ImportPreviewRow]:
        """Validate the complete upload and review matches without writing."""
        transactions = parse_csv(data, mapping)
        with self._session() as connection:
            return self._plan_import(connection, transactions)

    def import_csv(
        self,
        data: bytes,
        *,
        mapping: CsvMapping | None = None,
        skip_duplicate_rows: Collection[int] = (),
        expected_preview: list[ImportPreviewRow] | None = None,
        filename: str | None = None,
    ) -> ImportResult:
        """Validate the preview, then save the chosen rows and their batch atomically."""
        transactions = parse_csv(data, mapping)
        skipped_rows = set(skip_duplicate_rows)
        with self._session(write=True) as connection:
            preview = self._plan_import(connection, transactions)
            if expected_preview is not None and preview != expected_preview:
                raise ImportPreviewChangedError("Saved transactions changed. Preview again before confirming.")
            possible_duplicates = {
                item.transaction.row_number for item in preview if item.status == "possible_duplicate"
            }
            if skipped_rows - possible_duplicates:
                raise ValueError("Only rows flagged as possible duplicates can be selected to skip.")

            adding = [
                item.transaction for item in preview
                if item.status != "same_id" and item.transaction.row_number not in skipped_rows
            ]
            connection.executemany(
                """
                INSERT INTO transactions (transaction_id, date, description, amount_cents)
                VALUES (?, ?, ?, ?)
                """,
                [(item.transaction_id, item.date, item.description, item.amount_cents) for item in adding],
            )
            result = ImportResult(added=len(adding), skipped=len(transactions) - len(adding))
            batch_id = connection.execute(
                """
                INSERT INTO import_batches (filename, rows_added, rows_skipped)
                VALUES (?, ?, ?) RETURNING batch_id
                """,
                (filename or "Unnamed CSV", result.added, result.skipped),
            ).fetchone()["batch_id"]
            connection.executemany(
                "INSERT INTO import_batch_transactions (batch_id, transaction_id) VALUES (?, ?)",
                [(batch_id, item.transaction_id) for item in adding],
            )
        return result

    def list_import_batches(self) -> list[ImportBatch]:
        """Return successful imports newest first, including no-op and undone batches."""
        with self._session() as connection:
            rows = connection.execute(
                """
                SELECT batch_id, filename, imported_at, rows_added, rows_skipped, undone_at
                FROM import_batches ORDER BY batch_id DESC
                """
            ).fetchall()
        return [_import_batch(row) for row in rows]

    def preview_import_undo(self) -> ImportUndoPreview | None:
        """Describe the latest active batch that added rows, without changing it."""
        with self._session() as connection:
            return self._plan_import_undo(connection)

    def _plan_import_undo(self, connection) -> ImportUndoPreview | None:
        row = connection.execute(
            """
            SELECT batch_id, filename, imported_at, rows_added, rows_skipped, undone_at
            FROM import_batches WHERE undone_at IS NULL AND rows_added > 0
            ORDER BY batch_id DESC LIMIT 1
            """
        ).fetchone()
        if row is None:
            return None

        batch = _import_batch(row)
        count = connection.execute(
            """
            SELECT count(*) AS transaction_count FROM import_batch_transactions AS owned
            JOIN transactions USING (transaction_id) WHERE owned.batch_id = ?
            """,
            (batch.batch_id,),
        ).fetchone()["transaction_count"]
        protected = connection.execute(
            """
            SELECT t.transaction_id, t.date, t.description, t.amount_cents
            FROM import_batch_transactions AS owned
            JOIN transactions AS t USING (transaction_id)
            WHERE owned.batch_id = ? AND EXISTS (
                SELECT 1 FROM receipts WHERE receipts.transaction_id = t.transaction_id
            )
            ORDER BY t.date, t.transaction_id
            """,
            (batch.batch_id,),
        ).fetchall()
        return ImportUndoPreview(batch, count, [dict(item) for item in protected])

    def undo_import(self, batch_id: int, *, expected_count: int) -> int:
        """Remove only the reviewed batch's transactions and retain its history."""
        with self._session(write=True) as connection:
            # The write transaction also serializes concurrent receipt attachments.
            preview = self._plan_import_undo(connection)
            if preview is None or preview.batch.batch_id != batch_id or preview.transaction_count != expected_count:
                raise ValueError("The latest import changed. Review Import History again before undoing.")
            if preview.protected_transactions:
                raise ImportUndoBlockedError(preview.protected_transactions)

            removed = connection.execute(
                """
                DELETE FROM transactions WHERE transaction_id IN (
                    SELECT transaction_id FROM import_batch_transactions WHERE batch_id = ?
                )
                """,
                (batch_id,),
            ).rowcount
            connection.execute(
                "UPDATE import_batches SET undone_at = CURRENT_TIMESTAMP WHERE batch_id = ?",
                (batch_id,),
            )
        return removed

    def _plan_import(
        self, connection, transactions: list[Transaction],
    ) -> list[ImportPreviewRow]:
        original_by_id: dict[str, dict] = {}
        saved_descriptions: dict[tuple[str, int], set[str]] = {}
        preview: list[ImportPreviewRow] = []
        conflicts: list[ImportConflict] = []
        for transaction in transactions:
            incoming = _original_fields(transaction)
            transaction_id = transaction.transaction_id
            if transaction_id in original_by_id:
                existing = original_by_id[transaction_id]
            else:
                stored = connection.execute(
                    """
                    SELECT transaction_id, date, description, amount_cents
                    FROM transactions WHERE transaction_id = ?
                    """,
                    (transaction_id,),
                ).fetchone()
                existing = dict(stored) if stored is not None else None
                original_by_id[transaction_id] = incoming if existing is None else existing

            if existing is not None:
                if existing == incoming:
                    preview.append(ImportPreviewRow(transaction, "same_id"))
                else:
                    conflicts.append(
                        ImportConflict(transaction.row_number, transaction_id, existing, incoming)
                    )
                continue

            key = (transaction.date, transaction.amount_cents)
            if key not in saved_descriptions:
                saved_descriptions[key] = {
                    normalize_description(row["description"])
                    for row in connection.execute(
                        "SELECT description FROM transactions WHERE date = ? AND amount_cents = ?",
                        key,
                    )
                }
            if normalize_description(transaction.description) in saved_descriptions[key]:
                preview.append(ImportPreviewRow(transaction, "possible_duplicate"))
            else:
                preview.append(ImportPreviewRow(transaction, "new"))

        if conflicts:
            raise ImportConflictError(conflicts)
        return preview

    def list_months(self) -> list[str]:
        with self._session() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT substr(date, 1, 7) AS month
                FROM transactions ORDER BY month DESC
                """
            ).fetchall()
        return [row["month"] for row in rows]

    def list_transactions(self, month: str) -> list[dict]:
        bounds = _month_bounds(month)
        with self._session() as connection:
            rows = connection.execute(
                """
                SELECT transaction_id, date, description, amount_cents, category
                FROM transactions WHERE date >= ? AND date <= ?
                ORDER BY date DESC, transaction_id ASC
                """,
                bounds,
            ).fetchall()
        return [dict(row) for row in rows]

    def receipt_candidates(self, fields: ReceiptFields) -> list[dict]:
        """Find expenses with the same total and a posting date within three days."""
        with self._session() as connection:
            return [dict(row) for row in self._receipt_candidates(connection, fields)]

    def _receipt_candidates(self, connection, fields: ReceiptFields):
        return connection.execute(
            """
            SELECT transaction_id, date, description, amount_cents FROM transactions
            WHERE amount_cents = ? AND date BETWEEN ? AND ?
            ORDER BY date, transaction_id
            """,
            (-fields.total_cents, *fields.match_dates()),
        ).fetchall()

    def attach_receipt(self, transaction_id: str, fields: ReceiptFields, image: bytes) -> bool:
        """Attach a verified image to a matching expense once per transaction."""
        validate_receipt_image(image)
        image_hash = sha256(image).hexdigest()
        with self._session(write=True) as connection:
            matches = self._receipt_candidates(connection, fields)
            if not any(row["transaction_id"] == transaction_id for row in matches):
                raise ValueError("That expense no longer matches the receipt total and purchase date.")
            result = connection.execute(
                f"""
                INSERT INTO receipts (transaction_id, image_hash, merchant, purchase_date, image)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT ({self._conflict_scope}transaction_id, image_hash) DO NOTHING
                """,
                (transaction_id, image_hash, fields.merchant.strip(), fields.purchase_date.isoformat(), image),
            )
            return result.rowcount == 1

    def list_receipts(self, transaction_id: str) -> list[ReceiptAttachment]:
        with self._session() as connection:
            rows = connection.execute(
                """
                SELECT image_hash, merchant, purchase_date, image
                FROM receipts WHERE transaction_id = ? ORDER BY purchase_date DESC, image_hash
                """,
                (transaction_id,),
            ).fetchall()
        return [ReceiptAttachment(**dict(row)) for row in rows]

    def remove_receipt(self, transaction_id: str, image_hash: str) -> None:
        """Delete only the specified attachment from the chosen transaction."""
        with self._session(write=True) as connection:
            connection.execute(
                "DELETE FROM receipts WHERE transaction_id = ? AND image_hash = ?",
                (transaction_id, image_hash),
            )

    def monthly_summary(self, month: str) -> MonthlySummary:
        bounds = _month_bounds(month)
        with self._session() as connection:
            rows = connection.execute(
                "SELECT amount_cents FROM transactions WHERE date >= ? AND date <= ?",
                bounds,
            ).fetchall()
        # Python integers avoid SQLite SUM's signed 64-bit aggregate overflow.
        credits = sum(row["amount_cents"] for row in rows if row["amount_cents"] > 0)
        spending = sum(-row["amount_cents"] for row in rows if row["amount_cents"] < 0)
        return MonthlySummary(credits, spending, credits - spending)

    def spending_by_category(self, month: str) -> dict[str, int]:
        bounds = _month_bounds(month)
        with self._session() as connection:
            rows = connection.execute(
                """
                SELECT category, amount_cents FROM transactions
                WHERE date >= ? AND date <= ? AND amount_cents < 0
                """,
                bounds,
            ).fetchall()
        spending: dict[str, int] = {}
        for row in rows:
            category = row["category"]
            spending[category] = spending.get(category, 0) - row["amount_cents"]
        return dict(sorted(spending.items(), key=lambda item: (-item[1], item[0])))

    def list_budget_limits(self, month: str) -> dict[str, int]:
        """Return saved category limits in cents for one month."""
        _month_bounds(month)
        with self._session() as connection:
            rows = connection.execute(
                """
                SELECT category, limit_cents FROM category_budgets
                WHERE month = ? ORDER BY category
                """,
                (month,),
            ).fetchall()
        return {row["category"]: row["limit_cents"] for row in rows}

    def set_budget_limit(self, month: str, category: str, limit_usd: str) -> None:
        """Save or replace one category's limit from a decimal USD string."""
        _validate_budget_key(month, category)
        limit_cents = amount_to_cents(limit_usd)
        if limit_cents <= 0:
            raise ValueError("The spending limit must be greater than zero.")

        with self._session(write=True) as connection:
            connection.execute(
                f"""
                INSERT INTO category_budgets (month, category, limit_cents)
                VALUES (?, ?, ?)
                ON CONFLICT ({self._conflict_scope}month, category)
                DO UPDATE SET limit_cents = excluded.limit_cents
                """,
                (month, category, limit_cents),
            )

    def remove_budget_limit(self, month: str, category: str) -> None:
        """Remove one category's limit for one month, if present."""
        _validate_budget_key(month, category)
        with self._session(write=True) as connection:
            connection.execute(
                "DELETE FROM category_budgets WHERE month = ? AND category = ?",
                (month, category),
            )

    def update_categories(self, changes: dict[str, str]) -> None:
        """Validate all edits, then save the category batch atomically."""
        for category in changes.values():
            if category not in CATEGORIES:
                raise ValueError(f"Unknown category: {category!r}")
        if not changes:
            return
        with self._session(write=True) as connection:
            for transaction_id in changes:
                exists = connection.execute(
                    "SELECT 1 FROM transactions WHERE transaction_id = ?",
                    (transaction_id,),
                ).fetchone()
                if exists is None:
                    raise ValueError(f"Unknown transaction ID: {transaction_id!r}")
            connection.executemany(
                "UPDATE transactions SET category = ? WHERE transaction_id = ?",
                [(category, transaction_id) for transaction_id, category in changes.items()],
            )

    def _recurring_charges(self, connection) -> list[RecurringCharge]:
        rows = connection.execute(
            """
            SELECT transaction_id, date, description, amount_cents
            FROM transactions WHERE amount_cents < 0
            """
        ).fetchall()
        decisions = {
            (row["normalized_description"], row["amount_cents"]): row["decision"]
            for row in connection.execute(
                "SELECT normalized_description, amount_cents, decision FROM recurring_decisions"
            )
        }
        return [
            replace(
                charge,
                decision=decisions.get(
                    (charge.normalized_description, charge.amount_cents), "pending"
                ),
            )
            for charge in detect_recurring_charges(dict(row) for row in rows)
        ]

    def list_recurring_charges(self) -> list[RecurringCharge]:
        """Detect using all expenses, then overlay any saved review decisions."""
        with self._session() as connection:
            return self._recurring_charges(connection)

    def set_recurring_decision(
        self, normalized_description: str, amount_cents: int, decision: str
    ) -> None:
        """Confirm or dismiss a currently eligible suggestion atomically."""
        if decision not in ("confirmed", "dismissed"):
            raise ValueError("Decision must be 'confirmed' or 'dismissed'.")
        if (
            not isinstance(normalized_description, str)
            or not isinstance(amount_cents, int)
            or isinstance(amount_cents, bool)
            or amount_cents >= 0
        ):
            raise ValueError("A recurring charge needs a description and negative integer cents.")
        with self._session(write=True) as connection:
            if not any(
                charge.normalized_description == normalized_description
                and charge.amount_cents == amount_cents
                for charge in self._recurring_charges(connection)
            ):
                raise ValueError("This recurring charge is no longer eligible for review.")
            connection.execute(
                f"""
                INSERT INTO recurring_decisions
                    (normalized_description, amount_cents, decision)
                VALUES (?, ?, ?)
                ON CONFLICT ({self._conflict_scope}normalized_description, amount_cents)
                DO UPDATE SET decision = excluded.decision
                """,
                (normalized_description, amount_cents, decision),
            )

    def confirmed_recurring_total(self) -> int:
        """Return positive monthly cents for currently eligible confirmed groups."""
        return sum(
            -charge.amount_cents
            for charge in self.list_recurring_charges()
            if charge.decision == "confirmed"
        )


class BudgetDatabase(BudgetStore):
    """A local SQLite file; connections are closed after every operation."""

    def __init__(self, path: str | Path):
        if str(path) == ":memory:":
            raise ValueError("Use a file path so data persists between connections.")
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS transactions (
                    transaction_id TEXT PRIMARY KEY NOT NULL,
                    date TEXT NOT NULL,
                    description TEXT NOT NULL,
                    amount_cents INTEGER NOT NULL
                        CHECK (typeof(amount_cents) = 'integer'),
                    category TEXT NOT NULL DEFAULT 'Uncategorized'
                        CHECK (category IN (
                            'Uncategorized', 'Housing', 'Groceries', 'Dining',
                            'Transport', 'Utilities', 'Health', 'Shopping',
                            'Entertainment', 'Travel', 'Income', 'Other'
                        ))
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS transactions_date ON transactions(date)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS import_batches (
                    batch_id INTEGER PRIMARY KEY,
                    filename TEXT NOT NULL,
                    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    rows_added INTEGER NOT NULL CHECK (rows_added >= 0),
                    rows_skipped INTEGER NOT NULL CHECK (rows_skipped >= 0),
                    undone_at TEXT
                )
                """
            )
            # Keep the historical IDs after undo, even if a later batch uses them again.
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS import_batch_transactions (
                    batch_id INTEGER NOT NULL REFERENCES import_batches(batch_id),
                    transaction_id TEXT NOT NULL,
                    PRIMARY KEY (batch_id, transaction_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS recurring_decisions (
                    normalized_description TEXT NOT NULL,
                    amount_cents INTEGER NOT NULL
                        CHECK (typeof(amount_cents) = 'integer' AND amount_cents < 0),
                    decision TEXT NOT NULL
                        CHECK (decision IN ('confirmed', 'dismissed')),
                    PRIMARY KEY (normalized_description, amount_cents)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS category_budgets (
                    month TEXT NOT NULL,
                    category TEXT NOT NULL,
                    limit_cents INTEGER NOT NULL
                        CHECK (typeof(limit_cents) = 'integer' AND limit_cents > 0),
                    PRIMARY KEY (month, category)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS receipts (
                    transaction_id TEXT NOT NULL REFERENCES transactions(transaction_id) ON DELETE CASCADE,
                    image_hash TEXT NOT NULL,
                    merchant TEXT NOT NULL CHECK (length(trim(merchant)) > 0),
                    purchase_date TEXT NOT NULL,
                    image BLOB NOT NULL CHECK (typeof(image) = 'blob'),
                    PRIMARY KEY (transaction_id, image_hash)
                )
                """
            )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def _session(self, *, write: bool = False):
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection
