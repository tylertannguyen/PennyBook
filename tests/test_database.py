"""Behavioral coverage for persistence, atomic imports, and monthly reports."""

from datetime import date, datetime
from pathlib import Path
import sqlite3

import pytest

from budget.database import (
    BudgetDatabase,
    ImportConflictError,
    ImportPreviewChangedError,
    ImportResult,
    ImportUndoBlockedError,
    MonthlySummary,
)
from budget.importer import CsvMapping, ImportValidationError
from budget.receipts import ReceiptFields


HEADER = "transaction_id,date,description,amount\n"


def csv(*rows: str) -> bytes:
    return (HEADER + "\n".join(rows) + "\n").encode("utf-8")


@pytest.fixture
def db(tmp_path):
    return BudgetDatabase(tmp_path / "nested" / "budget.sqlite3")


def test_empty_database(db):
    assert db.list_months() == []
    assert db.list_transactions("2026-01") == []
    assert db.monthly_summary("2026-01") == MonthlySummary(0, 0, 0)
    assert db.spending_by_category("2026-01") == {}


def test_invalid_rows_leave_existing_database_unchanged(db):
    db.import_csv(csv("old,2026-01-01,Existing,-2.00"))
    before = db.list_transactions("2026-01")
    history = db.list_import_batches()
    with pytest.raises(ImportValidationError):
        db.import_csv(
            csv(
                "new,2026-01-02,New valid row,-1.00",
                "bad,2026-02-30,Invalid date,-2.00",
            )
        )
    assert db.list_transactions("2026-01") == before
    assert db.list_import_batches() == history
    assert db.list_months() == ["2026-01"]


def test_repeat_and_overlapping_imports_skip_existing_ids(db):
    original = csv("a,2026-01-01,First,-1.25", "b,2026-01-02,Second,50.00")
    assert db.import_csv(original) == ImportResult(2, 0)
    assert db.import_csv(original) == ImportResult(0, 2)
    assert db.import_csv(
        csv("b,2026-01-02,Second,+50.0", "c,2026-01-03,Third,-4.25")
    ) == ImportResult(1, 1)
    assert len(db.list_transactions("2026-01")) == 3
    assert db.monthly_summary("2026-01") == MonthlySummary(5000, 550, 4450)


def test_undo_latest_active_batch_preserves_overlaps_and_allows_reimport(db):
    first = csv("a,2026-01-01,First,-1.25", "b,2026-01-02,Second,50.00")
    overlap = csv("b,2026-01-02,Second,50.00", "c,2026-01-03,Third,-4.25")
    db.import_csv(first, filename="first.csv")
    db.update_categories({"b": "Income"})
    original = db.list_transactions("2026-01")
    db.import_csv(overlap, filename="overlap.csv")
    db.import_csv(overlap, filename="repeat.csv")

    repeated, latest, older = BudgetDatabase(db.path).list_import_batches()
    assert [(batch.filename, batch.rows_added, batch.rows_skipped) for batch in (repeated, latest, older)] == [
        ("repeat.csv", 0, 2), ("overlap.csv", 1, 1), ("first.csv", 2, 0),
    ]
    datetime.fromisoformat(latest.imported_at)
    preview = db.preview_import_undo()
    assert preview.batch == latest and preview.transaction_count == 1
    assert db.undo_import(latest.batch_id, expected_count=1) == 1
    assert db.list_transactions("2026-01") == original
    assert db.monthly_summary("2026-01") == MonthlySummary(5000, 125, 4875)
    assert db.preview_import_undo().batch == older

    assert db.import_csv(overlap, filename="overlap.csv") == ImportResult(1, 1)
    newest, _, undone, _ = BudgetDatabase(db.path).list_import_batches()
    assert undone.batch_id == latest.batch_id and undone.undone_at is not None
    assert newest.undone_at is None and newest.batch_id != undone.batch_id
    assert db.monthly_summary("2026-01") == MonthlySummary(5000, 550, 4450)
    with sqlite3.connect(db.path) as connection:
        ownership = connection.execute(
            "SELECT batch_id, transaction_id FROM import_batch_transactions ORDER BY batch_id, transaction_id"
        ).fetchall()
    assert ownership == [(older.batch_id, "a"), (older.batch_id, "b"), (latest.batch_id, "c"), (newest.batch_id, "c")]


def test_undo_rechecks_receipt_protection_after_preview(db):
    shared = "shared,2026-01-01,Existing,-2.00"
    db.import_csv(csv(shared), filename="earlier.csv")
    db.import_csv(csv(shared, "protected,2026-01-02,Expense,-3.00", "other,2026-01-03,Other,-4.00"), filename="new.csv")
    image = (Path(__file__).resolve().parents[1] / "sample_data" / "market_receipt.png").read_bytes()
    db.attach_receipt("shared", ReceiptFields("Existing", date(2026, 1, 1), 200), image)
    preview = db.preview_import_undo()
    assert preview.transaction_count == 2 and not preview.protected_transactions

    db.attach_receipt("protected", ReceiptFields("Expense", date(2026, 1, 2), 300), image)
    before = db.list_transactions("2026-01")
    with pytest.raises(ImportUndoBlockedError) as blocked:
        db.undo_import(preview.batch.batch_id, expected_count=2)
    assert [item["transaction_id"] for item in blocked.value.transactions] == ["protected"]
    assert db.list_transactions("2026-01") == before
    assert db.list_import_batches()[0].undone_at is None
    attachment = db.list_receipts("protected")[0]
    assert attachment.image == image

    db.remove_receipt("protected", attachment.image_hash)
    assert db.undo_import(preview.batch.batch_id, expected_count=2) == 2
    assert [item["transaction_id"] for item in db.list_transactions("2026-01")] == ["shared"]
    assert db.list_receipts("shared")[0].image == image


def test_opening_legacy_budget_preserves_transactions_without_batch_ownership(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute(
            """
            CREATE TABLE transactions (
                transaction_id TEXT PRIMARY KEY, date TEXT NOT NULL, description TEXT NOT NULL,
                amount_cents INTEGER NOT NULL, category TEXT NOT NULL DEFAULT 'Uncategorized'
            )
            """
        )
        connection.execute("INSERT INTO transactions VALUES ('legacy', '2026-01-01', 'Saved expense', -200, 'Dining')")
    db = BudgetDatabase(path)
    assert db.list_import_batches() == []
    assert db.preview_import_undo() is None

    db.import_csv(csv("legacy,2026-01-01,Saved expense,-2.00", "new,2026-01-02,New expense,-3.00"))
    preview = db.preview_import_undo()
    db.undo_import(preview.batch.batch_id, expected_count=1)
    assert [(row["transaction_id"], row["category"]) for row in db.list_transactions("2026-01")] == [("legacy", "Dining")]


def test_undo_requires_review_of_the_current_latest_batch(db):
    db.import_csv(csv("first,2026-01-01,First,-1.00"))
    preview = db.preview_import_undo()
    db.import_csv(csv("second,2026-01-02,Second,-2.00"))

    with pytest.raises(ValueError, match="latest import changed"):
        db.undo_import(preview.batch.batch_id, expected_count=preview.transaction_count)
    assert db.monthly_summary("2026-01") == MonthlySummary(0, 300, -300)
    assert all(batch.undone_at is None for batch in db.list_import_batches())


def test_undo_rolls_back_deletions_if_marking_the_batch_fails(db):
    db.import_csv(csv("a,2026-01-01,Expense,-2.00"))
    preview = db.preview_import_undo()
    with sqlite3.connect(db.path) as connection:
        connection.execute(
            """
            CREATE TRIGGER fail_undo BEFORE UPDATE OF undone_at ON import_batches
            BEGIN SELECT RAISE(ABORT, 'simulated undo failure'); END
            """
        )

    with pytest.raises(sqlite3.IntegrityError, match="simulated undo failure"):
        db.undo_import(preview.batch.batch_id, expected_count=1)
    assert db.monthly_summary("2026-01") == MonthlySummary(0, 200, -200)
    assert db.preview_import_undo() == preview


def test_idless_repeat_import_preserves_identical_purchases_and_categories(db):
    statement = b"date,description,amount\n2026-12-05,Bookshop,-12.00\n2026-12-05,Bookshop,-12.00\n"
    mapping = CsvMapping("date", "description", "amount")
    preview = db.preview_csv(statement, mapping)
    assert [item.status for item in preview] == ["new", "new"]
    assert db.list_months() == []
    assert db.import_csv(statement, mapping=mapping, expected_preview=preview) == ImportResult(2, 0)
    first_id = preview[0].transaction.transaction_id
    db.update_categories({first_id: "Shopping"})

    reopened = BudgetDatabase(db.path)
    repeated = reopened.preview_csv(statement, mapping)
    assert [item.status for item in repeated] == ["same_id", "same_id"]
    assert reopened.import_csv(statement, mapping=mapping, expected_preview=repeated) == ImportResult(0, 2)
    assert reopened.monthly_summary("2026-12").spending_cents == 2400
    assert reopened.spending_by_category("2026-12") == {"Shopping": 1200, "Uncategorized": 1200}

    latest = reopened.preview_import_undo()
    assert reopened.undo_import(latest.batch.batch_id, expected_count=2) == 2
    assert reopened.import_csv(statement, mapping=mapping) == ImportResult(2, 0)
    assert {row["transaction_id"] for row in reopened.list_transactions("2026-12")} == {
        item.transaction.transaction_id for item in preview
    }


def test_overlapping_idless_statements_only_skip_selected_matches(db):
    header = b"Posted On,Payee,Net Amount\n"
    first = header + b"12/05/2026,Market Groceries,92.47\n12/11/2026,Station Kiosk,4.25\n"
    second = header + (
        b"12/05/2026,  MARKET  groceries  ,92.47\n"
        b"12/11/2026,Station Kiosk,4.25\n"
        b"12/21/2026,Transit refund,-10.00\n"
    )
    mapping = CsvMapping("Posted On", "Payee", "Net Amount", date_format="MM/DD/YYYY", reverse_signs=True)
    db.import_csv(first, mapping=mapping)
    preview = db.preview_csv(second, mapping)
    assert [item.status for item in preview] == ["possible_duplicate", "possible_duplicate", "new"]
    assert db.import_csv(
        second, mapping=mapping, skip_duplicate_rows=[2], expected_preview=preview,
    ) == ImportResult(2, 1)
    assert db.monthly_summary("2026-12") == MonthlySummary(1000, 10097, -9097)
    assert [row["description"] for row in db.list_transactions("2026-12")].count("Station Kiosk") == 2

    repeat = db.preview_csv(second, mapping)
    assert [item.status for item in repeat] == ["possible_duplicate", "same_id", "same_id"]
    assert db.import_csv(second, mapping=mapping, skip_duplicate_rows=[2], expected_preview=repeat) == ImportResult(0, 3)


def test_mapped_stable_ids_match_previously_imported_ids(db):
    db.import_csv(csv("original,2026-12-05,Market Groceries,-92.47"))
    data = b"Booked,Payee,Change,Ref\n12/05/2026,Market Groceries,92.47,original\n"
    mapping = CsvMapping("Booked", "Payee", "Change", "Ref", "MM/DD/YYYY", reverse_signs=True)
    preview = db.preview_csv(data, mapping)
    assert preview[0].status == "same_id"
    assert db.import_csv(data, mapping=mapping, expected_preview=preview) == ImportResult(0, 1)
    with pytest.raises(ImportConflictError):
        db.preview_csv(data.replace(b"92.47", b"92.48"), mapping)


def test_confirmation_requires_a_new_preview_after_a_saved_match_appears(db):
    data = csv("new,2026-12-01,Unique purchase,-3", "original,2026-12-05,Groceries,-92.47")
    preview = db.preview_csv(data)
    db.import_csv(csv("other,2026-12-05,Groceries,-92.47"))
    with pytest.raises(ImportPreviewChangedError, match="Preview again"):
        db.import_csv(data, expected_preview=preview)
    assert {row["transaction_id"] for row in db.list_transactions("2026-12")} == {"other"}


def test_identical_ids_within_file_are_skipped(db):
    row = "a,2026-01-01,First,-1.25"
    assert db.import_csv(csv(row, row, row)) == ImportResult(1, 2)
    assert len(db.list_transactions("2026-01")) == 1


@pytest.mark.parametrize(
    "conflicting_row",
    [
        "a,2026-01-02,First,-1.25",
        "a,2026-01-01,Different description,-1.25",
        "a,2026-01-01,First,-1.26",
        "a,2026-01-01,First,1.25",
    ],
)
def test_conflicting_id_rolls_back_other_valid_new_rows(db, conflicting_row):
    db.import_csv(csv("a,2026-01-01,First,-1.25"))
    before = db.list_transactions("2026-01")
    with pytest.raises(ImportConflictError) as error:
        db.import_csv(csv("new,2026-02-01,New,-3.00", conflicting_row))
    assert error.value.conflicts[0].row_number == 3
    assert error.value.conflicts[0].transaction_id == "a"
    assert error.value.conflicts[0].existing["description"] == "First"
    assert db.list_transactions("2026-01") == before
    assert db.list_months() == ["2026-01"]


def test_conflicting_id_within_file_rejects_entire_import(db):
    with pytest.raises(ImportConflictError) as error:
        db.import_csv(
            csv(
                "a,2026-01-01,First,-1.25",
                "a,2026-01-01,Changed,-1.25",
                "b,2026-01-02,Another,-9.00",
            )
        )
    assert error.value.conflicts[0].row_number == 3
    assert db.list_months() == []


def test_all_conflicts_are_reported(db):
    db.import_csv(csv("a,2026-01-01,First,-1.25", "b,2026-01-02,Second,-2.00"))
    with pytest.raises(ImportConflictError) as error:
        db.import_csv(
            csv("a,2026-01-01,Changed,-1.25", "b,2026-01-02,Second,-3.00")
        )
    assert [item.row_number for item in error.value.conflicts] == [2, 3]


def test_categories_persist_across_reopen_and_reimport(db):
    data = csv("a,2026-01-01,Groceries,-11.25", "b,2026-02-01,Salary,100.00")
    db.import_csv(data)
    assert {row["category"] for row in db.list_transactions("2026-01")} == {
        "Uncategorized"
    }
    db.update_categories({"a": "Groceries", "b": "Income"})
    reopened = BudgetDatabase(db.path)
    assert reopened.import_csv(data) == ImportResult(0, 2)
    assert reopened.list_transactions("2026-01")[0]["category"] == "Groceries"
    assert reopened.list_transactions("2026-02")[0]["category"] == "Income"


def test_monthly_totals_and_chart_after_recategorization(db):
    db.import_csv(
        csv(
            "salary,2026-01-01,Pay,1000.00",
            "refund,2026-01-02,Refund,5.05",
            "food,2026-01-03,Food,-10.10",
            "bus,2026-01-04,Bus,-2.20",
            "zero,2026-01-05,Zero,0.00",
            "next,2026-02-01,Next month,-999.99",
        )
    )
    expected = MonthlySummary(100505, 1230, 99275)
    assert db.monthly_summary("2026-01") == expected
    assert db.spending_by_category("2026-01") == {"Uncategorized": 1230}
    db.update_categories({"food": "Groceries", "bus": "Transport", "refund": "Groceries"})
    assert db.monthly_summary("2026-01") == expected
    assert db.spending_by_category("2026-01") == {"Groceries": 1010, "Transport": 220}
    assert db.monthly_summary("2026-02") == MonthlySummary(0, 99999, -99999)


def test_credit_only_month_has_no_spending_categories(db):
    db.import_csv(csv("credit,2026-03-01,Refund,2.00"))
    db.update_categories({"credit": "Shopping"})
    assert db.monthly_summary("2026-03") == MonthlySummary(200, 0, 200)
    assert db.spending_by_category("2026-03") == {}


def test_month_boundaries_and_ordering(db):
    db.import_csv(
        csv(
            "feb-end,2024-02-29,Leap day,-1.00",
            "feb-start,2024-02-01,Month start,-2.00",
            "march,2024-03-01,Next month,-4.00",
            "old,2023-12-31,Last year,-8.00",
            "maximum,9999-12-31,Final supported date,-16.00",
        )
    )
    assert db.list_months() == ["9999-12", "2024-03", "2024-02", "2023-12"]
    assert [row["transaction_id"] for row in db.list_transactions("2024-02")] == [
        "feb-end",
        "feb-start",
    ]
    assert db.monthly_summary("2024-02").spending_cents == 300
    assert db.monthly_summary("9999-12").spending_cents == 1600


@pytest.mark.parametrize("month", ["2026-1", "2026-00", "2026-13", "0000-01", "x", "2026-01' OR 1=1--"])
def test_invalid_months_are_rejected(db, month):
    with pytest.raises(ValueError, match="YYYY-MM"):
        db.list_transactions(month)
    with pytest.raises(ValueError, match="YYYY-MM"):
        db.monthly_summary(month)
    with pytest.raises(ValueError, match="YYYY-MM"):
        db.spending_by_category(month)


@pytest.mark.parametrize("bad_changes", [{"a": "Invented"}, {"a": "Dining", "missing": "Dining"}])
def test_invalid_category_batch_does_not_partially_save(db, bad_changes):
    db.import_csv(csv("a,2026-01-01,First,-1.25"))
    with pytest.raises(ValueError):
        db.update_categories(bad_changes)
    assert db.list_transactions("2026-01")[0]["category"] == "Uncategorized"


def test_sql_like_ids_are_values_not_executable_sql(db):
    transaction_id = "x'); DROP TABLE transactions; --"
    data = csv(f"{transaction_id},2026-01-01,Quoted identifier,-1.00")
    assert db.import_csv(data) == ImportResult(1, 0)
    db.update_categories({transaction_id: "Other"})
    assert db.list_transactions("2026-01")[0]["transaction_id"] == transaction_id
    assert db.list_transactions("2026-01")[0]["category"] == "Other"


def test_large_monthly_totals_do_not_overflow_sqlite_sum(db):
    db.import_csv(
        csv(
            "a,2026-01-01,Large credit,92233720368547758.07",
            "b,2026-01-02,Large credit,92233720368547758.07",
            "c,2026-01-03,Large expense,-92233720368547758.08",
            "d,2026-01-04,Large expense,-92233720368547758.08",
        )
    )
    maximum = 9223372036854775807
    assert db.monthly_summary("2026-01") == MonthlySummary(maximum * 2, (maximum + 1) * 2, -2)
    assert db.spending_by_category("2026-01") == {"Uncategorized": (maximum + 1) * 2}


def test_database_stores_integer_cents(db):
    db.import_csv(csv("a,2026-01-01,Exact,-0.29"))
    with sqlite3.connect(db.path) as connection:
        assert connection.execute(
            "SELECT amount_cents, typeof(amount_cents) FROM transactions"
        ).fetchone() == (-29, "integer")


def test_budget_limit_can_be_saved_edited_and_removed_across_reopens(db):
    db.set_budget_limit("2026-12", "Groceries", "120.99")
    reopened = BudgetDatabase(db.path)
    assert reopened.list_budget_limits("2026-12") == {"Groceries": 12099}

    reopened.set_budget_limit("2026-12", "Groceries", "80.01")
    with sqlite3.connect(db.path) as connection:
        assert connection.execute(
            "SELECT limit_cents, typeof(limit_cents) FROM category_budgets"
        ).fetchall() == [(8001, "integer")]

    reopened.remove_budget_limit("2026-12", "Groceries")
    assert BudgetDatabase(db.path).list_budget_limits("2026-12") == {}


def test_budget_limits_are_isolated_by_month_and_category(db):
    db.set_budget_limit("2026-11", "Groceries", "150")
    db.set_budget_limit("2026-12", "Groceries", "100")
    db.set_budget_limit("2026-12", "Travel", "50")

    assert db.list_budget_limits("2026-11") == {"Groceries": 15000}
    assert db.list_budget_limits("2026-12") == {"Groceries": 10000, "Travel": 5000}
    assert db.list_budget_limits("2026-10") == {}

    db.remove_budget_limit("2026-12", "Groceries")
    assert db.list_budget_limits("2026-11") == {"Groceries": 15000}
    assert db.list_budget_limits("2026-12") == {"Travel": 5000}


@pytest.mark.parametrize("limit", ["", "0", "-1.20", "1.001", "1e2", "NaN", "92233720368547758.08"])
def test_invalid_budget_limit_does_not_overwrite_saved_limit(db, limit):
    db.set_budget_limit("2026-12", "Groceries", "100")
    with pytest.raises(ValueError):
        db.set_budget_limit("2026-12", "Groceries", limit)
    assert db.list_budget_limits("2026-12") == {"Groceries": 10000}


@pytest.mark.parametrize("month, category", [("2026-13", "Groceries"), ("2026-12", "Unknown")])
def test_budget_writes_require_a_valid_month_and_category(db, month, category):
    with pytest.raises(ValueError):
        db.set_budget_limit(month, category, "100")
    with pytest.raises(ValueError):
        db.remove_budget_limit(month, category)
    assert db.list_budget_limits("2026-12") == {}


def test_category_rule_uses_exact_normalized_description_for_new_transactions(db):
    original = csv(
        "first,2026-11-01,  Corner  Market  ,-5.00",
        "older,2026-10-01,corner market,-4.00",
    )
    db.import_csv(original)
    db.update_categories({"first": "Groceries"}, remember_rule=True)
    reopened = BudgetDatabase(db.path)
    assert reopened.list_category_rules() == {"corner market": "Groceries"}

    incoming = csv(
        "match,2026-12-02, CORNER\tMarket ,-3.00",
        "different,2026-12-03,Corner Market ONLINE,-2.00",
    )
    preview = reopened.preview_csv(incoming)
    assert [row.proposed_category for row in preview] == ["Groceries", "Uncategorized"]
    assert reopened.import_csv(incoming, expected_preview=preview) == ImportResult(2, 0)
    assert reopened.import_csv(original) == ImportResult(0, 2)
    assert reopened.list_transactions("2026-10")[0]["category"] == "Uncategorized"
    assert reopened.list_transactions("2026-11")[0]["category"] == "Groceries"

    reopened.update_categories({"first": "Dining"}, remember_rule=True)
    assert reopened.list_category_rules() == {"corner market": "Dining"}
    assert reopened.preview_csv(csv("next,2026-12-04,Corner Market,-1.00"))[0].proposed_category == "Dining"
    reopened.remove_category_rule("  CORNER   market ")
    reopened = BudgetDatabase(db.path)
    assert reopened.list_category_rules() == {}
    assert reopened.spending_by_category("2026-12") == {"Groceries": 300, "Uncategorized": 200}
    assert reopened.preview_csv(csv("next,2026-12-04,Corner Market,-1.00"))[0].proposed_category == "Uncategorized"


def test_category_rules_revalidate_preview_and_preserve_duplicate_and_undo_behavior(db):
    original = csv("original,2026-12-01,Museum,-15.00")
    overlap = csv(
        "original,2026-12-01,Museum,-15.00",
        "repeat,2026-12-01, MUSEUM ,-15.00",
        "fresh,2026-12-02,museum,-17.50",
    )
    db.import_csv(original)
    stale_preview = db.preview_csv(overlap)
    db.update_categories({"original": "Entertainment"}, remember_rule=True)
    with pytest.raises(ImportPreviewChangedError, match="category rules changed"):
        db.import_csv(overlap, expected_preview=stale_preview)
    assert len(db.list_import_batches()) == 1

    preview = db.preview_csv(overlap)
    assert [item.status for item in preview] == ["same_id", "possible_duplicate", "new"]
    assert [item.proposed_category for item in preview[1:]] == ["Entertainment", "Entertainment"]
    assert db.import_csv(overlap, expected_preview=preview, skip_duplicate_rows={3}) == ImportResult(1, 2)
    batch = db.preview_import_undo()
    assert db.undo_import(batch.batch.batch_id, expected_count=1) == 1
    assert db.list_category_rules() == {"museum": "Entertainment"}
    assert db.spending_by_category("2026-12") == {"Entertainment": 1500}
    assert db.import_csv(overlap) == ImportResult(2, 1)
    assert db.spending_by_category("2026-12") == {"Entertainment": 4750}


def test_bulk_review_is_atomic_and_does_not_remember_rules(db):
    db.import_csv(csv("a,2025-12-01,Food,-11.25", "b,2026-01-01,Coffee,-4.50"))
    assert [row["transaction_id"] for row in db.list_uncategorized_transactions()] == ["b", "a"]
    with pytest.raises(ValueError, match="one transaction"):
        db.update_categories({"a": "Dining", "b": "Dining"}, remember_rule=True)
    assert len(db.list_uncategorized_transactions()) == 2

    db.update_categories({"a": "Groceries"})
    with pytest.raises(ValueError, match="already been categorized"):
        db.update_categories({"b": "Dining", "a": "Dining"}, only_uncategorized=True)
    assert [row["transaction_id"] for row in db.list_uncategorized_transactions()] == ["b"]
    assert db.list_category_rules() == {}
