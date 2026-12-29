"""Month-over-month comparison dates, totals, and contributing ledger rows."""

from datetime import date

import pytest

from budget.database import DEFAULT_ACCOUNT_ID, BudgetDatabase, TransactionRef
from budget.spending import DateRange, comparison_periods


def csv(*rows):
    return ("transaction_id,date,description,amount\n" + "\n".join(rows)).encode()


def test_full_months_include_their_boundaries_and_sort_by_absolute_change(tmp_path):
    db = BudgetDatabase(tmp_path / "budget.sqlite3")
    db.import_csv(csv(
        "outside-prior,2026-11-30,Prior month purchase,-500.00",
        "groceries-dec,2026-12-01,Market,-90.00",
        "dining-dec,2026-12-31,Dinner,-17.35",
        "transit-dec,2026-12-31,Train,-12.90",
        "groceries-jan,2027-01-01,Market,-2.00",
        "dining-jan,2027-01-31,Dinner,-67.10",
        "shopping-jan,2027-01-31,Books,-30.01",
        "refund-jan,2027-01-31,Book refund,25.00",
        "outside-current,2027-02-01,Next month purchase,-100.00",
    ))
    db.update_categories({
        "groceries-dec": "Groceries", "groceries-jan": "Groceries",
        "dining-dec": "Dining", "dining-jan": "Dining", "transit-dec": "Transport",
        "shopping-jan": "Shopping", "refund-jan": "Shopping",
    })
    report = db.spending_comparison("2027-01", date(2027, 2, 5))
    assert report.current == DateRange(date(2027, 1, 1), date(2027, 1, 31))
    assert report.previous == DateRange(date(2026, 12, 1), date(2026, 12, 31))
    assert report.current_has_transactions and report.previous_has_transactions
    assert [(row.category, row.current_cents, row.previous_cents, row.change_cents) for row in report.categories] == [
        ("Groceries", 200, 9000, -8800),
        ("Dining", 6710, 1735, 4975),
        ("Shopping", 3001, 0, 3001),
        ("Transport", 0, 1290, -1290),
    ]
    for row in report.categories:
        assert row.current_cents == -sum(item["amount_cents"] for item in row.current_expenses)
        assert row.previous_cents == -sum(item["amount_cents"] for item in row.previous_expenses)
    assert {row.category: row.current_cents for row in report.categories if row.current_cents} == db.spending_by_category(
        "2027-01",
    )


def test_current_month_uses_the_same_day_in_each_period_and_excludes_later_rows(tmp_path):
    db = BudgetDatabase(tmp_path / "budget.sqlite3")
    db.import_csv(csv(
        "feb-01,2027-02-01,First day expense,-2.00",
        "feb-15,2027-02-15,Previous cutoff expense,-5.00",
        "feb-16,2027-02-16,Previous later expense,-40.00",
        "mar-01,2027-03-01,First day expense,-10.00",
        "mar-15,2027-03-15,Current cutoff expense,-15.00",
        "mar-16,2027-03-16,Current later expense,-50.00",
    ))
    report = db.spending_comparison("2027-03", date(2027, 3, 15))
    assert report.current == DateRange(date(2027, 3, 1), date(2027, 3, 15))
    assert report.previous == DateRange(date(2027, 2, 1), date(2027, 2, 15))
    group, = report.categories
    assert (group.current_cents, group.previous_cents, group.change_cents) == (2500, 700, 1800)
    assert [row["transaction_id"] for row in group.current_expenses] == ["mar-15", "mar-01"]
    assert [row["transaction_id"] for row in group.previous_expenses] == ["feb-15", "feb-01"]


@pytest.mark.parametrize(("today", "previous_end"), [
    (date(2027, 3, 31), date(2027, 2, 28)),
    (date(2028, 3, 30), date(2028, 2, 29)),
    (date(2027, 1, 1), date(2026, 12, 1)),
])
def test_month_to_date_caps_prior_end_for_short_months(today, previous_end):
    current, previous = comparison_periods(today.replace(day=1), today)
    assert current == DateRange(today.replace(day=1), today)
    assert previous == DateRange(previous_end.replace(day=1), previous_end)


def test_missing_prior_history_differs_from_zero_spending_in_the_filtered_account(tmp_path):
    db = BudgetDatabase(tmp_path / "budget.sqlite3")
    card = db.create_account("Rewards Card", "credit_card").financial_account_id
    db.import_csv(csv("previous,2026-12-02,Other account expense,-8.00"))
    db.import_csv(csv(
        "current,2027-01-01,Pens,-11.41",
        "prior-late,2026-12-11,Outside the comparison,-25.00",
    ), financial_account_id=card)
    today = date(2027, 1, 10)
    report = db.spending_comparison("2027-01", today, financial_account_id=card)
    assert report.current_has_transactions and not report.previous_has_transactions
    group, = report.categories
    assert (group.current_cents, group.change_cents, group.previous_expenses) == (1141, None, [])

    db.import_csv(csv("prior-credit,2026-12-10,Refund,9.00"), financial_account_id=card)
    report = db.spending_comparison("2027-01", today, financial_account_id=card)
    assert report.previous_has_transactions
    group, = report.categories
    assert (group.current_cents, group.previous_cents, group.change_cents) == (1141, 0, 1141)


def test_confirmed_transfers_stay_out_of_both_periods_and_the_filtered_expenses(tmp_path):
    db = BudgetDatabase(tmp_path / "budget.sqlite3")
    card = db.create_account("Rewards Card", "credit_card").financial_account_id
    db.import_csv(csv(
        "shop-nov,2026-11-15,Groceries from checking,-10.00",
        "transfer-nov,2026-11-30,November payment,-100.00",
        "transfer-dec,2026-12-20,December payment,-125.00",
    ))
    db.import_csv(csv(
        "shop-nov,2026-11-15,Groceries from card,-5.00",
        "credit-nov,2026-12-01,November payment received,100.00",
        "credit-dec,2026-12-21,December payment received,125.00",
        "shop-dec,2026-12-09,Groceries from card,-12.99",
    ), financial_account_id=card)
    for month in ("nov", "dec"):
        db.confirm_transfer(TransactionRef(DEFAULT_ACCOUNT_ID, f"transfer-{month}"), TransactionRef(card, f"credit-{month}"))

    report = db.spending_comparison("2026-12", date(2027, 1, 1))
    group, = report.categories
    assert (group.current_cents, group.previous_cents, group.change_cents) == (1299, 1500, -201)
    assert all(not item["is_transfer"] for item in group.current_expenses + group.previous_expenses)

    checking = db.spending_comparison("2026-12", date(2027, 1, 1), financial_account_id=DEFAULT_ACCOUNT_ID)
    assert checking.current_has_transactions
    group, = checking.categories
    assert (group.current_cents, group.previous_cents, group.change_cents) == (0, 1000, -1000)
    assert group.current_expenses == []
    assert [item["description"] for item in group.previous_expenses] == ["Groceries from checking"]
