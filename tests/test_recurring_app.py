"""Recurring-charge UI acceptance tests, with only browser upload replaced.

The real Streamlit app, detector, decision persistence, reruns, and monthly
budget calculations execute against a temporary on-disk SQLite database.
"""

from datetime import date, timedelta
from io import BytesIO
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from streamlit.testing.v1 import AppTest

from budget.database import BudgetDatabase


APP_DIR = Path(__file__).resolve().parents[1]
MONTHLY_LABELS = {"Total credits", "Spending", "Net cash flow"}


def new_session():
    app = AppTest.from_file(str(APP_DIR / "app.py"), default_timeout=20).run()
    assert not app.exception
    return app


def import_bytes(app, content):
    with patch(
        "streamlit.file_uploader",
        side_effect=lambda *args, **kwargs: BytesIO(content) if kwargs.get("key") == "csv_upload" else None,
    ):
        app.run()
        next(item for item in app.button if item.label == "Preview import").click().run()
        next(item for item in app.button if item.label == "Confirm import").click().run()
    assert not app.exception
    return app


def confirmed_estimate(app):
    return next(item.value for item in app.metric if item.label == "Confirmed recurring charges")


def monthly_values(app):
    return {item.label: item.value for item in app.metric if item.label in MONTHLY_LABELS}


def decision_button(app, decision, amount_cents=-1299):
    identity = json.dumps(["cloud music", amount_cents])
    return app.button(key=f"recurring_{decision}:{identity}")


def confirmed_ledger(app):
    return next((item.proto.body for item in app.get("html") if '<table class="recurring-ledger"' in item.proto.body), "")


def assert_sample_charge(app, decision="Pending"):
    captions = {item.value for item in app.caption}
    actions = [item.label for item in app.button if item.label in {"Confirm", "Dismiss"}]
    sample_row = "<td>Cloud Music</td><td>$12.99</td><td>2026-12-05</td>"
    if decision == "Pending":
        assert "3 matching monthly charges · Last charged 2026-12-05" in captions
        assert any('>Cloud Music</strong><span>$12.99</span>' in item.proto.body for item in app.get("html"))
        assert actions == ["Confirm", "Dismiss"]
    else:
        assert f"{decision} · Last charged 2026-12-05" in captions
        assert "No suggestions to review." in captions
        assert actions == (["Dismiss"] if decision == "Confirmed" else ["Confirm"])
    assert confirmed_ledger(app).count(sample_row) == (1 if decision == "Confirmed" else 0)


def database_snapshot(db):
    return {month: db.list_transactions(month) for month in db.list_months()}


@pytest.fixture
def app(tmp_path, monkeypatch):
    database_path = tmp_path / "recurring.sqlite3"
    monkeypatch.setenv("BUDGET_DB_PATH", str(database_path))
    return new_session(), database_path


@pytest.fixture
def recurring_sample():
    return (APP_DIR / "sample_data" / "recurring_transactions.csv").read_bytes()


def test_no_matches_with_data_shows_zero_estimate_and_clear_empty_state(app):
    ui, _ = app
    assert any(item.label == "Download recurring sample CSV" for item in ui.get("download_button"))
    assert confirmed_estimate(ui) == "$0.00"
    assert any("No transaction history yet" in item.value for item in ui.info)
    import_bytes(ui, (APP_DIR / "sample_data" / "transactions.csv").read_bytes())
    assert any(item.value == "Recurring Charges" for item in ui.header)
    assert confirmed_estimate(ui) == "$0.00"
    assert {"No confirmed recurring charges yet.", "No suggestions to review."} <= {item.value for item in ui.caption}
    assert not any("No transaction history yet" in item.value for item in ui.info)
    assert not any(item.label in {"Confirm", "Dismiss"} for item in ui.button)
    assert monthly_values(ui) == {
        "Total credits": "$3,218.50", "Spending": "$1,538.66", "Net cash flow": "$1,679.84",
    }


def test_recurring_sample_import_displays_only_one_pending_suggestion(app, recurring_sample):
    ui, database_path = app
    import_bytes(ui, recurring_sample)
    assert any("7 added" in item.value and "0 skipped" in item.value for item in ui.success)
    assert ui.selectbox(key="selected_month").value == "2026-12"
    assert_sample_charge(ui)
    assert not decision_button(ui, "confirm").disabled
    assert not decision_button(ui, "dismiss").disabled
    assert confirmed_estimate(ui) == "$0.00"
    assert monthly_values(ui) == {
        "Total credits": "$0.00", "Spending": "$117.98", "Net cash flow": "-$117.98",
    }
    charges = BudgetDatabase(database_path).list_recurring_charges()
    assert len(charges) == 1
    assert charges[0].normalized_description == "cloud music"
    assert charges[0].amount_cents == -1299
    assert charges[0].charge_count == 3
    assert charges[0].decision == "pending"


@pytest.mark.parametrize(
    ("choice", "decision", "estimate", "opposite", "opposite_estimate"),
    [
        ("confirm", "confirmed", "$12.99", "dismiss", "$0.00"),
        ("dismiss", "dismissed", "$0.00", "confirm", "$12.99"),
    ],
)
def test_decisions_survive_restart_reimport_and_can_be_reversed(
    app, recurring_sample, choice, decision, estimate, opposite, opposite_estimate,
):
    ui, database_path = app
    import_bytes(ui, recurring_sample)
    db = BudgetDatabase(database_path)
    original_transactions = database_snapshot(db)
    original_metrics = monthly_values(ui)
    decision_button(ui, choice).click().run()
    assert not ui.exception
    assert confirmed_estimate(ui) == estimate
    assert not decision_button(ui, opposite).disabled
    assert_sample_charge(ui, decision.capitalize())
    assert db.list_recurring_charges()[0].decision == decision
    assert monthly_values(ui) == original_metrics
    assert database_snapshot(db) == original_transactions

    restarted = new_session()
    assert_sample_charge(restarted, decision.capitalize())
    assert confirmed_estimate(restarted) == estimate
    import_bytes(restarted, recurring_sample)
    assert any("0 added" in item.value and "7 skipped" in item.value for item in restarted.success)
    assert_sample_charge(restarted, decision.capitalize())
    assert confirmed_estimate(restarted) == estimate
    assert db.list_recurring_charges()[0].charge_count == 3
    assert db.list_recurring_charges()[0].decision == decision
    assert database_snapshot(db) == original_transactions

    decision_button(restarted, opposite).click().run()
    assert not restarted.exception
    assert confirmed_estimate(restarted) == opposite_estimate
    assert_sample_charge(restarted, "Dismissed" if opposite == "dismiss" else "Confirmed")
    assert not decision_button(restarted, choice).disabled
    assert monthly_values(restarted) == original_metrics
    assert database_snapshot(db) == original_transactions


def test_suggestions_and_estimate_use_all_history_regardless_of_selected_month(app, recurring_sample):
    ui, database_path = app
    import_bytes(ui, recurring_sample)
    db = BudgetDatabase(database_path)
    original_transactions = database_snapshot(db)
    decision_button(ui, "confirm").click().run()
    for month, spending in (("2026-11", "$12.99"), ("2026-10", "$62.97")):
        ui.selectbox(key="selected_month").select(month).run()
        assert not ui.exception
        assert_sample_charge(ui, "Confirmed")
        assert confirmed_estimate(ui) == "$12.99"
        assert monthly_values(ui) == {
            "Total credits": "$0.00", "Spending": spending, "Net cash flow": f"-{spending}",
        }
    assert db.confirmed_recurring_total() == 1299
    assert database_snapshot(db) == original_transactions


def test_same_merchant_at_different_amounts_has_independent_buttons_and_decisions(app, recurring_sample):
    ui, database_path = app
    import_bytes(ui, recurring_sample)
    import_bytes(
        ui,
        b"transaction_id,date,description,amount\n"
        b"other-price-1,2026-10-05,Cloud Music,-15.99\n"
        b"other-price-2,2026-11-05,Cloud Music,-15.99\n"
        b"other-price-3,2026-12-05,Cloud Music,-15.99\n",
    )
    assert sum(item.label == "Confirm" for item in ui.button) == 2
    assert sum(item.label == "Dismiss" for item in ui.button) == 2
    db = BudgetDatabase(database_path)
    original_transactions = database_snapshot(db)
    original_metrics = monthly_values(ui)

    decision_button(ui, "confirm", -1299).click().run()
    assert not ui.exception
    assert confirmed_estimate(ui) == "$12.99"
    assert {item.amount_cents: item.decision for item in db.list_recurring_charges()} == {
        -1299: "confirmed", -1599: "pending",
    }
    decision_button(ui, "dismiss", -1599).click().run()
    assert confirmed_estimate(ui) == "$12.99"
    assert {item.amount_cents: item.decision for item in db.list_recurring_charges()} == {
        -1299: "confirmed", -1599: "dismissed",
    }
    decision_button(ui, "confirm", -1599).click().run()
    assert not ui.exception
    assert confirmed_estimate(ui) == "$28.98"
    decision_button(ui, "dismiss", -1299).click().run()
    assert not ui.exception
    assert confirmed_estimate(ui) == "$15.99"
    assert {item.amount_cents: item.decision for item in db.list_recurring_charges()} == {
        -1299: "dismissed", -1599: "confirmed",
    }
    assert monthly_values(ui) == original_metrics
    assert database_snapshot(db) == original_transactions


def test_import_that_breaks_cadence_removes_confirmed_group_from_estimate(app, recurring_sample):
    ui, database_path = app
    import_bytes(ui, recurring_sample)
    decision_button(ui, "confirm").click().run()
    assert not ui.exception
    assert confirmed_estimate(ui) == "$12.99"
    import_bytes(
        ui,
        b"transaction_id,date,description,amount\n"
        b"cadence-break,2026-12-20,Cloud Music,-12.99\n",
    )
    assert confirmed_estimate(ui) == "$0.00"
    assert not confirmed_ledger(ui)
    assert any(item.value == "No suggestions to review." for item in ui.caption)
    assert not any(item.label in {"Confirm", "Dismiss"} for item in ui.button)
    db = BudgetDatabase(database_path)
    assert db.list_recurring_charges() == []
    assert db.confirmed_recurring_total() == 0


def upcoming_total(app):
    return next(item.value for item in app.metric if item.label == "Total due in the next 30 days")


def test_manual_bills_add_in_due_date_order_and_refresh_total(app):
    ui, database_path = app
    assert upcoming_total(ui) == "$0.00"
    assert any(item.value == "No bills due in the next 30 days" for item in ui.caption)
    today = date.today()
    for name, price, due in (
        ("Synthetic internet", "62.10", today + timedelta(days=8)),
        ("Synthetic transit", "19.35", today + timedelta(days=1)),
    ):
        ui.text_input(key="add_manual_bill_name").set_value(name)
        ui.text_input(key="add_manual_bill_amount").set_value(price)
        ui.date_input(key="add_manual_bill_date").set_value(due)
        next(item for item in ui.button if item.label == "Save bill").click().run()
        assert not ui.exception

    table = next(item.proto.body for item in ui.get("html") if 'aria-label="Upcoming bills"' in item.proto.body)
    assert table.index("Synthetic transit") < table.index("Synthetic internet")
    assert upcoming_total(ui) == "$81.45"
    assert upcoming_total(new_session()) == "$81.45"
    bills = BudgetDatabase(database_path).bill_settings()[0]
    transit = next(bill for bill in bills if bill.name == "Synthetic transit")
    next(item for item in ui.selectbox if item.label == "Manual bill").select(transit.bill_id).run()
    ui.text_input(key=f"edit_bill_{transit.bill_id}_amount").set_value("21.25")
    [save for save in ui.button if save.label == "Save bill"][-1].click().run()
    assert upcoming_total(ui) == "$83.35"
    next(item for item in ui.button if item.label == "Remove bill").click().run()
    assert upcoming_total(ui) == "$62.10"
    assert monthly_values(ui) == {}


def test_confirmed_bill_is_edited_in_place_without_changing_monthly_reports(app, recurring_sample):
    ui, _ = app
    import_bytes(ui, recurring_sample)
    original = monthly_values(ui)
    decision_button(ui, "confirm").click().run()
    next(item for item in ui.selectbox if item.label == "Detected bill").select(("cloud music", -1299)).run()
    next(item for item in ui.date_input if item.label == "Next due date override").set_value(
        date.today() + timedelta(days=3),
    )
    next(item for item in ui.text_input if item.label == "Amount override (USD)").set_value("14.58")
    next(item for item in ui.button if item.label == "Save override").click().run()
    assert not ui.exception
    table = next(item.proto.body for item in ui.get("html") if 'aria-label="Upcoming bills"' in item.proto.body)
    assert table.count("Cloud Music") == 1
    assert "<td>Estimated</td>" in table
    assert upcoming_total(ui) == "$14.58"
    assert confirmed_estimate(ui) == "$12.99"
    assert monthly_values(ui) == original


def test_manual_bill_is_visible_only_in_its_demo_session():
    entry_point = str(APP_DIR / "streamlit_app.py")
    first = AppTest.from_file(entry_point, default_timeout=20).run()
    second = AppTest.from_file(entry_point, default_timeout=20).run()
    for session in (first, second):
        next(item for item in session.button if item.label == "Try the demo").click().run()
        assert not session.exception
        assert upcoming_total(session) == "$0.00"

    try:
        first.text_input(key="add_manual_bill_name").set_value("Demo phone bill")
        first.text_input(key="add_manual_bill_amount").set_value("20.40")
        next(item for item in first.button if item.label == "Save bill").click().run()
        assert upcoming_total(first) == "$20.40"
        assert upcoming_total(second.run()) == "$0.00"
    finally:
        for session in (first, second):
            session.session_state["public_demo_directory"].cleanup()
