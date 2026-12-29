"""UI smoke tests using the real app and an isolated on-disk SQLite database.

AppTest does not implement browser file selection, so only file_uploader is
replaced with sample bytes. Import buttons, validation, metrics, forms, reruns,
and database writes execute through the actual Streamlit app.
"""

from datetime import date
from io import BytesIO
import json
from pathlib import Path
import re
from unittest.mock import patch

import pyarrow.ipc
import pytest
from streamlit.testing.v1 import AppTest

from budget.database import DEFAULT_ACCOUNT_ID, BudgetDatabase, TransactionRef
from budget.receipts import ReceiptFields


APP_DIR = Path(__file__).resolve().parents[1]
SAMPLE = (APP_DIR / "sample_data" / "transactions.csv").read_bytes()
BANK_SAMPLE = (APP_DIR / "sample_data" / "bank_statement.csv").read_bytes()
RECEIPT_SAMPLE = (APP_DIR / "sample_data" / "market_receipt.png").read_bytes()
RULE_FOLLOWUP = (APP_DIR / "sample_data" / "category_rule_followup.csv").read_bytes()


def button(app, label):
    return next(item for item in app.button if item.label == label)


def csv_upload(content, filename="transactions.csv"):
    upload = BytesIO(content)
    upload.name = filename
    return patch(
        "streamlit.file_uploader",
        side_effect=lambda *args, **kwargs: upload if kwargs.get("key") == "csv_upload" else None,
    )


def import_bytes(app, content, filename="transactions.csv"):
    with csv_upload(content, filename):
        app.run()
        button(app, "Preview import").click().run()
        if confirm := next((item for item in app.button if item.label == "Confirm import"), None):
            confirm.click().run()
    assert not app.exception
    return app


def metric_values(app):
    monthly_labels = {"Total credits", "Spending", "Net cash flow"}
    return {metric.label: metric.value for metric in app.metric if metric.label in monthly_labels}


def ledger_table(app):
    return next(table for table in app.dataframe if "Category" in table.value.columns and "Date" in table.value.columns)


def import_table(app):
    return next(table.value for table in app.dataframe if "CSV row" in table.value.columns)


def chart_rows(app):
    # AppTest can expose the chart under either element name.
    charts = [*app.get("vega_lite_chart"), *app.get("arrow_vega_lite_chart")]
    assert len(charts) == 1
    chart = charts[0].proto
    spec = json.loads(chart.spec)
    assert [layer["mark"]["type"] for layer in spec["layer"]] == ["bar", "text"]
    rows = pyarrow.ipc.open_stream(chart.data.data).read_all().to_pylist()
    assert spec["encoding"]["y"]["sort"] == [row["Category"] for row in rows]
    return rows


def chart_values(app):
    return {row["Category"]: row["Spending (USD)"] for row in chart_rows(app)}


@pytest.fixture
def app(tmp_path, monkeypatch):
    database_path = tmp_path / "budget.sqlite3"
    monkeypatch.setenv("BUDGET_DB_PATH", str(database_path))
    app = AppTest.from_file(str(APP_DIR / "app.py"), default_timeout=20).run()
    assert not app.exception
    return app, database_path


def test_empty_state_before_first_import(app):
    ui, _ = app
    assert any("Your budget starts here" in item.value for item in ui.info)
    assert any("No transactions yet. Import a CSV" in item.value for item in ui.info)
    assert not metric_values(ui)
    assert ui.selectbox(key="selected_month").value == date.today().isoformat()[:7]
    assert any(item.value == "Goals" for item in ui.header)
    assert ui.selectbox(key="import_account").value == DEFAULT_ACCOUNT_ID
    assert button(ui, "Preview import").disabled


def test_sample_import_latest_month_and_month_navigation(app):
    ui, _ = app
    import_bytes(ui, SAMPLE)
    assert any("16 added" in item.value and "0 skipped" in item.value for item in ui.success)
    assert ui.selectbox(key="selected_month").value == "2026-12"
    assert metric_values(ui) == {
        "Total credits": "$3,218.50",
        "Spending": "$1,538.66",
        "Net cash flow": "$1,679.84",
    }

    # The editable table allows only category assignments from the fixed list.
    table = ledger_table(ui)
    assert len(table.value) == 8
    assert table.value["Amount"].tolist()[-1] == "+$3,200.00"
    assert "-$92.47" in table.value["Amount"].tolist()
    assert chart_values(ui) == pytest.approx({"Uncategorized": 1538.66})
    columns = json.loads(table.proto.columns)
    for name in ("Date", "Description", "Account", "Amount"):
        assert columns[name]["disabled"] is True
    assert columns["Amount"]["alignment"] == "right"
    assert columns["Category"]["type_config"]["type"] == "selectbox"
    assert "Uncategorized" in columns["Category"]["type_config"]["options"]

    ui.selectbox(key="selected_month").select("2026-11").run()
    assert not ui.exception
    assert metric_values(ui) == {
        "Total credits": "$3,224.99",
        "Spending": "$1,492.48",
        "Net cash flow": "$1,732.51",
    }
    assert len(ledger_table(ui).value) == 8


def test_overview_distinguishes_an_empty_month_from_zero_spending(app):
    ui, _ = app
    import_bytes(ui, b"transaction_id,date,description,amount\ncredit,2026-12-01,Refund,25.00\n")
    assert any(item.value == "No spending this month." for item in ui.caption)
    assert metric_values(ui)["Total credits"] == "$25.00"

    ui.selectbox(key="selected_month").select("2026-11").run()
    assert not ui.exception
    assert ui.selectbox(key="selected_month").value == "2026-11"
    assert any(item.value == "No transactions this month." for item in ui.caption)
    assert any(item.value == "No budget set for this month." for item in ui.caption)
    assert any("No transactions in November 2026." in item.value for item in ui.info)
    assert all(amount == "$0.00" for amount in metric_values(ui).values())


def test_category_save_updates_chart_and_survives_restart_and_reimport(app):
    ui, database_path = app
    import_bytes(ui, SAMPLE)
    original_metrics = metric_values(ui)
    ui.text_input(key="transaction_search").set_value("  mARkeT  ").run()
    ui.selectbox(key="transaction_category").select("Uncategorized").run()
    assert ledger_table(ui).value["Description"].tolist() == ["Market, weekly groceries"]
    ui.session_state[ledger_table(ui).key] = {
        "edited_rows": {0: {"Category": "Groceries"}},
        "added_rows": [],
        "deleted_rows": [],
    }
    button(ui, "Save categories").click().run()
    assert not ui.exception
    assert any("Saved 1 category" in item.value for item in ui.success)
    assert any("No transactions match these filters" in item.value for item in ui.info)
    button(ui, "Clear filters").click().run()
    assert ui.text_input(key="transaction_search").value == ""
    assert ui.selectbox(key="transaction_category").value == "All categories"
    assert len(ledger_table(ui).value) == 8
    assert metric_values(ui) == original_metrics
    assert [(row["Category"], row["Amount"]) for row in chart_rows(ui)] == [
        ("Uncategorized", "$1,446.19"), ("Groceries", "$92.47"),
    ]
    assert chart_values(ui) == pytest.approx({"Uncategorized": 1446.19, "Groceries": 92.47})
    assert BudgetDatabase(database_path).spending_by_category("2026-12")["Groceries"] == 9247

    # A new app session reads the same category from SQLite.
    restarted = AppTest.from_file(str(APP_DIR / "app.py"), default_timeout=20).run()
    assert not restarted.exception
    persisted = ledger_table(restarted).value.set_index("Description")
    assert persisted.loc["Market, weekly groceries", "Category"] == "Groceries"
    assert persisted.loc["Returned purchase", "Category"] == "Uncategorized"
    import_bytes(restarted, SAMPLE)
    assert any("0 added" in item.value and "16 skipped" in item.value for item in restarted.success)
    assert BudgetDatabase(database_path).spending_by_category("2026-12")["Groceries"] == 9247
    assert metric_values(restarted) == original_metrics


def test_import_validation_and_conflict_display_row_errors_without_saving(app):
    ui, database_path = app
    invalid = (
        b"transaction_id,date,description,amount\n"
        b"valid,2026-12-01,Valid expense,-10.00\n"
        b"invalid,2026-12-02,Invalid expense,-1.001\n"
    )
    import_bytes(ui, invalid)
    assert any("Nothing was saved" in item.value for item in ui.error)
    bad_row = import_table(ui).iloc[0]
    assert bad_row["CSV row"] == 3
    assert "at most two decimal places" in bad_row["Error"]
    assert BudgetDatabase(database_path).list_months() == []

    import_bytes(ui, SAMPLE)
    conflicting = (
        b"transaction_id,date,description,amount\n"
        b"new-id,2026-12-20,Must roll back,-3.00\n"
        b"dec-003,2026-12-05,Changed details,-92.47\n"
    )
    import_bytes(ui, conflicting)
    assert any("different transaction details" in item.value for item in ui.error)
    conflict = import_table(ui).iloc[0]
    assert conflict["CSV row"] == 3
    assert conflict["Transaction ID"] == "dec-003"
    assert "Changed details" in conflict["Incoming details"]
    assert "weekly groceries" in conflict["Existing details"]
    assert len(BudgetDatabase(database_path).list_transactions("2026-12")) == 8
    assert metric_values(ui)["Spending"] == "$1,538.66"


def map_bank_columns(ui):
    for label, value in (
        ("Date column", "Posted On"), ("Description column", "Payee"),
        ("Amount column", "Net Amount"), ("Date format", "MM/DD/YYYY"),
    ):
        next(item for item in ui.selectbox if item.label == label).select(value)
    next(item for item in ui.checkbox if item.label == "Reverse amount signs").check()
    ui.run()


def test_bank_sample_preview_and_confirm_keep_both_purchases(app):
    ui, database_path = app
    db = BudgetDatabase(database_path)
    with csv_upload(BANK_SAMPLE):
        ui.run()
        assert button(ui, "Preview import").disabled
        map_bank_columns(ui)
        button(ui, "Preview import").click().run()
        assert not ui.exception
        assert db.list_months() == []
        preview = import_table(ui)
        assert preview["Date"].tolist() == ["2026-12-05", "2026-12-11", "2026-12-11", "2026-12-21"]
        assert preview["Amount (USD)"].tolist() == ["-$92.47", "-$4.25", "-$4.25", "$10.00"]
        assert preview["Import status"].tolist() == ["Ready to add"] * 4
        button(ui, "Confirm import").click().run()
        assert not ui.exception
        assert any("4 added · 0 skipped" in item.value for item in ui.success)
    purchases = [row for row in db.list_transactions("2026-12") if row["description"] == "Station Kiosk"]
    assert len(purchases) == 2
    assert len({row["transaction_id"] for row in purchases}) == 2


def test_bank_sample_can_skip_one_possible_duplicate(app):
    ui, database_path = app
    import_bytes(ui, SAMPLE)
    with csv_upload(BANK_SAMPLE):
        ui.run()
        map_bank_columns(ui)
        button(ui, "Preview import").click().run()
        preview = import_table(ui)
        matches = preview.loc[preview["Import status"] == "Possible duplicate", "CSV row"]
        assert matches.tolist() == [2]
        assert len(BudgetDatabase(database_path).list_transactions("2026-12")) == 8
        ui.multiselect[0].select(2).run()
        assert any(item.value == "3 to add · 1 to skip" for item in ui.caption)
        button(ui, "Confirm import").click().run()
        assert not ui.exception
        assert any("3 added · 1 skipped" in item.value for item in ui.success)

        button(ui, "Preview import").click().run()
        assert ui.multiselect[0].value == []
        assert any(item.value == "1 to add · 3 to skip" for item in ui.caption)
        ui.multiselect[0].select(2).run()
        button(ui, "Confirm import").click().run()
        assert not ui.exception
        assert any("0 added · 4 skipped" in item.value for item in ui.success)

    rows = BudgetDatabase(database_path).list_transactions("2026-12")
    assert len(rows) == 11
    assert [row["description"] for row in rows if row["date"] == "2026-12-05"] == ["Market, weekly groceries"]
    assert metric_values(ui)["Spending"] == "$1,547.16"


def test_changing_import_options_invalidates_preview(app):
    ui, database_path = app
    with csv_upload(SAMPLE):
        ui.run()
        button(ui, "Preview import").click().run()
        assert not button(ui, "Confirm import").disabled
        next(item for item in ui.checkbox if item.label == "Reverse amount signs").check().run()
        assert not any(item.label == "Confirm import" for item in ui.button)
        assert BudgetDatabase(database_path).list_months() == []
        button(ui, "Preview import").click().run()
        assert import_table(ui).iloc[0]["Amount (USD)"] == "-$3,200.00"


def test_import_history_undo_protects_receipts_and_refreshes_overview(app):
    ui, database_path = app
    db = BudgetDatabase(database_path)
    import_bytes(ui, SAMPLE)
    initial_metrics = metric_values(ui)
    overlap = (
        b"transaction_id,date,description,amount\n"
        b'dec-003,2026-12-05,"Market, weekly groceries",-92.47\n'
        b"new-grocery,2026-12-20,Extra grocery purchase,-25.00\n"
    )
    import_bytes(ui, overlap, filename="december-overlap.csv")
    assert db.list_import_batches()[0].filename == "december-overlap.csv"
    assert any("december-overlap.csv" in item.proto.body and "1 added · 1 skipped" in item.proto.body for item in ui.get("html"))
    db.update_categories({"dec-003": "Groceries", "new-grocery": "Groceries"})
    db.set_budget_limit("2026-12", "Groceries", "100.00")
    ui.selectbox(key="transaction_detail_2026-12").select(TransactionRef(DEFAULT_ACCOUNT_ID, "new-grocery")).run()
    imported_metrics = metric_values(ui)
    assert imported_metrics["Spending"] == "$1,563.66"
    assert budget_rows(ui)["Groceries"]["Balance"] == "$17.47 over budget"

    button(ui, "Undo latest import").click().run()
    assert any("Undo will remove 1 transaction" in item.value for item in ui.warning)
    assert metric_values(ui) == imported_metrics
    button(ui, "Cancel undo").click().run()
    assert not any(item.label == "Confirm undo" for item in ui.button)

    db.attach_receipt("new-grocery", ReceiptFields("Extra grocery purchase", date(2026, 12, 20), 2500), RECEIPT_SAMPLE)
    button(ui, "Undo latest import").click().run()
    assert button(ui, "Confirm undo").disabled
    assert any("Undo is blocked by attached receipts" in item.value for item in ui.error)
    assert any("Extra grocery purchase" in item.value and "ID new-grocery" in item.value for item in ui.text)
    assert metric_values(ui) == imported_metrics

    db.remove_receipt("new-grocery", db.list_receipts("new-grocery")[0].image_hash)
    ui.run()
    button(ui, "Confirm undo").click().run()
    assert not ui.exception
    assert any("Import undone. Removed 1 transaction." in item.value for item in ui.success)
    assert any("december-overlap.csv" in item.proto.body and ">Undone<" in item.proto.body for item in ui.get("html"))
    assert ui.selectbox(key="transaction_detail_2026-12").value is None
    assert metric_values(ui) == initial_metrics
    assert budget_rows(ui)["Groceries"]["Balance"] == "$7.53 left"
    assert any(row["transaction_id"] == "dec-003" for row in db.list_transactions("2026-12"))

    import_bytes(ui, overlap, filename="december-overlap.csv")
    assert metric_values(ui) == imported_metrics
    assert db.list_import_batches()[0].rows_added == db.list_import_batches()[0].rows_skipped == 1


def save_limit(app, month, category, value):
    app.selectbox(key=f"budget_category_{month}").select(category).run()
    app.text_input[0].set_value(value)
    button(app, "Save limit").click().run()
    assert not app.exception


def budget_rows(app):
    pattern = r'<strong>([^<]+)</strong><p>([^<]+) spent of ([^<]+) · <span[^>]*>([^<]+)</span></p>'
    return {
        category: {"Limit": limit, "Actual spending": spent, "Balance": balance}
        for element in app.get("html")
        for category, spent, limit, balance in re.findall(pattern, element.proto.body)
    }


def test_budget_form_edits_and_removes_limits_for_selected_month(app):
    ui, _ = app
    import_bytes(ui, SAMPLE)
    assert button(ui, "Remove limit").disabled
    save_limit(ui, "2026-12", "Groceries", "100.00")
    assert budget_rows(ui)["Groceries"] == {
        "Limit": "$100.00", "Actual spending": "$0.00", "Balance": "$100.00 left",
    }
    assert ui.text_input[0].value == "100.00"

    ui.text_input[0].set_value("80.901")
    button(ui, "Save limit").click().run()
    assert any("at most two decimal places" in item.value for item in ui.error)
    assert budget_rows(ui)["Groceries"]["Limit"] == "$100.00"

    save_limit(ui, "2026-12", "Groceries", "80.9")
    assert ui.text_input[0].value == "80.90"
    assert budget_rows(ui)["Groceries"]["Limit"] == "$80.90"

    ui.selectbox(key="selected_month").select("2026-11").run()
    assert budget_rows(ui) == {}
    save_limit(ui, "2026-11", "Groceries", "120.00")
    assert budget_rows(ui)["Groceries"]["Limit"] == "$120.00"

    restarted = AppTest.from_file(str(APP_DIR / "app.py"), default_timeout=20).run()
    assert not restarted.exception
    assert budget_rows(restarted)["Groceries"]["Limit"] == "$80.90"
    restarted.selectbox(key="selected_month").select("2026-11").run()
    assert budget_rows(restarted)["Groceries"]["Limit"] == "$120.00"
    restarted.selectbox(key="budget_category_2026-11").select("Groceries").run()
    button(restarted, "Remove limit").click().run()
    assert not restarted.exception
    assert budget_rows(restarted) == {}
    assert restarted.text_input[0].value == ""
    assert button(restarted, "Remove limit").disabled
    restarted.selectbox(key="selected_month").select("2026-12").run()
    assert budget_rows(restarted)["Groceries"]["Limit"] == "$80.90"


def test_budget_balances_refresh_after_recategorization_and_import(app):
    ui, _ = app
    import_bytes(ui, SAMPLE)
    before = metric_values(ui)
    save_limit(ui, "2026-12", "Groceries", "80")
    save_limit(ui, "2026-12", "Uncategorized", "1500")
    assert budget_rows(ui) == {
        "Groceries": {"Limit": "$80.00", "Actual spending": "$0.00", "Balance": "$80.00 left"},
        "Uncategorized": {
            "Limit": "$1,500.00", "Actual spending": "$1,538.66", "Balance": "$38.66 over budget",
        },
    }

    table = ledger_table(ui).value
    ui.session_state[ledger_table(ui).key] = {
        "edited_rows": {
            int(index): {"Category": "Groceries"}
            for index in table.index[table["Description"].isin(["Market, weekly groceries", "Returned purchase"])]
        },
        "added_rows": [],
        "deleted_rows": [],
    }
    button(ui, "Save categories").click().run()
    assert not ui.exception
    assert metric_values(ui) == before
    assert budget_rows(ui) == {
        "Groceries": {"Limit": "$80.00", "Actual spending": "$92.47", "Balance": "$12.47 over budget"},
        "Uncategorized": {
            "Limit": "$1,500.00", "Actual spending": "$1,446.19", "Balance": "$53.81 left",
        },
    }

    import_bytes(
        ui,
        b"transaction_id,date,description,amount\n"
        b"dec-extra,2026-12-20,New expense,-20.00\n",
    )
    assert budget_rows(ui)["Uncategorized"] == {
        "Limit": "$1,500.00", "Actual spending": "$1,466.19", "Balance": "$33.81 left",
    }
    assert budget_rows(ui)["Groceries"]["Actual spending"] == "$92.47"
    assert metric_values(ui)["Spending"] == "$1,558.66"


def receipt_upload(content=RECEIPT_SAMPLE):
    # After a successful attachment the UI replaces the uploader with an empty one.
    return patch(
        "streamlit.file_uploader",
        side_effect=lambda *args, **kwargs: BytesIO(content) if kwargs.get("key") == "receipt_upload_0" else None,
    )


def set_receipt_fields(ui, total):
    next(item for item in ui.text_input if item.label == "Merchant").set_value("Market")
    next(item for item in ui.date_input if item.label == "Purchase date").set_value(date(2026, 12, 5))
    next(item for item in ui.text_input if item.label == "Receipt total (USD)").set_value(total)
    ui.run()
    assert not ui.exception


def receipt_matches(ui):
    return next(table for table in ui.dataframe if list(table.value.columns) == ["Date", "Description", "Account", "Amount"])


def select_receipt_match(ui, row):
    key = receipt_matches(ui).key
    ui.session_state[key] = {"selection": {"rows": [row], "columns": [], "cells": []}}
    ui.run()
    assert not ui.exception


def test_receipt_matches_can_be_revised_when_no_expense_qualifies(app):
    ui, database_path = app
    import_bytes(ui, SAMPLE)
    with receipt_upload():
        ui.run()
        images = [*ui.get("image"), *ui.get("imgs")]
        assert len(images) == 1
        assert images[0].proto.imgs[0].caption == "Receipt preview"
        set_receipt_fields(ui, "92.48")
        assert any("No expense for $92.48" in item.value and "Check the date and total" in item.value for item in ui.info)
        assert not any(item.label == "Attach receipt" for item in ui.button)
        assert next(item.value for item in ui.text_input if item.label == "Merchant") == "Market"
        assert next(item.value for item in ui.date_input if item.label == "Purchase date") == date(2026, 12, 5)
        total = next(item for item in ui.text_input if item.label == "Receipt total (USD)")
        assert total.value == "92.48"
        total.set_value("92.47").run()
        assert receipt_matches(ui).value.to_dict("records") == [
            {"Date": "2026-12-05", "Description": "Market, weekly groceries", "Account": "Default account", "Amount": "-$92.47"},
        ]
        assert button(ui, "Attach receipt").disabled
    assert BudgetDatabase(database_path).list_receipts("dec-003") == []


def test_receipt_ocr_fills_editable_fields_without_selecting_or_attaching(app):
    ui, database_path = app
    import_bytes(ui, SAMPLE)
    with receipt_upload(), patch(
        "budget.receipt_ocr.extract_receipt_text", return_value="Market\nDate: 2026-12-05\nTOTAL USD $92.47",
    ) as extractor:
        ui.run()
        extractor.assert_not_called()
        button(ui, "Extract receipt details").click().run()
        assert not ui.exception
        extractor.assert_called_once_with(RECEIPT_SAMPLE)

        merchant = next(item for item in ui.text_input if item.label == "Merchant")
        purchase_date = next(item for item in ui.date_input if item.label == "Purchase date")
        total = next(item for item in ui.text_input if item.label == "Receipt total (USD)")
        assert (merchant.value, purchase_date.value, total.value) == ("Market", date(2026, 12, 5), "92.47")
        assert button(ui, "Attach receipt").disabled

        merchant.set_value("Reviewed Market")
        purchase_date.set_value(date(2026, 12, 6))
        total.set_value("92.48")
        ui.run()
        assert not ui.exception
        extractor.assert_called_once()
        assert any("No expense for $92.48" in item.value and "2026-12-06" in item.value for item in ui.info)
    assert BudgetDatabase(database_path).list_receipts("dec-003") == []


def test_receipt_ocr_keeps_manual_values_and_leaves_ambiguous_date_empty(app):
    ui, _ = app
    with receipt_upload(), patch(
        "budget.receipt_ocr.extract_receipt_text", return_value="Market\nDate: 04/05/2026\nTOTAL $92.47",
    ):
        ui.run()
        next(item for item in ui.text_input if item.label == "Merchant").set_value("Reviewed merchant")
        button(ui, "Extract receipt details").click().run()
        assert not ui.exception
        assert next(item.value for item in ui.text_input if item.label == "Merchant") == "Reviewed merchant"
        assert next(item.value for item in ui.date_input if item.label == "Purchase date") is None
        assert next(item.value for item in ui.text_input if item.label == "Receipt total (USD)") == "92.47"
        assert not any(item.label == "Attach receipt" for item in ui.button)


def test_missing_ocr_keeps_manual_matching_and_confirmation_available(app):
    ui, database_path = app
    db = BudgetDatabase(database_path)
    import_bytes(ui, SAMPLE)
    with receipt_upload(), patch("budget.receipt_ocr.subprocess.run", side_effect=FileNotFoundError()):
        ui.run()
        next(item for item in ui.text_input if item.label == "Merchant").set_value("Market")
        button(ui, "Extract receipt details").click().run()
        assert not ui.exception
        assert any("Tesseract was not found" in item.value and "manually" in item.value for item in ui.warning)
        assert next(item.value for item in ui.text_input if item.label == "Merchant") == "Market"

        set_receipt_fields(ui, "92.47")
        assert button(ui, "Attach receipt").disabled
        select_receipt_match(ui, 0)
        assert db.list_receipts("dec-003") == []
        button(ui, "Attach receipt").click().run()
        assert not ui.exception
        assert db.list_receipts("dec-003")[0].image == RECEIPT_SAMPLE


def test_receipt_confirmation_and_removal_keep_budget_totals(app):
    ui, database_path = app
    db = BudgetDatabase(database_path)
    import_bytes(ui, SAMPLE)
    db.import_csv(
        b"transaction_id,date,description,amount\n"
        b"dec-extra,2026-12-07,Other grocery store,-92.47\n"
    )
    db.update_categories({"dec-003": "Groceries", "dec-extra": "Groceries"})
    db.set_budget_limit("2026-12", "Groceries", "200.00")
    ui.run()
    before_metrics = metric_values(ui)
    before_budgets = budget_rows(ui)
    before_transactions = db.list_transactions("2026-12")

    with receipt_upload():
        ui.run()
        set_receipt_fields(ui, "92.47")
        assert receipt_matches(ui).value.to_dict("records") == [
            {"Date": "2026-12-05", "Description": "Market, weekly groceries", "Account": "Default account", "Amount": "-$92.47"},
            {"Date": "2026-12-07", "Description": "Other grocery store", "Account": "Default account", "Amount": "-$92.47"},
        ]
        assert button(ui, "Attach receipt").disabled
        select_receipt_match(ui, 1)
        assert any("Attach to" in item.value and "ID dec-extra" in item.value for item in ui.text)
        set_receipt_fields(ui, "92.48")
        set_receipt_fields(ui, "92.47")
        assert button(ui, "Attach receipt").disabled
        select_receipt_match(ui, 0)
        assert db.list_receipts("dec-003") == []
        button(ui, "Attach receipt").click().run()
        assert not ui.exception
    assert db.list_receipts("dec-003")[0].image == RECEIPT_SAMPLE
    assert db.list_receipts("dec-extra") == []
    assert any("Receipt attached." in item.value for item in ui.success)
    assert any(item.value == "2026-12-05 · Market, weekly groceries · -$92.47 · Default account · ID dec-003" for item in ui.text)
    assert metric_values(ui) == before_metrics
    assert budget_rows(ui) == before_budgets
    assert ui.selectbox(key="transaction_detail_2026-12").value == TransactionRef(DEFAULT_ACCOUNT_ID, "dec-003")

    restarted = AppTest.from_file(str(APP_DIR / "app.py"), default_timeout=20).run()
    restarted.selectbox(key="transaction_detail_2026-12").select(TransactionRef(DEFAULT_ACCOUNT_ID, "dec-003")).run()
    assert not restarted.exception
    assert any(item.value == "Market · 2026-12-05 · $92.47" for item in restarted.text)
    assert restarted.get("image") or restarted.get("imgs")
    button(restarted, "Remove receipt").click().run()
    assert not restarted.exception
    assert db.list_receipts("dec-003") == []
    assert any(item.value == "Receipt removed." for item in restarted.success)
    assert db.list_transactions("2026-12") == before_transactions
    assert metric_values(restarted) == before_metrics
    assert budget_rows(restarted) == before_budgets


def test_public_demo_entry_point_isolates_seed_and_sample_changes(tmp_path, monkeypatch):
    local_path = tmp_path / "local-budget.sqlite3"
    monkeypatch.setenv("BUDGET_DB_PATH", str(local_path))
    entry_point = str(APP_DIR / "streamlit_app.py")
    first = AppTest.from_file(entry_point, default_timeout=20).run()
    second = AppTest.from_file(entry_point, default_timeout=20).run()
    for session in (first, second):
        assert button(session, "Continue with Google").disabled
        assert not metric_values(session)
        button(session, "Try the demo").click().run()
    assert not first.exception and not second.exception
    assert not local_path.exists()
    assert not first.get("file_uploader")
    first_dir = first.session_state["public_demo_directory"]
    second_dir = second.session_state["public_demo_directory"]
    try:
        first_db = BudgetDatabase(Path(first_dir.name) / "budget.sqlite3")
        second_db = BudgetDatabase(Path(second_dir.name) / "budget.sqlite3")
        assert first_db.path != second_db.path
        assert [batch.rows_added for batch in first_db.list_import_batches()] == [19]
        baseline = metric_values(second)
        assert metric_values(first) == baseline
        assert baseline["Spending"] == "$1,551.65"

        first.checkbox(key="sample_receipt_0").check().run()
        assert not any(item.label == "Extract receipt details" for item in first.button)
        assert receipt_matches(first).value["Description"].tolist() == ["Market, weekly groceries"]
        assert button(first, "Attach receipt").disabled
        select_receipt_match(first, 0)
        button(first, "Attach receipt").click().run()
        assert first_db.list_receipts("dec-003")[0].image == RECEIPT_SAMPLE
        assert metric_values(first) == baseline

        next(item for item in first.selectbox if item.label == "Sample statement").select(
            "recurring_transactions.csv",
        ).run()
        button(first, "Preview import").click().run()
        button(first, "Confirm import").click().run()
        assert not first.exception
        assert any("4 added · 3 skipped" in item.value for item in first.success)
        assert metric_values(first)["Spending"] == "$1,656.64"
        assert len(first_db.list_import_batches()) == 2

        second.run()
        assert not second.exception
        assert metric_values(second) == baseline
        assert [batch.rows_added for batch in second_db.list_import_batches()] == [19]
        assert second_db.list_receipts("dec-003") == []
        assert not local_path.exists()
    finally:
        first_dir.cleanup()
        second_dir.cleanup()


def select_table_rows(ui, key, *indices):
    ui.session_state[key] = {"selection": {"rows": list(indices), "columns": [], "cells": []}}
    ui.run()
    assert not ui.exception


def apply_review_category(ui, category, *, remember=False):
    next(widget for widget in ui.selectbox if widget.label == "Category to apply").select(category)
    if remember:
        option = next(widget for widget in ui.checkbox if widget.label == "Use this category for future matches")
        assert not option.value
        option.check()
    button(ui, "Apply category").click().run()
    assert not ui.exception


def test_review_inbox_preserves_selected_month_and_can_apply_one_category_across_months(app):
    ui, database_path = app
    import_bytes(ui, SAMPLE)
    ui.selectbox(key="selected_month").select("2026-11").run()
    baseline = metric_values(ui)

    button(ui, "Needs Review · 8").click().run()
    assert ui.selectbox(key="selected_month").value == "2026-11"
    assert ui.selectbox(key="transaction_category").value == "Needs Review"
    assert ledger_table(ui).value["Date"].str.startswith("2026-11").all()
    assert not ui.checkbox(key="review_all_months").value

    ui.checkbox(key="review_all_months").check().run()
    table = ledger_table(ui)
    assert len(table.value) == 16
    markets = table.value.index[table.value["Description"] == "Market, weekly groceries"]
    select_table_rows(ui, table.key, *map(int, markets))
    assert all(widget.label != "Use this category for future matches" for widget in ui.checkbox)
    apply_review_category(ui, "Groceries")

    assert button(ui, "Needs Review · 7")
    assert ui.selectbox(key="selected_month").value == "2026-11"
    assert len(ledger_table(ui).value) == 14
    assert metric_values(ui) == baseline
    assert chart_values(ui)["Groceries"] == 84.23
    result = BudgetDatabase(database_path)
    assert result.spending_by_category("2026-12")["Groceries"] == 9247
    assert result.list_category_rules() == {}
    button(ui, "Needs Review · 7").click().run()
    assert not ui.checkbox(key="review_all_months").value
    assert len(ledger_table(ui).value) == 7


def test_review_rule_is_previewed_on_followup_import_and_can_be_removed(app):
    ui, database_path = app
    import_bytes(ui, SAMPLE)
    button(ui, "Needs Review · 8").click().run()
    table = ledger_table(ui)
    market, = table.value.index[table.value["Description"] == "Market, weekly groceries"]
    select_table_rows(ui, table.key, int(market))
    apply_review_category(ui, "Groceries", remember=True)
    assert button(ui, "Needs Review · 7")

    with csv_upload(RULE_FOLLOWUP, "category_rule_followup.csv"):
        ui.run()
        button(ui, "Preview import").click().run()
        assert import_table(ui)["Proposed category"].tolist() == ["Groceries"]
        assert button(ui, "Needs Review · 7")
        button(ui, "Confirm import").click().run()

    assert button(ui, "Needs Review · 7")
    assert metric_values(ui)["Spending"] == "$1,568.91"
    assert chart_values(ui)["Groceries"] == 122.72
    assert "MARKET" not in " ".join(ledger_table(ui).value["Description"])
    rules = next(table for table in ui.dataframe if "Matched description" in table.value.columns)
    assert rules.value.to_dict("records") == [
        {"Matched description": "market, weekly groceries", "Category": "Groceries"},
    ]
    select_table_rows(ui, rules.key, 0)
    button(ui, "Remove selected rule").click().run()
    assert any(item.value == "Category rule removed." for item in ui.success)
    assert BudgetDatabase(database_path).list_category_rules() == {}
    assert chart_values(ui)["Groceries"] == 122.72


def test_demo_category_rules_are_isolated_between_browser_sessions():
    entry_point = str(APP_DIR / "streamlit_app.py")
    first = AppTest.from_file(entry_point, default_timeout=20).run()
    second = AppTest.from_file(entry_point, default_timeout=20).run()
    for session in (first, second):
        button(session, "Try the demo").click().run()
        assert not session.exception
    first_dir = first.session_state["public_demo_directory"]
    second_dir = second.session_state["public_demo_directory"]

    try:
        button(first, "Needs Review · 9").click().run()
        table = ledger_table(first)
        market, = table.value.index[table.value["Description"] == "Market, weekly groceries"]
        select_table_rows(first, table.key, int(market))
        apply_review_category(first, "Groceries", remember=True)

        for session, expected in ((first, "Groceries"), (second, "Uncategorized")):
            next(item for item in session.selectbox if item.label == "Sample statement").select(
                "category_rule_followup.csv",
            ).run()
            button(session, "Preview import").click().run()
            assert import_table(session)["Proposed category"].tolist() == [expected]
            button(session, "Confirm import").click().run()
            assert not session.exception

        assert button(first, "Needs Review · 8")
        assert button(second, "Needs Review · 10")
        second_db = BudgetDatabase(Path(second_dir.name) / "budget.sqlite3")
        assert second_db.list_category_rules() == {}
        assert second_db.spending_by_category("2026-12") == {"Uncategorized": 158190}
    finally:
        first_dir.cleanup()
        second_dir.cleanup()


def test_named_accounts_and_card_payment_demo(app):
    ui, database_path = app
    checking_csv = (APP_DIR / "sample_data" / "checking_payments.csv").read_bytes()
    card_csv = (APP_DIR / "sample_data" / "credit_card_purchases.csv").read_bytes()
    next(item for item in ui.text_input if item.label == "Account name").set_value("Everyday Checking")
    button(ui, "Create account").click().run()
    checking = ui.selectbox(key="import_account").value
    assert checking != DEFAULT_ACCOUNT_ID
    import_bytes(ui, checking_csv, "checking_payments.csv")

    next(item for item in ui.text_input if item.label == "Account name").set_value("Rewards Card")
    next(item for item in ui.selectbox if item.label == "Account type").select("credit_card")
    button(ui, "Create account").click().run()
    card = ui.selectbox(key="import_account").value
    assert card not in (DEFAULT_ACCOUNT_ID, checking)
    import_bytes(ui, card_csv, "credit_card_purchases.csv")

    assert metric_values(ui) == {
        "Total credits": "$1,125.00", "Spending": "$250.00", "Net cash flow": "$875.00",
    }
    ui.selectbox(key="transaction_account").select(card).run()
    assert set(ledger_table(ui).value["Account"]) == {"Rewards Card"}
    assert len(ledger_table(ui).value) == 3
    assert button(ui, "Confirm transfer").disabled

    pair = (TransactionRef(checking, "statement-02"), TransactionRef(card, "statement-03"))
    next(item for item in ui.selectbox if item.label == "Suggested transfer").select(pair).run()
    assert any("Everyday Checking" in item.value and "Credit card payment" in item.value for item in ui.text)
    assert any("Rewards Card" in item.value and "Payment received" in item.value for item in ui.text)
    assert metric_values(ui)["Spending"] == "$250.00"
    button(ui, "Confirm transfer").click().run()
    assert not ui.exception
    assert metric_values(ui) == {
        "Total credits": "$1,000.00", "Spending": "$125.00", "Net cash flow": "$875.00",
    }
    ui.selectbox(key="transaction_account").select(None).run()
    ledger = ledger_table(ui).value
    assert len(ledger) == 5 and ledger["Status"].tolist().count("Transfer") == 2
    assert button(ui, "Needs Review · 3")
    assert BudgetDatabase(database_path).spending_by_category("2026-12") == {"Uncategorized": 12500}

    next(item for item in ui.selectbox if item.label == "Linked transfer").select(pair).run()
    button(ui, "Unlink transfer").click().run()
    assert metric_values(ui)["Spending"] == "$250.00"


def test_month_over_month_comparison_and_drill_down_follow_the_account_filter(app):
    ui, database_path = app
    import_bytes(ui, (
        b"transaction_id,date,description,amount\n"
        b"check-nov,2024-11-09,November groceries,-15.00\n"
        b"check-dec,2024-12-06,December groceries,-19.50\n"
        b"check-extra,2024-12-10,Extra groceries,-4.17\n"
    ))
    db = BudgetDatabase(database_path)
    card = db.create_account("Rewards Card", "credit_card").financial_account_id
    ui.run().selectbox(key="import_account").select(card).run()
    import_bytes(ui, b"transaction_id,date,description,amount\ncard-dec,2024-12-09,Card groceries,-30.25\n")
    db.update_categories({
        "check-nov": "Groceries", "check-dec": "Groceries", "check-extra": "Groceries",
        TransactionRef(card, "card-dec"): "Groceries",
    })
    ui.run()

    def comparison_table():
        return next(table for table in ui.dataframe if "This Period" in table.value.columns)

    def detail_tables():
        return [table.value for table in ui.dataframe if table.key is None and "Description" in table.value.columns]

    assert {"**This Period** · 2024-12-01 to 2024-12-31", "**Previous Period** · 2024-11-01 to 2024-11-30"} <= {
        item.value for item in ui.caption
    }
    assert comparison_table().value.to_dict("records") == [
        {"Category": "Groceries", "This Period": "$53.92", "Previous Period": "$15.00", "Dollar Change": "+$38.92"},
    ]
    baseline = metric_values(ui)
    ui.selectbox(key="transaction_account").select(DEFAULT_ACCOUNT_ID).run()
    assert comparison_table().value.to_dict("records") == [
        {"Category": "Groceries", "This Period": "$23.67", "Previous Period": "$15.00", "Dollar Change": "+$8.67"},
    ]
    select_table_rows(ui, comparison_table().key, 0)
    assert {"**This Period** · Subtotal **$23.67**", "**Previous Period** · Subtotal **$15.00**"} <= {
        item.value for item in ui.markdown
    }
    current, previous = detail_tables()
    assert current["Description"].tolist() == ["Extra groceries", "December groceries"]
    assert current["Amount"].tolist() == ["-$4.17", "-$19.50"]
    assert previous["Description"].tolist() == ["November groceries"]
    assert previous["Amount"].tolist() == ["-$15.00"]
    assert set(current["Account"]) == set(previous["Account"]) == {"Default account"}

    ui.selectbox(key="transaction_account").select(card).run()
    assert any("No transactions in the previous period" in item.value for item in ui.info)
    assert comparison_table().value.to_dict("records") == [
        {"Category": "Groceries", "This Period": "$30.25", "Previous Period": "—"},
    ]
    assert not detail_tables()
    select_table_rows(ui, comparison_table().key, 0)
    current, = detail_tables()
    assert current["Description"].tolist() == ["Card groceries"]
    assert current["Account"].tolist() == ["Rewards Card"]
    assert metric_values(ui) == baseline

    ui.text_input(key="transaction_search").set_value("previous search").run()
    button(ui, "View in Transactions").click().run()
    assert not ui.exception
    assert ui.selectbox(key="selected_month").value == "2024-12"
    assert ui.selectbox(key="transaction_account").value == card
    assert ui.selectbox(key="transaction_category").value == "Groceries"
    assert ui.text_input(key="transaction_search").value == ""
    ledger = next(table.value for table in ui.dataframe if table.key and table.key.startswith("transactions_"))
    assert ledger["Description"].tolist() == ["Card groceries"]
    assert any('window.pennybookNavigation?.go("transactions")' in item.proto.body for item in ui.get("html"))
    jump_serial = ui.session_state["workspace_jump_serial"]

    button(ui, "Review uncategorized").click().run()
    assert ui.selectbox(key="transaction_account").value == card
    assert ui.selectbox(key="transaction_category").value == "Needs Review"
    assert ui.session_state["workspace_jump_serial"] == jump_serial
    assert not any('window.pennybookNavigation?.go("transactions")' in item.proto.body for item in ui.get("html"))


def test_goals_trip_demo_prefill_and_month_selector_follow_the_workspace(app):
    ui, database_path = app
    import_bytes(ui, SAMPLE)
    actuals = metric_values(ui)
    month = ui.selectbox(key="selected_month").value
    db = BudgetDatabase(database_path)
    db.set_budget_limit(month, "Housing", "1500.75")
    db.set_budget_limit(month, "Groceries", "399.25")
    db.set_budget_limit("2026-11", "Groceries", "999.99")
    ui.run()

    def metric(label):
        return next(item.value for item in ui.metric if item.label == label)

    ui.text_input(key=f"plan_income_{month}").set_value("2200.00")
    button(ui, "Prefill from category limits").click().run()
    assert ui.text_input(key=f"plan_expenses_{month}").value == "1900.00"
    assert ui.text_input(key=f"plan_income_{month}").value == "2200.00"
    assert db.monthly_plan(month).planned_expenses_cents == 0
    button(ui, "Save monthly plan").click().run()

    ui.text_input(key="add_goal_name").set_value("Trip")
    ui.text_input(key="add_goal_target").set_value("1200.00")
    ui.date_input(key="add_goal_deadline").set_value(date(2027, 6, 1))
    button(ui, "Save goal").click().run()
    goal, = db.list_savings_goals()
    ui.text_input(key=f"add_allocation_{month}_name").set_value("Trip fund")
    ui.text_input(key=f"add_allocation_{month}_amount").set_value("100.00")
    ui.selectbox(key=f"add_allocation_{month}_goal").select(goal.goal_id)
    button(ui, "Save allocation").click().run()
    assert not ui.exception
    assert metric("Earmarked") == "$100.00"
    assert metric("Left to allocate") == "$200.00"
    assert any("$0.00 saved" in item.proto.body for item in ui.get("html"))

    contribution_key = f"log_contribution_{goal.goal_id}"
    ui.date_input(key=f"{contribution_key}_date").set_value(date(2026, 12, 21))
    ui.text_input(key=f"{contribution_key}_amount").set_value("60.00")
    button(ui, "Save contribution").click().run()
    assert not ui.exception
    progress = next(item.proto.body for item in ui.get("html") if "Progress toward Trip" in item.proto.body)
    assert "$60.00 saved" in progress and "$1,140.00 remaining" in progress
    assert 'max="120000" value="6000"' in progress
    assert metric("Earmarked") == "$100.00"
    assert metric_values(ui) == actuals

    ui.text_input(key=f"plan_expenses_{month}").set_value("2150.00")
    button(ui, "Save monthly plan").click().run()
    assert metric("Shortfall") == "$50.00"
    ui.selectbox(key="selected_month").select("2026-11").run()
    assert metric("Earmarked") == "$0.00"
    assert metric("Expected income") == "$0.00"
    assert any("$60.00 saved" in item.proto.body for item in ui.get("html"))
    ui.selectbox(key="selected_month").select(month).run()
    assert metric("Shortfall") == "$50.00"
    assert metric("Earmarked") == "$100.00"

    saved, = db.list_savings_goals()
    contribution, = saved.contributions
    ui.selectbox(key=f"manage_contribution_{goal.goal_id}").select(contribution.contribution_id).run()
    ui.text_input(key=f"contribution_{contribution.contribution_id}_amount").set_value("61.28")
    ui.button(key=f"FormSubmitter:contribution_{contribution.contribution_id}-Save contribution").click().run()
    assert any("$61.28 saved" in item.proto.body for item in ui.get("html"))
    button(ui, "Remove contribution").click().run()
    assert not ui.exception
    assert any("$0.00 saved" in item.proto.body for item in ui.get("html"))
    assert metric("Earmarked") == "$100.00"
    assert metric_values(ui) == actuals


def test_goals_and_plans_in_one_demo_are_absent_in_another_demo():
    first = AppTest.from_file(str(APP_DIR / "streamlit_app.py"), default_timeout=20).run()
    second = AppTest.from_file(str(APP_DIR / "streamlit_app.py"), default_timeout=20).run()
    for session in (first, second):
        button(session, "Try the demo").click().run()
        assert not session.exception
    first_dir = first.session_state["public_demo_directory"]
    second_dir = second.session_state["public_demo_directory"]
    try:
        month = first.selectbox(key="selected_month").value
        first.text_input(key=f"plan_income_{month}").set_value("500")
        button(first, "Save monthly plan").click().run()
        first.text_input(key="add_goal_name").set_value("Demo-only trip")
        first.text_input(key="add_goal_target").set_value("1200")
        button(first, "Save goal").click().run()
        first_db = BudgetDatabase(Path(first_dir.name) / "budget.sqlite3")
        goal, = first_db.list_savings_goals()
        first.text_input(key=f"log_contribution_{goal.goal_id}_amount").set_value("60")
        button(first, "Save contribution").click().run()
        assert any("$60.00 saved" in item.proto.body for item in first.get("html"))

        second.run()
        assert not first.exception and not second.exception
        assert next(item.value for item in second.metric if item.label == "Expected income") == "$0.00"
        assert any(item.value == "No savings goals yet." for item in second.caption)
        assert first_db.monthly_plan(month).expected_income_cents == 50000
        assert first_db.list_savings_goals()[0].saved_cents == 6000
    finally:
        first_dir.cleanup()
        second_dir.cleanup()
