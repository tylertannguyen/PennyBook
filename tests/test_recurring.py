"""Exact, conservative recurring detection and durable review decisions."""

import csv
from dataclasses import FrozenInstanceError
from datetime import date, timedelta
import io
import sqlite3

import pytest

from budget.database import BudgetDatabase, ImportResult
from budget.recurring import (
    RecurringCharge,
    detect_recurring_charges,
    normalize_description,
)


def charges(
    dates=("2026-01-01", "2026-02-01", "2026-03-01"),
    description="Stream Club",
    amount_cents=-1299,
    prefix="charge",
):
    return [
        {
            "transaction_id": f"{prefix}-{index}",
            "date": charge_date,
            "description": description,
            "amount_cents": amount_cents,
        }
        for index, charge_date in enumerate(dates)
    ]


def csv_bytes(rows):
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(("transaction_id", "date", "description", "amount"))
    for row in rows:
        cents = row["amount_cents"]
        sign = "-" if cents < 0 else ""
        dollars, remainder = divmod(abs(cents), 100)
        writer.writerow(
            (
                row["transaction_id"], row["date"], row["description"],
                f"{sign}{dollars}.{remainder:02d}",
            )
        )
    return output.getvalue().encode("utf-8")


@pytest.fixture
def db(tmp_path):
    return BudgetDatabase(tmp_path / "budget.sqlite3")


def test_description_normalization_only_changes_case_and_whitespace():
    assert normalize_description("  Stream\t CLUB \n ") == "stream club"
    assert normalize_description("  Straße\u00a0Plan  ") == "strasse plan"
    assert normalize_description("Shop-123 #A") == "shop-123 #a"
    assert normalize_description("Plan A") != normalize_description("Plan-A")


def test_normalized_match_keeps_latest_display_description():
    rows = charges()
    rows[0]["description"] = " stream  club "
    rows[1]["description"] = "STREAM CLUB"
    rows[2]["description"] = " Stream\tClub "
    assert detect_recurring_charges(rows) == [
        RecurringCharge("stream club", "Stream Club", -1299, "2026-03-01", 3)
    ]


def test_recurring_charge_is_immutable():
    charge = detect_recurring_charges(charges())[0]
    with pytest.raises(FrozenInstanceError):
        charge.decision = "confirmed"


@pytest.mark.parametrize("count", [0, 1, 2])
def test_at_least_three_distinct_dates_required(count):
    assert detect_recurring_charges(charges()[:count]) == []


@pytest.mark.parametrize("gap", [25, 35])
def test_monthly_gap_boundaries_are_inclusive(gap):
    start = date(2026, 1, 1)
    rows = charges(dates=[(start + timedelta(days=gap * i)).isoformat() for i in range(3)])
    assert len(detect_recurring_charges(rows)) == 1


@pytest.mark.parametrize("gap", [24, 36])
def test_nonmonthly_gaps_are_rejected(gap):
    start = date(2026, 1, 1)
    rows = charges(dates=[(start + timedelta(days=gap * i)).isoformat() for i in range(3)])
    assert detect_recurring_charges(rows) == []


def test_every_gap_must_qualify_even_after_a_valid_run():
    rows = charges()
    assert len(detect_recurring_charges(rows)) == 1
    rows += charges(dates=["2026-03-15"], prefix="irregular")
    assert detect_recurring_charges(rows) == []


def test_same_date_duplicates_do_not_inflate_evidence_or_break_valid_group():
    rows = charges()
    rows += charges(dates=["2026-02-01"] * 3, prefix="duplicate")
    assert detect_recurring_charges(rows)[0].charge_count == 3
    assert detect_recurring_charges(rows[:1] * 10) == []


def test_order_and_latest_day_description_tie_break_are_deterministic():
    rows = charges()
    rows += charges(dates=["2026-03-01"], description="STREAM CLUB", prefix="z-last")
    forward = detect_recurring_charges(rows)
    assert forward == detect_recurring_charges(reversed(rows))
    assert forward[0].description == "STREAM CLUB"
    assert forward[0].charge_count == 3


def test_credits_and_zero_amounts_are_excluded():
    rows = charges(amount_cents=1299) + charges(amount_cents=0, prefix="zero")
    assert detect_recurring_charges(rows) == []


def test_exact_cents_and_descriptions_form_separate_groups():
    rows = charges(amount_cents=-100, prefix="one")
    rows += charges(amount_cents=-101, prefix="one-cent-more")
    rows += charges(description="Different Club", amount_cents=-100, prefix="different")
    found = detect_recurring_charges(rows)
    assert [(item.normalized_description, item.amount_cents) for item in found] == [
        ("different club", -100), ("stream club", -101), ("stream club", -100)
    ]
    # Two charges at one price and one at another do not establish recurrence.
    mixed = charges()
    mixed[-1]["amount_cents"] = -1300
    assert detect_recurring_charges(mixed) == []


def test_no_fuzzy_merchant_matching():
    rows = charges()
    rows[-1]["description"] = "Stream Club annual"
    assert detect_recurring_charges(rows) == []


def test_database_empty_recurring_state(db):
    assert db.list_recurring_charges() == []
    assert db.confirmed_recurring_total() == 0


def test_decision_persists_reopen_reimport_and_valid_extension(db):
    original = csv_bytes(charges())
    db.import_csv(original)
    assert db.list_recurring_charges()[0].decision == "pending"
    db.set_recurring_decision("stream club", -1299, "confirmed")
    assert db.confirmed_recurring_total() == 1299
    reopened = BudgetDatabase(db.path)
    assert reopened.import_csv(original) == ImportResult(0, 3)
    assert reopened.list_recurring_charges()[0].decision == "confirmed"
    reopened.import_csv(csv_bytes(charges(dates=["2026-04-01"], prefix="extension")))
    found = reopened.list_recurring_charges()[0]
    assert (found.decision, found.charge_count, found.last_charge_date) == (
        "confirmed", 4, "2026-04-01"
    )
    assert reopened.confirmed_recurring_total() == 1299


def test_decisions_are_per_normalized_description_and_exact_amount(db):
    db.import_csv(csv_bytes(charges() + charges(amount_cents=-999, prefix="other-price")))
    db.set_recurring_decision("stream club", -1299, "confirmed")
    db.set_recurring_decision("stream club", -999, "dismissed")
    assert [(item.amount_cents, item.decision) for item in db.list_recurring_charges()] == [
        (-1299, "confirmed"), (-999, "dismissed")
    ]
    assert db.confirmed_recurring_total() == 1299


def test_decisions_can_be_reversed(db):
    db.import_csv(csv_bytes(charges()))
    db.set_recurring_decision("stream club", -1299, "dismissed")
    assert db.confirmed_recurring_total() == 0
    db.set_recurring_decision("stream club", -1299, "confirmed")
    assert db.confirmed_recurring_total() == 1299
    db.set_recurring_decision("stream club", -1299, "dismissed")
    assert db.confirmed_recurring_total() == 0


def test_invalidated_group_disappears_but_its_decision_is_retained(db):
    db.import_csv(csv_bytes(charges()))
    db.set_recurring_decision("stream club", -1299, "confirmed")
    db.import_csv(csv_bytes(charges(dates=["2026-03-15"], prefix="irregular")))
    assert db.list_recurring_charges() == []
    assert db.confirmed_recurring_total() == 0
    with sqlite3.connect(db.path) as connection:
        assert connection.execute(
            "SELECT decision FROM recurring_decisions WHERE normalized_description = ? AND amount_cents = ?",
            ("stream club", -1299),
        ).fetchone() == ("confirmed",)
    with pytest.raises(ValueError, match="eligible"):
        db.set_recurring_decision("stream club", -1299, "dismissed")


def test_backfilled_history_rechecks_every_gap_and_invalidates_group(db):
    db.import_csv(csv_bytes(charges()))
    db.set_recurring_decision("stream club", -1299, "confirmed")
    db.import_csv(csv_bytes(charges(dates=["2025-11-01"], prefix="backfill")))
    assert db.list_recurring_charges() == []
    assert db.confirmed_recurring_total() == 0
    with sqlite3.connect(db.path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM recurring_decisions").fetchone() == (1,)


@pytest.mark.parametrize("decision", ["pending", "yes", "CONFIRMED", "", None])
def test_invalid_status_is_rejected_without_changing_saved_decision(db, decision):
    db.import_csv(csv_bytes(charges()))
    db.set_recurring_decision("stream club", -1299, "confirmed")
    with pytest.raises(ValueError, match="Decision"):
        db.set_recurring_decision("stream club", -1299, decision)
    assert db.list_recurring_charges()[0].decision == "confirmed"


@pytest.mark.parametrize(
    "description,amount",
    [("missing", -1299), ("stream club", -1300), ("stream club", 1299), ("stream club", -1299.0)],
)
def test_ineligible_or_noninteger_key_is_rejected(db, description, amount):
    db.import_csv(csv_bytes(charges()))
    with pytest.raises(ValueError):
        db.set_recurring_decision(description, amount, "confirmed")
    assert db.confirmed_recurring_total() == 0


def test_total_sums_only_confirmed_groups_in_integer_cents(db):
    rows = charges(description="One", amount_cents=-29, prefix="one")
    rows += charges(description="Two", amount_cents=-101, prefix="two")
    rows += charges(description="Dismissed", amount_cents=-500, prefix="dismissed")
    rows += charges(description="Pending", amount_cents=-600, prefix="pending")
    db.import_csv(csv_bytes(rows))
    db.set_recurring_decision("one", -29, "confirmed")
    db.set_recurring_decision("two", -101, "confirmed")
    db.set_recurring_decision("dismissed", -500, "dismissed")
    assert db.confirmed_recurring_total() == 130
    assert isinstance(db.confirmed_recurring_total(), int)


def test_minimum_integer_expense_and_confirmed_total_above_sqlite_integer_range(db):
    minimum = -(2 ** 63)
    rows = charges(description="One", amount_cents=minimum, prefix="one")
    rows += charges(description="Two", amount_cents=minimum, prefix="two")
    db.import_csv(csv_bytes(rows))
    db.set_recurring_decision("one", minimum, "confirmed")
    db.set_recurring_decision("two", minimum, "confirmed")
    assert db.confirmed_recurring_total() == 2 ** 64
    assert BudgetDatabase(db.path).confirmed_recurring_total() == 2 ** 64
    with sqlite3.connect(db.path) as connection:
        assert connection.execute(
            "SELECT DISTINCT amount_cents, typeof(amount_cents) FROM recurring_decisions"
        ).fetchall() == [(minimum, "integer")]


def test_recurring_review_does_not_change_transactions_or_monthly_totals(db):
    db.import_csv(csv_bytes(charges()))
    original_rows = db.list_transactions("2026-03")
    original_totals = db.monthly_summary("2026-03")
    db.set_recurring_decision("stream club", -1299, "confirmed")
    assert db.list_transactions("2026-03") == original_rows
    assert db.monthly_summary("2026-03") == original_totals
    assert db.spending_by_category("2026-03") == {"Uncategorized": 1299}


def test_sql_like_description_is_a_parameter_not_sql(db):
    description = "Club'); DROP TABLE transactions; --"
    db.import_csv(csv_bytes(charges(description=description)))
    normalized = normalize_description(description)
    db.set_recurring_decision(normalized, -1299, "confirmed")
    assert BudgetDatabase(db.path).list_recurring_charges()[0].decision == "confirmed"
    assert len(db.list_transactions("2026-03")) == 1


def test_existing_database_gets_additive_decision_table(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute(
            """CREATE TABLE transactions (
                transaction_id TEXT PRIMARY KEY NOT NULL,
                date TEXT NOT NULL, description TEXT NOT NULL,
                amount_cents INTEGER NOT NULL,
                category TEXT NOT NULL DEFAULT 'Uncategorized'
            )"""
        )
        connection.executemany(
            "INSERT INTO transactions VALUES (?, ?, ?, ?, ?)",
            [
                (row["transaction_id"], row["date"], row["description"], row["amount_cents"], "Entertainment")
                for row in charges()
            ],
        )
    upgraded = BudgetDatabase(path)
    assert upgraded.list_recurring_charges()[0].decision == "pending"
    upgraded.set_recurring_decision("stream club", -1299, "confirmed")
    assert upgraded.confirmed_recurring_total() == 1299
    assert upgraded.list_transactions("2026-03")[0]["category"] == "Entertainment"
    assert upgraded.monthly_summary("2026-03").spending_cents == 1299
