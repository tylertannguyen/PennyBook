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

from budget.database import BudgetDatabase
from budget.receipts import ReceiptFields


APP_DIR = Path(__file__).resolve().parents[1]
SAMPLE = (APP_DIR / "sample_data" / "transactions.csv").read_bytes()
BANK_SAMPLE = (APP_DIR / "sample_data" / "bank_statement.csv").read_bytes()
RECEIPT_SAMPLE = (APP_DIR / "sample_data" / "market_receipt.png").read_bytes()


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
    return next(table for table in app.dataframe if list(table.value.columns) == ["Date", "Description", "Category", "Amount"])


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
    assert not ui.selectbox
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
    for name in ("Date", "Description", "Amount"):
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
    revision = ui.session_state["editor_revision"]
    ui.session_state[f"transactions_2026-12_{revision}"] = {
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
    ui.selectbox(key="transaction_detail_2026-12").select("new-grocery").run()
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
    ui.session_state[f"transactions_2026-12_{ui.session_state['editor_revision']}"] = {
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
    return next(table for table in ui.dataframe if list(table.value.columns) == ["Date", "Description", "Amount"])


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
            {"Date": "2026-12-05", "Description": "Market, weekly groceries", "Amount": "-$92.47"},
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
            {"Date": "2026-12-05", "Description": "Market, weekly groceries", "Amount": "-$92.47"},
            {"Date": "2026-12-07", "Description": "Other grocery store", "Amount": "-$92.47"},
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
    assert any(item.value == "2026-12-05 · Market, weekly groceries · -$92.47 · ID dec-003" for item in ui.text)
    assert metric_values(ui) == before_metrics
    assert budget_rows(ui) == before_budgets
    assert ui.selectbox(key="transaction_detail_2026-12").value == "dec-003"

    restarted = AppTest.from_file(str(APP_DIR / "app.py"), default_timeout=20).run()
    restarted.selectbox(key="transaction_detail_2026-12").select("dec-003").run()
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
