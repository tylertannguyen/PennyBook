"""Persistent budgeting data, with atomic imports and integer-cent arithmetic."""

from collections.abc import Collection
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
import re
import sqlite3
from typing import Literal, NamedTuple
from uuid import uuid4

from budget.bills import BILL_FREQUENCIES, BillOverride, ManualBill, charge_key
from budget.goals import ALLOCATION_TYPES, GoalContribution, MonthlyPlan, PlanAllocation, SavingsGoal
from budget.importer import CsvMapping, Transaction, amount_to_cents, parse_csv
from budget.receipts import ReceiptAttachment, ReceiptFields, validate_receipt_image
from budget.recurring import RecurringCharge, detect_recurring_charges, normalize_description
from budget.spending import SpendingComparison, compare_spending, comparison_periods, expense_total, expenses_by_category
from budget.sqlite_schema import initialize_sqlite
from budget.transfers import TransferPair, matches_transfer, suggest_transfers, transfer_window


DEFAULT_ACCOUNT_ID = "default"
ACCOUNT_TYPES = {"checking": "Checking", "savings": "Savings", "credit_card": "Credit card"}
UNCATEGORIZED = "Uncategorized"
CATEGORIES = (
    UNCATEGORIZED,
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


_IS_TRANSFER = """
    EXISTS (
        SELECT 1 FROM transfer_pairs AS pair
        WHERE (pair.outgoing_account_id, pair.outgoing_transaction_id) = (t.financial_account_id, t.transaction_id)
           OR (pair.incoming_account_id, pair.incoming_transaction_id) = (t.financial_account_id, t.transaction_id)
    )
"""


class TransactionRef(NamedTuple):
    financial_account_id: str
    transaction_id: str

    @classmethod
    def from_row(cls, row) -> "TransactionRef":
        return cls(row["financial_account_id"], row["transaction_id"])


@dataclass(frozen=True)
class FinancialAccount:
    financial_account_id: str
    name: str
    kind: str


def _ref(transaction: str | TransactionRef) -> TransactionRef:
    return TransactionRef(DEFAULT_ACCOUNT_ID, transaction) if isinstance(transaction, str) else transaction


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
    financial_account_id: str
    financial_account_name: str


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
    proposed_category: str = UNCATEGORIZED
    financial_account_id: str = DEFAULT_ACCOUNT_ID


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


def _category_rule_key(normalized_description: str) -> str:
    # Keep the unique index small even when a statement supplies a long memo.
    return sha256(normalized_description.encode("utf-8")).hexdigest()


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


def _bill_cents(amount_usd: str) -> int:
    amount = amount_to_cents(amount_usd.strip())
    if amount <= 0:
        raise ValueError("Enter a bill amount greater than zero.")
    return amount


def _plan_cents(amount_usd: str, label: str, *, allow_zero: bool = False) -> int:
    try:
        amount = amount_to_cents(amount_usd.strip())
    except ValueError as error:
        raise ValueError(f"{label} {error}.") from error
    if amount < (0 if allow_zero else 1):
        minimum = "zero or more" if allow_zero else "greater than zero"
        raise ValueError(f"{label} must be {minimum}.")
    return amount


class BudgetStore:
    """Budget operations shared by SQLite and PostgreSQL."""

    _conflict_scope = ""

    def _session(self, *, write: bool = False):
        raise NotImplementedError

    def _ensure_default_account(self, connection) -> None:
        connection.execute(
            f"""
            INSERT INTO financial_accounts (financial_account_id, name, kind)
            VALUES (?, 'Default account', 'checking')
            ON CONFLICT ({self._conflict_scope}financial_account_id) DO NOTHING
            """,
            (DEFAULT_ACCOUNT_ID,),
        )

    def list_accounts(self) -> list[FinancialAccount]:
        with self._session() as connection:
            rows = connection.execute(
                "SELECT financial_account_id, name, kind FROM financial_accounts ORDER BY name, financial_account_id",
            ).fetchall()
        return [FinancialAccount(**dict(row)) for row in rows]

    def create_account(self, name: str, kind: str) -> FinancialAccount:
        name = name.strip()
        if not name:
            raise ValueError("Enter an account name.")
        if kind not in ACCOUNT_TYPES:
            raise ValueError("Choose Checking, Savings, or Credit card.")
        account = FinancialAccount(uuid4().hex, name, kind)
        with self._session(write=True) as connection:
            inserted = connection.execute(
                f"""
                INSERT INTO financial_accounts (financial_account_id, name, kind) VALUES (?, ?, ?)
                ON CONFLICT ({self._conflict_scope}name) DO NOTHING
                """,
                (account.financial_account_id, account.name, account.kind),
            ).rowcount
            if not inserted:
                raise ValueError("An account with that name already exists.")
        return account

    def preview_csv(
        self, data: bytes, mapping: CsvMapping | None = None, *, financial_account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> list[ImportPreviewRow]:
        """Validate and review matches within the destination account without writing."""
        transactions = parse_csv(data, mapping)
        with self._session() as connection:
            return self._plan_import(connection, transactions, financial_account_id)

    def import_csv(
        self,
        data: bytes,
        *,
        mapping: CsvMapping | None = None,
        skip_duplicate_rows: Collection[int] = (),
        expected_preview: list[ImportPreviewRow] | None = None,
        filename: str | None = None,
        financial_account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> ImportResult:
        """Validate the preview, then save the chosen rows and their batch atomically."""
        transactions = parse_csv(data, mapping)
        skipped_rows = set(skip_duplicate_rows)
        with self._session(write=True) as connection:
            preview = self._plan_import(connection, transactions, financial_account_id)
            if expected_preview is not None and preview != expected_preview:
                raise ImportPreviewChangedError("Saved transactions or category rules changed. Preview again before confirming.")
            possible_duplicates = {
                item.transaction.row_number for item in preview if item.status == "possible_duplicate"
            }
            if skipped_rows - possible_duplicates:
                raise ValueError("Only rows flagged as possible duplicates can be selected to skip.")

            adding = [
                item for item in preview
                if item.status != "same_id" and item.transaction.row_number not in skipped_rows
            ]
            connection.executemany(
                """
                INSERT INTO transactions (financial_account_id, transaction_id, date, description, amount_cents, category)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        financial_account_id, item.transaction.transaction_id, item.transaction.date,
                        item.transaction.description, item.transaction.amount_cents, item.proposed_category,
                    )
                    for item in adding
                ],
            )
            result = ImportResult(added=len(adding), skipped=len(transactions) - len(adding))
            batch_id = connection.execute(
                """
                INSERT INTO import_batches (financial_account_id, filename, rows_added, rows_skipped)
                VALUES (?, ?, ?, ?) RETURNING batch_id
                """,
                (financial_account_id, filename or "Unnamed CSV", result.added, result.skipped),
            ).fetchone()["batch_id"]
            connection.executemany(
                "INSERT INTO import_batch_transactions (batch_id, transaction_id) VALUES (?, ?)",
                [(batch_id, item.transaction.transaction_id) for item in adding],
            )
        return result

    def list_import_batches(self) -> list[ImportBatch]:
        """Return successful imports newest first, including no-op and undone batches."""
        with self._session() as connection:
            rows = connection.execute(
                """
                SELECT batch_id, filename, imported_at, rows_added, rows_skipped, undone_at,
                       financial_account_id, financial_accounts.name AS financial_account_name
                FROM import_batches JOIN financial_accounts USING (financial_account_id)
                ORDER BY batch_id DESC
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
            SELECT batch_id, filename, imported_at, rows_added, rows_skipped, undone_at,
                   financial_account_id, financial_accounts.name AS financial_account_name
            FROM import_batches JOIN financial_accounts USING (financial_account_id)
            WHERE undone_at IS NULL AND rows_added > 0
            ORDER BY batch_id DESC LIMIT 1
            """
        ).fetchone()
        if row is None:
            return None

        batch = _import_batch(row)
        count = connection.execute(
            """
            SELECT count(*) AS transaction_count FROM import_batch_transactions AS owned
            JOIN transactions USING (transaction_id)
            WHERE owned.batch_id = ? AND financial_account_id = ?
            """,
            (batch.batch_id, batch.financial_account_id),
        ).fetchone()["transaction_count"]
        protected = connection.execute(
            """
            SELECT t.transaction_id, t.date, t.description, t.amount_cents,
                   t.financial_account_id, financial_accounts.name AS financial_account_name
            FROM import_batch_transactions AS owned
            JOIN transactions AS t USING (transaction_id)
            JOIN financial_accounts ON financial_accounts.financial_account_id = t.financial_account_id
            WHERE owned.batch_id = ? AND t.financial_account_id = ? AND EXISTS (
                SELECT 1 FROM receipts
                WHERE receipts.financial_account_id = t.financial_account_id
                    AND receipts.transaction_id = t.transaction_id
            )
            ORDER BY t.date, t.transaction_id
            """,
            (batch.batch_id, batch.financial_account_id),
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
                DELETE FROM transactions WHERE financial_account_id = ? AND transaction_id IN (
                    SELECT transaction_id FROM import_batch_transactions WHERE batch_id = ?
                )
                """,
                (preview.batch.financial_account_id, batch_id),
            ).rowcount
            connection.execute(
                "UPDATE import_batches SET undone_at = CURRENT_TIMESTAMP WHERE batch_id = ?",
                (batch_id,),
            )
        return removed

    def _plan_import(
        self, connection, transactions: list[Transaction], financial_account_id: str,
    ) -> list[ImportPreviewRow]:
        if connection.execute(
            "SELECT 1 FROM financial_accounts WHERE financial_account_id = ?", (financial_account_id,),
        ).fetchone() is None:
            raise ValueError("Choose a destination account in this workspace.")
        rules = self._category_rules(connection)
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
                    FROM transactions WHERE financial_account_id = ? AND transaction_id = ?
                    """,
                    (financial_account_id, transaction_id),
                ).fetchone()
                existing = dict(stored) if stored is not None else None
                original_by_id[transaction_id] = incoming if existing is None else existing

            if existing is not None:
                if existing == incoming:
                    preview.append(ImportPreviewRow(transaction, "same_id", financial_account_id=financial_account_id))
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
                        "SELECT description FROM transactions WHERE financial_account_id = ? "
                        "AND date = ? AND amount_cents = ?",
                        (financial_account_id, *key),
                    )
                }
            description = normalize_description(transaction.description)
            status = "possible_duplicate" if description in saved_descriptions[key] else "new"
            preview.append(ImportPreviewRow(
                transaction, status, rules.get(description, UNCATEGORIZED), financial_account_id,
            ))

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

    def _ledger_rows(self, connection, condition: str, parameters: tuple, *, oldest_first: bool = False) -> list[dict]:
        order = "t.date" if oldest_first else "t.date DESC"
        rows = connection.execute(
            f"""
            SELECT t.financial_account_id, t.transaction_id, t.date, t.description, t.amount_cents,
                   t.category, f.name AS financial_account_name, {_IS_TRANSFER} AS is_transfer
            FROM transactions AS t JOIN financial_accounts AS f USING (financial_account_id)
            WHERE {condition} ORDER BY {order}, t.transaction_id, t.financial_account_id
            """,
            parameters,
        ).fetchall()
        return [dict(row, is_transfer=bool(row["is_transfer"])) for row in rows]

    def list_transactions(self, month: str) -> list[dict]:
        bounds = _month_bounds(month)
        with self._session() as connection:
            return self._ledger_rows(connection, "t.date BETWEEN ? AND ?", bounds)

    def list_uncategorized_transactions(self) -> list[dict]:
        """Return the review inbox across all imported months."""
        with self._session() as connection:
            return self._ledger_rows(connection, f"t.category = ? AND NOT {_IS_TRANSFER}", (UNCATEGORIZED,))

    def receipt_candidates(self, fields: ReceiptFields) -> list[dict]:
        """Find expenses with the same total and a posting date within three days."""
        with self._session() as connection:
            return self._receipt_candidates(connection, fields)

    def _receipt_candidates(self, connection, fields: ReceiptFields) -> list[dict]:
        return self._ledger_rows(
            connection, "t.amount_cents = ? AND t.date BETWEEN ? AND ?",
            (-fields.total_cents, *fields.match_dates()), oldest_first=True,
        )

    def attach_receipt(self, transaction_id: str | TransactionRef, fields: ReceiptFields, image: bytes) -> bool:
        """Attach a verified image to a matching expense once per transaction."""
        validate_receipt_image(image)
        image_hash = sha256(image).hexdigest()
        ref = _ref(transaction_id)
        with self._session(write=True) as connection:
            matches = self._receipt_candidates(connection, fields)
            if not any(TransactionRef.from_row(row) == ref for row in matches):
                raise ValueError("That expense no longer matches the receipt total and purchase date.")
            result = connection.execute(
                f"""
                INSERT INTO receipts (financial_account_id, transaction_id, image_hash, merchant, purchase_date, image)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT ({self._conflict_scope}financial_account_id, transaction_id, image_hash) DO NOTHING
                """,
                (*ref, image_hash, fields.merchant.strip(), fields.purchase_date.isoformat(), image),
            )
            return result.rowcount == 1

    def list_receipts(self, transaction_id: str | TransactionRef) -> list[ReceiptAttachment]:
        with self._session() as connection:
            rows = connection.execute(
                """
                SELECT image_hash, merchant, purchase_date, image FROM receipts
                WHERE financial_account_id = ? AND transaction_id = ?
                ORDER BY purchase_date DESC, image_hash
                """,
                _ref(transaction_id),
            ).fetchall()
        return [ReceiptAttachment(**dict(row)) for row in rows]

    def remove_receipt(self, transaction_id: str | TransactionRef, image_hash: str) -> None:
        """Delete only the specified attachment from the chosen transaction."""
        with self._session(write=True) as connection:
            connection.execute(
                "DELETE FROM receipts WHERE financial_account_id = ? AND transaction_id = ? AND image_hash = ?",
                (*_ref(transaction_id), image_hash),
            )

    def transfer_review(self, month: str) -> tuple[list[TransferPair], list[TransferPair]]:
        """Return suggested and confirmed pairs touching the selected month."""
        _month_bounds(month)
        bounds = transfer_window(month)
        with self._session() as connection:
            transactions = self._ledger_rows(connection, "t.date BETWEEN ? AND ?", bounds)
            links = connection.execute(
                """
                SELECT outgoing_account_id, outgoing_transaction_id, incoming_account_id, incoming_transaction_id
                FROM transfer_pairs AS pair JOIN transactions AS t
                    ON (pair.outgoing_account_id, pair.outgoing_transaction_id) = (t.financial_account_id, t.transaction_id)
                WHERE t.date BETWEEN ? AND ? ORDER BY t.date DESC, t.transaction_id, t.financial_account_id
                """,
                bounds,
            ).fetchall()
        by_ref = {TransactionRef.from_row(row): row for row in transactions}
        confirmed = []
        for link in links:
            outgoing = by_ref[TransactionRef(link["outgoing_account_id"], link["outgoing_transaction_id"])]
            incoming = by_ref.get(TransactionRef(link["incoming_account_id"], link["incoming_transaction_id"]))
            if incoming is not None and (outgoing["date"][:7] == month or incoming["date"][:7] == month):
                confirmed.append(TransferPair(outgoing, incoming))
        suggested = suggest_transfers([row for row in transactions if not row["is_transfer"]], month)
        return suggested, confirmed

    def confirm_transfer(self, outgoing: TransactionRef, incoming: TransactionRef) -> None:
        """Recheck and link the explicitly selected pair under the workspace's write lock."""
        with self._session(write=True) as connection:
            rows = self._ledger_rows(
                connection,
                "(t.financial_account_id, t.transaction_id) IN ((?, ?), (?, ?))",
                (*outgoing, *incoming),
            )
            by_ref = {TransactionRef.from_row(row): row for row in rows}
            if len(by_ref) != 2 or not matches_transfer(by_ref[outgoing], by_ref[incoming]):
                raise ValueError("Choose opposite amounts in different accounts posted within three days.")
            if any(row["is_transfer"] for row in rows):
                raise ValueError("At least one of those transactions is already linked.")
            connection.execute(
                """
                INSERT INTO transfer_pairs
                    (outgoing_account_id, outgoing_transaction_id, incoming_account_id, incoming_transaction_id)
                VALUES (?, ?, ?, ?)
                """,
                (*outgoing, *incoming),
            )

    def unlink_transfer(self, outgoing: TransactionRef, incoming: TransactionRef) -> None:
        with self._session(write=True) as connection:
            removed = connection.execute(
                """
                DELETE FROM transfer_pairs WHERE outgoing_account_id = ? AND outgoing_transaction_id = ?
                    AND incoming_account_id = ? AND incoming_transaction_id = ?
                """,
                (*outgoing, *incoming),
            ).rowcount
            if not removed:
                raise ValueError("The selected transfer is no longer linked.")

    def monthly_summary(self, month: str) -> MonthlySummary:
        bounds = _month_bounds(month)
        with self._session() as connection:
            rows = connection.execute(
                f"SELECT amount_cents FROM transactions AS t WHERE t.date BETWEEN ? AND ? AND NOT {_IS_TRANSFER}",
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
                f"""
                SELECT category, amount_cents, {_IS_TRANSFER} AS is_transfer FROM transactions AS t
                WHERE t.date BETWEEN ? AND ? AND t.amount_cents < 0
                """,
                bounds,
            ).fetchall()
        spending = {category: expense_total(expenses) for category, expenses in expenses_by_category(rows).items()}
        return dict(sorted(spending.items(), key=lambda item: (-item[1], item[0])))

    def spending_comparison(
        self, month: str, today: date, *, financial_account_id: str | None = None,
    ) -> SpendingComparison:
        """Compare spending and keep its contributing ledger rows from one snapshot."""
        start, _ = _month_bounds(month)
        current, previous = comparison_periods(date.fromisoformat(start), today)
        condition = "t.date BETWEEN ? AND ?"
        account = ()
        if financial_account_id is not None:
            condition += " AND t.financial_account_id = ?"
            account = (financial_account_id,)

        with self._session() as connection:
            current_rows, previous_rows = [
                self._ledger_rows(connection, condition, (period.start.isoformat(), period.end.isoformat(), *account))
                if period is not None else []
                for period in (current, previous)
            ]
        return compare_spending(current, previous, current_rows, previous_rows)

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

    def list_planning_months(self) -> list[str]:
        with self._session() as connection:
            rows = connection.execute(
                "SELECT month FROM monthly_plans UNION SELECT month FROM category_budgets ORDER BY month DESC"
            ).fetchall()
        return [row["month"] for row in rows]

    def monthly_plan(self, month: str) -> MonthlyPlan:
        _month_bounds(month)
        with self._session() as connection:
            plan = connection.execute(
                "SELECT expected_income_cents, planned_expenses_cents FROM monthly_plans WHERE month = ?", (month,),
            ).fetchone()
            if plan is None:
                return MonthlyPlan()
            allocations = connection.execute(
                """
                SELECT allocation_id, name, kind, amount_cents, goal_id FROM plan_allocations
                WHERE month = ? ORDER BY name, allocation_id
                """,
                (month,),
            ).fetchall()
        return MonthlyPlan(**dict(plan), allocations=tuple(PlanAllocation(**dict(row)) for row in allocations))

    def save_monthly_plan(self, month: str, expected_income_usd: str, planned_expenses_usd: str) -> None:
        _month_bounds(month)
        income = _plan_cents(expected_income_usd, "Expected income", allow_zero=True)
        expenses = _plan_cents(planned_expenses_usd, "Planned expenses", allow_zero=True)
        with self._session(write=True) as connection:
            connection.execute(
                f"""
                INSERT INTO monthly_plans (month, expected_income_cents, planned_expenses_cents)
                VALUES (?, ?, ?)
                ON CONFLICT ({self._conflict_scope}month)
                DO UPDATE SET expected_income_cents = excluded.expected_income_cents,
                              planned_expenses_cents = excluded.planned_expenses_cents
                """,
                (month, income, expenses),
            )

    def save_plan_allocation(
        self, month: str, name: str, kind: str, amount_usd: str, *,
        goal_id: str | None = None, allocation_id: str | None = None,
    ) -> str:
        _month_bounds(month)
        name = name.strip()
        if not name:
            raise ValueError("Enter an allocation name.")
        if kind not in ALLOCATION_TYPES:
            raise ValueError("Choose Savings or Investing.")
        amount = _plan_cents(amount_usd, "Allocation amount")
        with self._session(write=True) as connection:
            if goal_id is not None:
                self._require_savings_goal(connection, goal_id)
            if allocation_id is None:
                allocation_id = uuid4().hex
                connection.execute(
                    f"INSERT INTO monthly_plans (month) VALUES (?) ON CONFLICT ({self._conflict_scope}month) DO NOTHING",
                    (month,),
                )
                connection.execute(
                    """
                    INSERT INTO plan_allocations (allocation_id, month, name, kind, amount_cents, goal_id)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (allocation_id, month, name, kind, amount, goal_id),
                )
            else:
                changed = connection.execute(
                    """
                    UPDATE plan_allocations SET name = ?, kind = ?, amount_cents = ?, goal_id = ?
                    WHERE month = ? AND allocation_id = ?
                    """,
                    (name, kind, amount, goal_id, month, allocation_id),
                ).rowcount
                if not changed:
                    raise ValueError("That allocation no longer exists in this month.")
        return allocation_id

    def remove_plan_allocation(self, month: str, allocation_id: str) -> None:
        _month_bounds(month)
        with self._session(write=True) as connection:
            removed = connection.execute(
                "DELETE FROM plan_allocations WHERE month = ? AND allocation_id = ?", (month, allocation_id),
            ).rowcount
            if not removed:
                raise ValueError("That allocation no longer exists in this month.")

    def list_savings_goals(self) -> list[SavingsGoal]:
        with self._session() as connection:
            goals = connection.execute(
                "SELECT goal_id, name, target_cents, deadline FROM savings_goals ORDER BY name, goal_id"
            ).fetchall()
            contributions = connection.execute(
                """
                SELECT contribution_id, goal_id, contribution_date, amount_cents FROM goal_contributions
                ORDER BY contribution_date DESC, contribution_id
                """
            ).fetchall()
        by_goal: dict[str, list[GoalContribution]] = {}
        for row in contributions:
            by_goal.setdefault(row["goal_id"], []).append(GoalContribution(
                row["contribution_id"], date.fromisoformat(row["contribution_date"]), row["amount_cents"],
            ))
        return [
            SavingsGoal(
                row["goal_id"], row["name"], row["target_cents"],
                date.fromisoformat(row["deadline"]) if row["deadline"] is not None else None,
                tuple(by_goal.get(row["goal_id"], ())),
            )
            for row in goals
        ]

    def _require_savings_goal(self, connection, goal_id: str) -> None:
        if connection.execute("SELECT 1 FROM savings_goals WHERE goal_id = ?", (goal_id,)).fetchone() is None:
            raise ValueError("That savings goal no longer exists.")

    def save_savings_goal(
        self, name: str, target_usd: str, deadline: date | None = None, *, goal_id: str | None = None,
    ) -> str:
        name = name.strip()
        if not name:
            raise ValueError("Enter a goal name.")
        if deadline is not None and type(deadline) is not date:
            raise ValueError("Choose a valid goal deadline or leave it blank.")
        target = _plan_cents(target_usd, "Goal target")
        values = (name, target, deadline.isoformat() if deadline is not None else None)
        with self._session(write=True) as connection:
            if goal_id is None:
                goal_id = uuid4().hex
                connection.execute(
                    "INSERT INTO savings_goals (name, target_cents, deadline, goal_id) VALUES (?, ?, ?, ?)",
                    (*values, goal_id),
                )
            else:
                changed = connection.execute(
                    "UPDATE savings_goals SET name = ?, target_cents = ?, deadline = ? WHERE goal_id = ?",
                    (*values, goal_id),
                ).rowcount
                if not changed:
                    raise ValueError("That savings goal no longer exists.")
        return goal_id

    def save_goal_contribution(
        self, goal_id: str, contribution_date: date | None, amount_usd: str, *, contribution_id: str | None = None,
    ) -> str:
        if type(contribution_date) is not date:
            raise ValueError("Choose a contribution date.")
        amount = _plan_cents(amount_usd, "Contribution amount")
        values = (contribution_date.isoformat(), amount, goal_id)
        with self._session(write=True) as connection:
            if contribution_id is None:
                self._require_savings_goal(connection, goal_id)
                contribution_id = uuid4().hex
                connection.execute(
                    """
                    INSERT INTO goal_contributions (contribution_date, amount_cents, goal_id, contribution_id)
                    VALUES (?, ?, ?, ?)
                    """,
                    (*values, contribution_id),
                )
            else:
                changed = connection.execute(
                    """
                    UPDATE goal_contributions SET contribution_date = ?, amount_cents = ?
                    WHERE goal_id = ? AND contribution_id = ?
                    """,
                    (*values, contribution_id),
                ).rowcount
                if not changed:
                    raise ValueError("That contribution no longer exists for this goal.")
        return contribution_id

    def remove_goal_contribution(self, goal_id: str, contribution_id: str) -> None:
        with self._session(write=True) as connection:
            removed = connection.execute(
                "DELETE FROM goal_contributions WHERE goal_id = ? AND contribution_id = ?",
                (goal_id, contribution_id),
            ).rowcount
            if not removed:
                raise ValueError("That contribution no longer exists for this goal.")

    def list_category_rules(self) -> dict[str, str]:
        """Return this workspace's saved exact-description rules."""
        with self._session() as connection:
            return self._category_rules(connection)

    def _category_rules(self, connection) -> dict[str, str]:
        rows = connection.execute(
            "SELECT normalized_description, category FROM category_rules ORDER BY normalized_description"
        ).fetchall()
        return {row["normalized_description"]: row["category"] for row in rows}

    def remove_category_rule(self, description: str) -> None:
        normalized = normalize_description(description)
        with self._session(write=True) as connection:
            connection.execute(
                "DELETE FROM category_rules WHERE description_key = ? AND normalized_description = ?",
                (_category_rule_key(normalized), normalized),
            )

    def update_categories(
        self, changes: dict[str | TransactionRef, str], *, remember_rule: bool = False, only_uncategorized: bool = False,
    ) -> None:
        """Save category edits and an optional single-row rule in one transaction."""
        for category in changes.values():
            if category not in CATEGORIES:
                raise ValueError(f"Unknown category: {category!r}")
        if remember_rule and (len(changes) != 1 or UNCATEGORIZED in changes.values()):
            raise ValueError("To save a rule, assign a category to one transaction at a time.")
        if not changes:
            return

        keyed_changes = {_ref(transaction): category for transaction, category in changes.items()}
        with self._session(write=True) as connection:
            rule = None
            for ref, category in keyed_changes.items():
                row = connection.execute(
                    f"""
                    SELECT description, category, {_IS_TRANSFER} AS is_transfer FROM transactions AS t
                    WHERE t.financial_account_id = ? AND t.transaction_id = ?
                    """,
                    ref,
                ).fetchone()
                if row is None:
                    raise ValueError(f"Unknown transaction ID: {ref.transaction_id!r}")
                if row["is_transfer"]:
                    raise ValueError("Unlink the transfer before changing its category.")
                if only_uncategorized and row["category"] != UNCATEGORIZED:
                    raise ValueError("A selected transaction has already been categorized. Review the remaining rows.")
                if remember_rule:
                    description = normalize_description(row["description"])
                    if not description:
                        raise ValueError("A category rule requires a transaction description.")
                    rule = (_category_rule_key(description), description, category)

            connection.executemany(
                "UPDATE transactions SET category = ? WHERE financial_account_id = ? AND transaction_id = ?",
                [(category, *ref) for ref, category in keyed_changes.items()],
            )
            if rule is not None:
                saved = connection.execute(
                    f"""
                    INSERT INTO category_rules (description_key, normalized_description, category)
                    VALUES (?, ?, ?)
                    ON CONFLICT ({self._conflict_scope}description_key)
                    DO UPDATE SET category = excluded.category
                    WHERE category_rules.normalized_description = excluded.normalized_description
                    """,
                    rule,
                )
                if saved.rowcount != 1:
                    raise ValueError("Could not save a category rule for that description.")

    def _recurring_charges(self, connection) -> list[RecurringCharge]:
        rows = connection.execute(
            f"""
            SELECT transaction_id, date, description, amount_cents
            FROM transactions AS t WHERE t.amount_cents < 0 AND NOT {_IS_TRANSFER}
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

    def bill_settings(self) -> tuple[list[ManualBill], dict[tuple[str, int], BillOverride]]:
        """Load both sets of forecast settings from the current workspace."""
        with self._session() as connection:
            manual = connection.execute(
                "SELECT bill_id, name, amount_cents, due_date, frequency FROM manual_bills ORDER BY name, bill_id"
            ).fetchall()
            overrides = connection.execute(
                """
                SELECT normalized_description, observed_amount_cents, due_date, observed_charge_date, amount_cents
                FROM bill_overrides
                """
            ).fetchall()
        bills = [ManualBill(**dict(row, due_date=date.fromisoformat(row["due_date"]))) for row in manual]
        by_charge = {
            (row["normalized_description"], row["observed_amount_cents"]): BillOverride(
                date.fromisoformat(row["due_date"]) if row["due_date"] is not None else None,
                date.fromisoformat(row["observed_charge_date"]) if row["observed_charge_date"] is not None else None,
                row["amount_cents"],
            )
            for row in overrides
        }
        return bills, by_charge

    def save_manual_bill(
        self, name: str, amount_usd: str, due_date: date | None, frequency: str, *, bill_id: str | None = None,
    ) -> str:
        name = name.strip()
        if not name:
            raise ValueError("Enter a bill name.")
        if type(due_date) is not date:
            raise ValueError("Choose a bill due date.")
        if frequency not in BILL_FREQUENCIES:
            raise ValueError("Choose One-time or Monthly.")
        amount = _bill_cents(amount_usd)
        values = (name, amount, due_date.isoformat(), frequency)
        with self._session(write=True) as connection:
            if bill_id is None:
                bill_id = uuid4().hex
                connection.execute(
                    "INSERT INTO manual_bills (name, amount_cents, due_date, frequency, bill_id) VALUES (?, ?, ?, ?, ?)",
                    (*values, bill_id),
                )
            else:
                changed = connection.execute(
                    """
                    UPDATE manual_bills SET name = ?, amount_cents = ?, due_date = ?, frequency = ?
                    WHERE bill_id = ?
                    """,
                    (*values, bill_id),
                ).rowcount
                if not changed:
                    raise ValueError("That bill no longer exists.")
        return bill_id

    def remove_manual_bill(self, bill_id: str) -> None:
        with self._session(write=True) as connection:
            removed = connection.execute("DELETE FROM manual_bills WHERE bill_id = ?", (bill_id,)).rowcount
            if not removed:
                raise ValueError("That bill no longer exists.")

    def save_bill_override(
        self, charge: RecurringCharge, *, due_date: date | None = None, amount_usd: str | None = None,
    ) -> None:
        """Save one override for the confirmed series. Empty fields restore the estimate."""
        if due_date is not None and type(due_date) is not date:
            raise ValueError("Choose a bill due date.")
        cents = _bill_cents(amount_usd) if amount_usd is not None else None
        key = charge_key(charge)
        with self._session(write=True) as connection:
            if due_date is None and cents is None:
                connection.execute(
                    "DELETE FROM bill_overrides WHERE normalized_description = ? AND observed_amount_cents = ?", key,
                )
                return

            current = next(
                (item for item in self._recurring_charges(connection)
                 if charge_key(item) == key and item.decision == "confirmed"),
                None,
            )
            if current is None:
                raise ValueError("This bill is no longer a confirmed recurring charge.")
            if due_date is not None and current.last_charge_date != charge.last_charge_date:
                raise ValueError("Charge history changed this estimate. Review the due date and try again.")

            connection.execute(
                f"""
                INSERT INTO bill_overrides
                    (normalized_description, observed_amount_cents, due_date, observed_charge_date, amount_cents)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT ({self._conflict_scope}normalized_description, observed_amount_cents)
                DO UPDATE SET due_date = excluded.due_date, observed_charge_date = excluded.observed_charge_date,
                              amount_cents = excluded.amount_cents
                """,
                (
                    *key, due_date.isoformat() if due_date is not None else None,
                    current.last_charge_date if due_date is not None else None, cents,
                ),
            )


class BudgetDatabase(BudgetStore):
    """A local SQLite file; connections are closed after every operation."""

    def __init__(self, path: str | Path):
        if str(path) == ":memory:":
            raise ValueError("Use a file path so data persists between connections.")
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            initialize_sqlite(connection)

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
