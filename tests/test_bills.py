"""Forecast boundaries and durable, informational bill settings."""

from datetime import date, timedelta

import pytest

from budget.bills import BillOverride, ManualBill, charge_key, estimated_bill, upcoming_bills
from budget.database import BudgetDatabase
from budget.recurring import RecurringCharge


def manual(name, due, cents=100, frequency="one-time"):
    return ManualBill(name, name, cents, due, frequency)


def recurring(name, last, *, decision="confirmed", cents=1200):
    return RecurringCharge(name.casefold(), name, -cents, last, 3, decision)


def test_forecast_includes_today_and_day_29_but_excludes_past_and_day_30():
    today = date(2027, 1, 2)
    manual_bills = [
        manual("Too late", today + timedelta(days=30)),
        manual("Last day", today + timedelta(days=29), 43),
        manual("Yesterday", today - timedelta(days=1)),
        manual("Today", today, 25),
    ]
    charges = [
        recurring("Confirmed", "2026-12-13"),
        recurring("Dismissed", "2026-12-13", decision="dismissed"),
        recurring("Pending", "2026-12-13", decision="pending"),
        recurring("Past", "2026-12-01"),
        recurring("Next window", "2027-01-01"),
    ]
    forecast = upcoming_bills(today, manual_bills, charges, {})
    assert [(bill.name, bill.due_date, bill.source) for bill in forecast] == [
        ("Today", today, "Manual"),
        ("Confirmed", date(2027, 1, 13), "Estimated"),
        ("Last day", date(2027, 1, 31), "Manual"),
    ]
    assert sum(bill.amount_cents for bill in forecast) == 1268


@pytest.mark.parametrize(("year", "last_day"), [(2027, 28), (2028, 29)])
def test_short_months_clip_estimates_and_preserve_the_manual_anchor(year, last_day):
    anchor = date(year, 1, 31)
    bills = [manual("Rent", anchor, frequency="monthly")]
    february = date(year, 2, last_day)
    charge = recurring("Subscription", anchor.isoformat())

    assert estimated_bill(charge).due_date == february
    assert [bill.due_date for bill in upcoming_bills(february, bills, [], {})] == [february]
    assert upcoming_bills(date(year, 3, 1), bills, [], {}) == []
    assert [bill.due_date for bill in upcoming_bills(date(year, 3, 2), bills, [], {})] == [
        date(year, 3, 31),
    ]


def test_manual_monthly_schedule_can_have_two_dates_within_the_window():
    bill = manual("Gym", date(2024, 2, 1), cents=2999, frequency="monthly")
    assert upcoming_bills(date(2024, 1, 1), [bill], [], {}) == []
    forecast = upcoming_bills(date(2024, 2, 1), [bill], [], {})
    assert [row.due_date for row in forecast] == [date(2024, 2, 1), date(2024, 3, 1)]
    assert sum(row.amount_cents for row in forecast) == 5998


def test_window_and_next_estimate_handle_the_end_of_the_supported_calendar():
    last = date.max
    assert [bill.due_date for bill in upcoming_bills(last, [manual("Due", last)], [], {})] == [last]
    assert estimated_bill(recurring("End of calendar", last.isoformat())) is None


def test_estimate_overrides_match_the_recurring_identity_without_adding_a_row():
    large = recurring("Utility", "2027-01-31", cents=12000)
    small = recurring("Utility", "2027-01-29", cents=2500)
    today = date(2027, 2, 1)
    overrides = {
        charge_key(large): BillOverride(date(2027, 2, 5), date(2027, 1, 31), 11550),
        charge_key(small): BillOverride(None, None, 2400),
    }
    forecast = upcoming_bills(today, [], [large, small], overrides)
    assert [(bill.due_date, bill.amount_cents, bill.source) for bill in forecast] == [
        (date(2027, 2, 5), 11550, "Estimated"),
        (date(2027, 2, 28), 2400, "Estimated"),
    ]
    far = BillOverride(date(2027, 7, 1), date(2027, 1, 31), None)
    assert upcoming_bills(today, [], [large], {charge_key(large): far}) == []


def test_manual_bills_persist_through_edit_and_removal_without_ledger_changes(tmp_path):
    db = BudgetDatabase(tmp_path / "budget.sqlite3")
    db.import_csv(b"transaction_id,date,description,amount\nq,2027-01-12,Groceries,-9.50\n")
    db.update_categories({"q": "Groceries"})
    db.set_budget_limit("2027-01", "Groceries", "20.00")
    transactions = db.list_transactions("2027-01")
    summary = db.monthly_summary("2027-01")
    bill_id = db.save_manual_bill("Internet", "35.29", date(2027, 1, 31), "monthly")

    reopened = BudgetDatabase(db.path)
    assert reopened.bill_settings() == (
        [ManualBill(bill_id, "Internet", 3529, date(2027, 1, 31), "monthly")], {},
    )
    reopened.save_manual_bill("Wi-Fi", "29.99", date(2027, 2, 10), "one-time", bill_id=bill_id)
    assert db.bill_settings()[0] == [ManualBill(bill_id, "Wi-Fi", 2999, date(2027, 2, 10), "one-time")]
    assert reopened.list_transactions("2027-01") == transactions
    assert reopened.monthly_summary("2027-01") == summary
    assert reopened.spending_by_category("2027-01") == {"Groceries": 950}
    assert reopened.list_budget_limits("2027-01") == {"Groceries": 2000}
    reopened.remove_manual_bill(bill_id)
    assert BudgetDatabase(db.path).bill_settings() == ([], {})


@pytest.mark.parametrize("amount", ["0.00", "-2.00", "12.345", "92233720368547758.08"])
def test_manual_bills_reject_invalid_positive_usd_amounts(tmp_path, amount):
    db = BudgetDatabase(tmp_path / "budget.sqlite3")
    with pytest.raises(ValueError):
        db.save_manual_bill("Rent", amount, date(2027, 1, 1), "monthly")
    assert db.bill_settings() == ([], {})


def test_estimate_overrides_persist_and_date_stays_with_its_observed_charge(tmp_path):
    db = BudgetDatabase(tmp_path / "budget.sqlite3")
    db.import_csv(
        b"transaction_id,date,description,amount\n1,2026-11-30,Cloud Music,-12.99\n"
        b"2,2026-12-31,Cloud Music,-12.99\n3,2027-01-31,Cloud Music,-12.99\n"
    )
    pending, = db.list_recurring_charges()
    with pytest.raises(ValueError, match="no longer a confirmed"):
        db.save_bill_override(pending, amount_usd="11.25")
    db.set_recurring_decision("cloud music", -1299, "confirmed")
    charge, = db.list_recurring_charges()
    db.save_bill_override(charge, due_date=date(2027, 2, 20), amount_usd="11.25")

    reopened = BudgetDatabase(db.path)
    overrides = reopened.bill_settings()[1]
    assert overrides[charge_key(charge)] == BillOverride(date(2027, 2, 20), date(2027, 1, 31), 1125)
    assert estimated_bill(charge, overrides[charge_key(charge)]).due_date == date(2027, 2, 20)
    assert reopened.monthly_summary("2027-01").spending_cents == 1299

    reopened.set_recurring_decision("cloud music", -1299, "dismissed")
    assert upcoming_bills(date(2027, 2, 1), [], reopened.list_recurring_charges(), overrides) == []
    reopened.set_recurring_decision("cloud music", -1299, "confirmed")
    reopened.import_csv(b"transaction_id,date,description,amount\n4,2027-02-28,Cloud Music,-12.99\n")
    current, = reopened.list_recurring_charges()
    bill, = upcoming_bills(date(2027, 3, 1), [], [current], reopened.bill_settings()[1])
    assert (bill.due_date, bill.amount_cents) == (date(2027, 3, 28), 1125)
    with pytest.raises(ValueError, match="Review the due date"):
        reopened.save_bill_override(charge, due_date=date(2027, 3, 22), amount_usd="17")
    assert reopened.bill_settings()[1] == overrides

    reopened.save_bill_override(current)
    assert reopened.bill_settings()[1] == {}
    assert estimated_bill(current).amount_cents == 1299
