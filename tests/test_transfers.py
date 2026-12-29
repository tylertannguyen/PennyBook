"""Account identity, transfer matching, and migration behavior."""

from datetime import date
from pathlib import Path
import sqlite3

import pytest

from budget.database import (
    DEFAULT_ACCOUNT_ID,
    BudgetDatabase,
    ImportConflictError,
    ImportPreviewChangedError,
    ImportResult,
    ImportUndoBlockedError,
    MonthlySummary,
    TransactionRef,
)
from budget.receipts import ReceiptFields

SAMPLES = Path(__file__).resolve().parents[1] / "sample_data"
RECEIPT = (SAMPLES / "market_receipt.png").read_bytes()


def csv(*rows: str) -> bytes:
    return ("transaction_id,date,description,amount\n" + "\n".join(rows) + "\n").encode()


@pytest.fixture
def ledger(tmp_path):
    db = BudgetDatabase(tmp_path / "budget.sqlite3")
    checking = db.create_account("Checking", "checking").financial_account_id
    card = db.create_account("Card", "credit_card").financial_account_id
    return db, checking, card


def test_sqlite_migrates_existing_totals_receipts_and_import_ownership(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.executescript("""
            CREATE TABLE transactions (
                transaction_id TEXT PRIMARY KEY, date TEXT, description TEXT, amount_cents INTEGER, category TEXT
            );
            CREATE TABLE receipts (
                transaction_id TEXT REFERENCES transactions(transaction_id),
                image_hash TEXT, merchant TEXT, purchase_date TEXT, image BLOB,
                PRIMARY KEY (transaction_id, image_hash)
            );
            CREATE TABLE import_batches (
                batch_id INTEGER PRIMARY KEY, filename TEXT, imported_at TEXT DEFAULT CURRENT_TIMESTAMP,
                rows_added INTEGER, rows_skipped INTEGER, undone_at TEXT
            );
            CREATE TABLE import_batch_transactions (
                batch_id INTEGER REFERENCES import_batches(batch_id), transaction_id TEXT,
                PRIMARY KEY (batch_id, transaction_id)
            );
            INSERT INTO transactions VALUES
                ('existing-credit','2026-12-01','Salary',100000,'Income'),
                ('existing-purchase','2026-12-02','Market',-5000,'Groceries');
            INSERT INTO import_batches (batch_id, filename, rows_added, rows_skipped)
                VALUES (10, 'original.csv', 2, 0);
            INSERT INTO import_batch_transactions VALUES (10, 'existing-credit'), (10, 'existing-purchase');
        """)
        connection.execute(
            "INSERT INTO receipts VALUES ('existing-purchase', 'original', 'Market', '2026-12-02', ?)", (RECEIPT,),
        )

    db = BudgetDatabase(path)
    assert db.monthly_summary("2026-12") == MonthlySummary(100000, 5000, 95000)
    assert db.spending_by_category("2026-12") == {"Groceries": 5000}
    assert [account.name for account in db.list_accounts()] == ["Default account"]
    assert {row["financial_account_id"] for row in db.list_transactions("2026-12")} == {DEFAULT_ACCOUNT_ID}
    ref = TransactionRef(DEFAULT_ACCOUNT_ID, "existing-purchase")
    assert db.list_receipts(ref)[0].image == RECEIPT
    preview = db.preview_import_undo()
    assert preview.batch.batch_id == 10
    assert preview.batch.financial_account_id == DEFAULT_ACCOUNT_ID
    assert preview.transaction_count == 2
    assert preview.protected_transactions[0]["transaction_id"] == ref.transaction_id
    with pytest.raises(ImportUndoBlockedError):
        db.undo_import(10, expected_count=2)
    assert BudgetDatabase(path).list_receipts(ref)[0].image == RECEIPT
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_import_ids_and_possible_duplicates_are_scoped_to_destination(ledger):
    db, checking, card = ledger
    initial = csv("same,2026-12-05,Purchase,-50")
    preview = db.preview_csv(initial, financial_account_id=checking)
    with pytest.raises(ImportPreviewChangedError):
        db.import_csv(initial, financial_account_id=card, expected_preview=preview)
    assert db.import_csv(initial, financial_account_id=checking, expected_preview=preview) == ImportResult(1, 0)
    assert db.preview_csv(initial, financial_account_id=card)[0].status == "new"
    assert db.import_csv(initial, financial_account_id=card) == ImportResult(1, 0)
    assert db.import_csv(initial, financial_account_id=card) == ImportResult(0, 1)
    with pytest.raises(ImportConflictError):
        db.import_csv(csv("same,2026-12-05,Purchase,-55"), financial_account_id=checking)
    new_id = csv("other,2026-12-05,Purchase,-50")
    assert db.preview_csv(new_id, financial_account_id=checking)[0].status == "possible_duplicate"
    savings = db.create_account("Savings", "savings").financial_account_id
    assert db.preview_csv(new_id, financial_account_id=savings)[0].status == "new"
    assert db.monthly_summary("2026-12").spending_cents == 10000


def test_ambiguous_suggestions_require_selection_and_support_month_boundaries(ledger):
    db, checking, card = ledger
    db.import_csv(csv(
        "debit,2026-01-31,Transfer out,-50", "same-account,2026-01-31,Refund,50",
        "minimum,2026-01-31,Other,-92233720368547758.08",
    ), financial_account_id=checking)
    db.import_csv(csv(
        "credit-a,2026-02-01,Payment,50", "credit-b,2026-02-03,Payment again,50",
        "too-late,2026-02-04,Late,50", "wrong-amount,2026-02-02,Different,51",
    ), financial_account_id=card)

    outgoing = TransactionRef(checking, "debit")
    chosen = TransactionRef(card, "credit-b")
    january, linked = db.transfer_review("2026-01")
    february, _ = db.transfer_review("2026-02")
    assert linked == []
    assert [pair.incoming["transaction_id"] for pair in january] == ["credit-a", "credit-b"]
    assert february == january
    assert not any(row["is_transfer"] for row in db.list_transactions("2026-01"))
    for rejected in (TransactionRef(checking, "same-account"), TransactionRef(card, "too-late")):
        with pytest.raises(ValueError, match="different accounts posted within three days"):
            db.confirm_transfer(outgoing, rejected)

    db.confirm_transfer(outgoing, chosen)
    assert db.transfer_review("2026-01")[0] == []
    assert db.transfer_review("2026-02")[1][0].incoming["transaction_id"] == "credit-b"
    with pytest.raises(ValueError, match="already linked"):
        db.confirm_transfer(outgoing, TransactionRef(card, "credit-a"))
    assert db.monthly_summary("2026-02").credits_cents == 15100
    db.unlink_transfer(outgoing, chosen)
    assert db.transfer_review("2026-01")[0] == january
    assert db.monthly_summary("2026-02").credits_cents == 20100


def test_credit_card_payment_counts_purchases_once_and_unlink_restores_reports(ledger):
    db, checking, card = ledger
    db.import_csv((SAMPLES / "checking_payments.csv").read_bytes(), financial_account_id=checking)
    db.import_csv((SAMPLES / "credit_card_purchases.csv").read_bytes(), financial_account_id=card)
    outgoing = TransactionRef(checking, "statement-02")
    incoming = TransactionRef(card, "statement-03")
    card_purchase = TransactionRef(card, "statement-02")
    db.update_categories({outgoing: "Other", card_purchase: "Shopping"})
    db.set_budget_limit("2026-12", "Other", "200")
    before = db.monthly_summary("2026-12")
    before_categories = db.spending_by_category("2026-12")
    assert before == MonthlySummary(112500, 25000, 87500)

    db.confirm_transfer(outgoing, incoming)
    assert db.monthly_summary("2026-12") == MonthlySummary(100000, 12500, 87500)
    assert db.spending_by_category("2026-12") == {"Uncategorized": 7000, "Shopping": 5500}
    assert db.list_budget_limits("2026-12") == {"Other": 20000}
    assert len(db.list_transactions("2026-12")) == 5
    assert {TransactionRef.from_row(row) for row in db.list_transactions("2026-12") if row["is_transfer"]} == {
        outgoing, incoming,
    }
    with pytest.raises(ValueError, match="Unlink the transfer"):
        db.update_categories({outgoing: "Shopping"})

    reopened = BudgetDatabase(db.path)
    reopened.unlink_transfer(outgoing, incoming)
    assert reopened.monthly_summary("2026-12") == before
    assert reopened.spending_by_category("2026-12") == before_categories


def test_confirmed_transfer_is_excluded_from_recurring_detection(ledger):
    db, checking, card = ledger
    db.import_csv(csv(
        "oct,2026-10-03,Cloud Music,-15", "nov,2026-11-03,Cloud Music,-15", "dec,2026-12-03,Cloud Music,-15",
    ), financial_account_id=checking)
    db.import_csv(csv("refund,2026-12-04,Credit,15"), financial_account_id=card)
    outgoing, incoming = TransactionRef(checking, "dec"), TransactionRef(card, "refund")
    assert len(db.list_recurring_charges()) == 1
    db.confirm_transfer(outgoing, incoming)
    assert db.list_recurring_charges() == []
    db.unlink_transfer(outgoing, incoming)
    assert len(db.list_recurring_charges()) == 1


def test_account_scoped_undo_keeps_other_receipts_and_unlinks_survivor(ledger):
    db, checking, card = ledger
    db.import_csv(csv("shared,2026-12-05,Checking debit,-92.47"), financial_account_id=checking)
    db.import_csv(csv("shared,2026-12-07,Card payment,92.47"), financial_account_id=card)
    outgoing, incoming = TransactionRef(checking, "shared"), TransactionRef(card, "shared")
    receipt = ReceiptFields.from_inputs("Market", date(2026, 12, 5), "92.47")
    assert db.attach_receipt(outgoing, receipt, RECEIPT)
    db.confirm_transfer(outgoing, incoming)

    preview = db.preview_import_undo()
    assert preview.batch.financial_account_id == card
    assert preview.transaction_count == 1 and not preview.protected_transactions
    assert db.monthly_summary("2026-12") == MonthlySummary(0, 0, 0)
    with sqlite3.connect(db.path) as connection:
        connection.execute("""
            CREATE TRIGGER fail_transfer_undo BEFORE UPDATE OF undone_at ON import_batches
            BEGIN SELECT RAISE(ABORT, 'simulated undo failure'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="simulated undo failure"):
        db.undo_import(preview.batch.batch_id, expected_count=1)
    assert db.monthly_summary("2026-12") == MonthlySummary(0, 0, 0)
    assert db.transfer_review("2026-12")[1]
    with sqlite3.connect(db.path) as connection:
        connection.execute("DROP TRIGGER fail_transfer_undo")

    assert db.undo_import(preview.batch.batch_id, expected_count=1) == 1
    only_row, = db.list_transactions("2026-12")
    assert TransactionRef.from_row(only_row) == outgoing and not only_row["is_transfer"]
    assert db.monthly_summary("2026-12") == MonthlySummary(0, 9247, -9247)
    assert db.list_receipts(outgoing)[0].image == RECEIPT
    protected = db.preview_import_undo()
    with pytest.raises(ImportUndoBlockedError):
        db.undo_import(protected.batch.batch_id, expected_count=1)
