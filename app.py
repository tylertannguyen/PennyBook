"""Streamlit presentation only; validation and persistence live in budget/."""

import json
import os
import sqlite3
from base64 import b64encode
from collections import Counter
from datetime import date
from hashlib import sha256
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

import streamlit as st

from budget.database import (
    CATEGORIES,
    BudgetDatabase,
    BudgetStorageError,
    BudgetStore,
    ImportConflictError,
    ImportUndoBlockedError,
    ImportUndoPreview,
)
from budget.importer import DATE_FORMATS, CsvMapping, ImportValidationError, read_csv_columns
from budget.receipt_ocr import ReceiptOCRError, extract_receipt_text
from budget.receipt_text import parse_receipt_text
from budget.receipts import ReceiptFields, validate_receipt_image
from budget.recurring import RecurringCharge


APP_DIR = Path(__file__).resolve().parent
SAMPLE_PATH = APP_DIR / "sample_data" / "transactions.csv"
BANK_SAMPLE_PATH = APP_DIR / "sample_data" / "bank_statement.csv"
RECURRING_SAMPLE_PATH = APP_DIR / "sample_data" / "recurring_transactions.csv"
PORTFOLIO_SAMPLE_PATH = APP_DIR / "sample_data" / "portfolio_demo.csv"
RECEIPT_SAMPLE_PATH = APP_DIR / "sample_data" / "market_receipt.png"


def usd(cents: int, *, signed: bool = False) -> str:
    """Format money without converting stored integer cents to float."""
    sign = "-" if cents < 0 else "+" if signed and cents > 0 else ""
    dollars, remainder = divmod(abs(cents), 100)
    return f"{sign}${dollars:,}.{remainder:02d}"


def month_label(month: str) -> str:
    return date.fromisoformat(f"{month}-01").strftime("%B %Y")


def details(record: dict) -> str:
    return f"{record['date']} · {record['description']} · {usd(record['amount_cents'])}"


def transaction_label(record: dict) -> str:
    return f"{details(record)} · ID {record['transaction_id']}"


def reset_category_editor() -> None:
    st.session_state["editor_revision"] = st.session_state.get("editor_revision", 0) + 1


def show_import_error(error: Exception) -> None:
    if isinstance(error, ImportValidationError):
        st.error("Nothing was saved. Fix the rows below and preview again.")
        st.dataframe(
            [{"CSV row": issue.row_number, "Error": issue.message} for issue in error.issues],
            hide_index=True, width="stretch",
        )
    elif isinstance(error, ImportConflictError):
        st.error("Nothing was saved. These IDs have different transaction details.")
        st.dataframe(
            [{
                "CSV row": conflict.row_number,
                "Transaction ID": conflict.transaction_id,
                "Existing details": details(conflict.existing),
                "Incoming details": details(conflict.incoming),
            } for conflict in error.conflicts],
            hide_index=True, width="stretch",
        )
    else:
        st.error(f"Import could not be completed. {error}")


def render_csv_preview(db: BudgetStore, data: bytes, filename: str | None) -> None:
    try:
        headers = read_csv_columns(data)
    except ImportValidationError as error:
        st.session_state.pop("csv_preview", None)
        show_import_error(error)
        return

    file_hash = sha256(data).hexdigest()
    required_columns = []
    for field, column in zip(("Date", "Description", "Amount"), st.columns(3)):
        name = field.lower()
        required_columns.append(column.selectbox(
            f"{field} column", headers, index=headers.index(name) if name in headers else None,
            key=f"csv_{name}_{file_hash}",
        ))

    id_control, format_control, sign_control = st.columns(3)
    id_options = [None, *headers]
    id_column = id_control.selectbox(
        "Transaction ID column", id_options,
        index=id_options.index("transaction_id") if "transaction_id" in headers else 0,
        format_func=lambda value: "No ID column" if value is None else value,
        key=f"csv_id_{file_hash}",
    )
    date_format = format_control.selectbox("Date format", list(DATE_FORMATS), key=f"csv_format_{file_hash}")
    reverse_signs = sign_control.checkbox(
        "Reverse amount signs", key=f"csv_reverse_{file_hash}",
        help="Use this when the CSV records expenses as positive and credits as negative.",
    )

    date_column, description_column, amount_column = required_columns
    if None in required_columns:
        st.session_state.pop("csv_preview", None)
        st.button("Preview import", disabled=True)
        return

    mapping = CsvMapping(
        date_column, description_column, amount_column,
        transaction_id=id_column, date_format=date_format, reverse_signs=reverse_signs,
    )
    context = (file_hash, filename, mapping)
    previous_context, preview = st.session_state.get("csv_preview", (None, None))
    if previous_context != context:
        st.session_state.pop("csv_preview", None)
        preview = None

    if st.button("Preview import", type="primary"):
        st.session_state.pop("csv_preview", None)
        try:
            preview = db.preview_csv(data, mapping)
        except (ImportValidationError, ImportConflictError, sqlite3.Error, BudgetStorageError) as error:
            show_import_error(error)
            return
        st.session_state["csv_preview_revision"] = st.session_state.get("csv_preview_revision", 0) + 1
        st.session_state["csv_preview"] = (context, preview)
    if preview is None:
        return

    st.markdown("**Import preview**")
    statuses = {
        "new": "Ready to add",
        "same_id": "Matching ID, will skip",
        "possible_duplicate": "Possible duplicate",
    }
    st.dataframe(
        [{
            "CSV row": item.transaction.row_number,
            "Date": item.transaction.date,
            "Description": item.transaction.description,
            "Amount (USD)": usd(item.transaction.amount_cents),
            "Import status": statuses[item.status],
        } for item in preview],
        hide_index=True, width="stretch",
    )
    possible_duplicates = {
        item.transaction.row_number: item.transaction for item in preview if item.status == "possible_duplicate"
    }
    skipped_rows = []
    if possible_duplicates:
        st.caption("These rows match saved transactions. Unselected matches will be added as separate transactions.")
        # A new preview must discard selections held by the browser.
        preview_revision = st.session_state.get("csv_preview_revision", 0)
        skipped_rows = st.multiselect(
            "Possible duplicates to skip", list(possible_duplicates),
            format_func=lambda row: f"Row {row} · {possible_duplicates[row].description[:70]}",
            key=f"csv_duplicate_rows_{preview_revision}",
        )
    skip_count = sum(item.status == "same_id" for item in preview) + len(skipped_rows)
    st.caption(f"{len(preview) - skip_count} to add · {skip_count} to skip")
    if st.button("Confirm import", type="primary"):
        try:
            result = db.import_csv(
                data, mapping=mapping, skip_duplicate_rows=skipped_rows, expected_preview=preview, filename=filename,
            )
        except (ValueError, sqlite3.Error, BudgetStorageError) as error:
            st.session_state.pop("csv_preview", None)
            show_import_error(error)
        else:
            st.session_state.pop("csv_preview", None)
            st.session_state["import_notice"] = f"Import complete: {result.added} added · {result.skipped} skipped."
            if months := db.list_months():
                st.session_state["selected_month"] = months[0]
            reset_category_editor()
            st.rerun()


def render_import_panel(db: BudgetStore, *, public_demo: bool = False) -> None:
    with st.container(border=True, key="transactions_import"):
        st.subheader("Import CSV", anchor="import-csv")
        if notice := st.session_state.pop("import_notice", None):
            st.success(notice)
        if public_demo:
            samples = {path.name: path for path in (BANK_SAMPLE_PATH, RECURRING_SAMPLE_PATH, SAMPLE_PATH)}
            filename = st.selectbox("Sample statement", list(samples), index=None)
            if filename is None:
                st.session_state.pop("csv_preview", None)
                st.button("Preview import", disabled=True)
            else:
                render_csv_preview(db, samples[filename].read_bytes(), filename)
            return

        upload_column, help_column = st.columns([3, 2])
        with upload_column:
            uploaded = st.file_uploader("Transactions CSV", type=["csv"], key="csv_upload")
        with help_column.expander("Sample files and CSV format"):
            for label, path, filename in (
                ("Download sample CSV", SAMPLE_PATH, "sample_transactions.csv"),
                ("Download bank sample CSV", BANK_SAMPLE_PATH, "bank_statement.csv"),
                ("Download recurring sample CSV", RECURRING_SAMPLE_PATH, "recurring_transactions.csv"),
            ):
                st.download_button(label, data=path.read_bytes(), file_name=filename, mime="text/csv")
            st.write(
                "Upload a UTF-8 CSV with headers, then map the date, description, and amount. "
                "An ID column is optional. Amounts use USD with up to two decimal places. "
                "After sign conversion, negative amounts are expenses and positive amounts are credits."
            )
        if uploaded is None:
            st.session_state.pop("csv_preview", None)
            st.button("Preview import", disabled=True)
        else:
            render_csv_preview(db, uploaded.getvalue(), getattr(uploaded, "name", None))


def show_import_undo_receipts(transactions: list[dict]) -> None:
    st.error("Undo is blocked by attached receipts. Remove the attachments in Transaction details to continue.")
    for transaction in transactions:
        st.text(transaction_label(transaction))


def render_import_undo(db: BudgetStore, preview: ImportUndoPreview) -> None:
    batch = preview.batch
    count = preview.transaction_count
    target = (batch.batch_id, count)
    requested = st.session_state.get("import_undo_target")
    if requested != target:
        if requested is not None:
            st.session_state.pop("import_undo_target", None)
            st.info("The latest import changed. Review it again before undoing.")
        if st.button("Undo latest import", key=f"review_import_undo_{batch.batch_id}"):
            st.session_state["import_undo_target"] = target
            st.rerun()
        return

    st.text(batch.filename)
    unit = "transaction" if count == 1 else "transactions"
    st.warning(f"Undo will remove {count:,} {unit} from this import.")
    if preview.protected_transactions:
        show_import_undo_receipts(preview.protected_transactions)

    confirm, cancel = st.columns(2)
    if cancel.button("Cancel undo"):
        st.session_state.pop("import_undo_target", None)
        st.rerun()
    if confirm.button(
        "Confirm undo", type="primary", key=f"confirm_import_undo_{batch.batch_id}_{count}",
        disabled=bool(preview.protected_transactions),
    ):
        try:
            removed = db.undo_import(batch.batch_id, expected_count=count)
        except ImportUndoBlockedError as error:
            show_import_undo_receipts(error.transactions)
        except (ValueError, sqlite3.Error, BudgetStorageError) as error:
            st.error(f"Import could not be undone. {error}")
        else:
            st.session_state.pop("import_undo_target", None)
            st.session_state.pop("csv_preview", None)
            st.session_state["import_undo_notice"] = f"Import undone. Removed {removed:,} {unit}."
            reset_category_editor()
            st.rerun()


def render_import_history(db: BudgetStore) -> None:
    with st.container(border=True, key="transactions_history"):
        st.subheader("Import History")
        if notice := st.session_state.pop("import_undo_notice", None):
            st.success(notice)
        batches = db.list_import_batches()
        if not batches:
            st.caption("Confirmed imports will appear here.")
            return

        preview = db.preview_import_undo()
        if preview is not None:
            render_import_undo(db, preview)
        else:
            st.session_state.pop("import_undo_target", None)
            st.caption("No active imports with transactions to undo.")

        entries = []
        for batch in batches:
            status = "Undone" if batch.undone_at is not None else "Active"
            entries.append(
                '<li class="import-history-row">'
                f'<div class="import-history-file"><strong>{escape(batch.filename)}</strong>'
                f'<time datetime="{batch.imported_at.replace(" ", "T")}Z">{batch.imported_at} UTC</time></div>'
                f'<span>{batch.rows_added:,} added · {batch.rows_skipped:,} skipped</span>'
                f'<span class="import-history-status">{status}</span></li>'
            )
        st.html(f'<ul class="import-history-list" role="list" aria-label="Confirmed imports">{"".join(entries)}</ul>')


def render_receipt_ocr(image: bytes, upload_key: str) -> None:
    if not st.button(
        "Extract receipt details", key=f"{upload_key}_ocr",
        help="Uses Tesseract on this computer to fill blank receipt fields.",
    ):
        return
    try:
        parsed = parse_receipt_text(extract_receipt_text(image))
    except ReceiptOCRError as error:
        st.warning(f"{error} Enter the details manually.")
        return

    total = None
    if parsed.total_cents is not None:
        dollars, cents = divmod(parsed.total_cents, 100)
        total = f"{dollars}.{cents:02d}"

    filled = False
    for field, value in (("merchant", parsed.merchant), ("date", parsed.purchase_date), ("total", total)):
        key = f"{upload_key}_{field}"
        current = st.session_state.get(key)
        blank = current is None or (isinstance(current, str) and not current.strip())
        if value is not None and blank:
            st.session_state[key] = value
            filled = True
    if filled:
        st.info("Review the extracted details and fill in any blanks.")
    else:
        st.info("No blank fields could be filled. You can edit the receipt details below.")


def render_receipt_matches(
    db: BudgetStore, fields: ReceiptFields, image: bytes, upload_key: str, revision: int,
) -> None:
    matches = db.receipt_candidates(fields)
    if not matches:
        st.info(
            f"No expense for {usd(fields.total_cents)} has a transaction date within three days of "
            f"{fields.purchase_date.isoformat()}. Check the date and total, or import the expense and try again."
        )
        return

    names = Counter((item["date"], item["description"]) for item in matches)
    rows = []
    for item in matches:
        description = item["description"]
        if names[item["date"], description] > 1:
            description = f"{description} · ID {item['transaction_id']}"
        rows.append({"Date": item["date"], "Description": description, "Amount": usd(item["amount_cents"])})

    # Row selection is positional, so reset it when the ordered candidates change.
    candidate_ids = json.dumps([item["transaction_id"] for item in matches]).encode("utf-8")
    match_key = f"{upload_key}_{fields.purchase_date}_{fields.total_cents}_{sha256(candidate_ids).hexdigest()}"
    st.caption("Select the expense that matches this receipt.")
    # Give descriptions enough room to wrap when the list narrows.
    selection = st.dataframe(
        rows, hide_index=True, width="stretch", row_height=68,
        column_config={
            "Date": st.column_config.TextColumn(width=84),
            "Description": st.column_config.TextColumn(width=98),
            "Amount": st.column_config.TextColumn(width=max(76, 16 + 8 * len(rows[0]["Amount"])), alignment="right"),
        },
        key=f"{match_key}_expense", on_select="rerun", selection_mode="single-row",
    ).selection.rows
    selected = matches[selection[0]] if selection and 0 <= selection[0] < len(matches) else None
    if selected is not None:
        st.text(f"Attach to {transaction_label(selected)}")
    attach = st.button("Attach receipt", type="primary", disabled=selected is None, key=f"{match_key}_attach")
    if attach and selected is not None:
        transaction_id = selected["transaction_id"]
        try:
            added = db.attach_receipt(transaction_id, fields, image)
        except (ValueError, sqlite3.Error, BudgetStorageError) as error:
            st.error(f"Could not attach the receipt. {error}")
        else:
            month = selected["date"][:7]
            st.session_state[f"transaction_detail_{month}"] = transaction_id
            message = "Receipt attached." if added else "This image is already attached to the selected expense."
            st.session_state["receipt_notice"] = f"{message} See Transaction details for {month_label(month)}."
            st.session_state["receipt_notice_transaction"] = transaction_label(selected)
            st.session_state["receipt_upload_revision"] = revision + 1
            st.rerun()


def private_receipt_url(image: bytes) -> str:
    # Send bytes through the authenticated session instead of Streamlit's shared /media endpoint.
    image_type = "png" if image.startswith(b"\x89PNG\r\n\x1a\n") else "jpeg"
    return f"data:image/{image_type};base64,{b64encode(image).decode('ascii')}"


def render_receipt_matching(
    db: BudgetStore, *, mode: Literal["local", "demo", "account"] = "local",
) -> None:
    public_demo = mode == "demo"
    with st.container(key="receipts"):
        st.html(APP_DIR / "receipts.css")
        st.header("Receipts")
        if notice := st.session_state.pop("receipt_notice", None):
            st.success(notice)
            if transaction := st.session_state.pop("receipt_notice_transaction", None):
                st.text(transaction)

        revision = st.session_state.get("receipt_upload_revision", 0)
        with st.container(border=True, key="receipt_upload"):
            st.subheader("Sample receipt" if public_demo else "Upload")
            if public_demo:
                if not st.checkbox("Use sample Market receipt", key=f"sample_receipt_{revision}"):
                    return
                image = RECEIPT_SAMPLE_PATH.read_bytes()
            else:
                uploaded = st.file_uploader(
                    "Receipt image", type=["jpg", "jpeg", "png"], key=f"receipt_upload_{revision}",
                    help="Upload a JPG or PNG up to 10 MB and 25 megapixels.",
                )
                if uploaded is None:
                    return
                image = uploaded.getvalue()
            try:
                validate_receipt_image(image)
            except ValueError as error:
                st.error(str(error))
                return

        upload_key = f"receipt_{revision}_{sha256(image).hexdigest()}"
        with st.container(border=True, key="receipt_review"):
            st.subheader("Review details")
            preview, controls = st.columns([2, 3])
            preview_image = private_receipt_url(image) if mode == "account" else image
            preview.image(preview_image, caption="Receipt preview", width="stretch")
            with controls:
                if mode == "local":
                    render_receipt_ocr(image, upload_key)
                merchant = st.text_input(
                    "Merchant", value="Market" if public_demo else "", key=f"{upload_key}_merchant",
                )
                purchase_date = st.date_input(
                    "Purchase date", value=date(2026, 12, 5) if public_demo else None,
                    min_value=date.min, max_value=date.max, format="YYYY-MM-DD", key=f"{upload_key}_date",
                )
                total = st.text_input(
                    "Receipt total (USD)", value="92.47" if public_demo else "",
                    placeholder="92.47", key=f"{upload_key}_total",
                )

        with st.container(border=True, key="receipt_match"):
            st.subheader("Match transaction")
            if not merchant.strip() or purchase_date is None or not total.strip():
                st.caption("Enter the merchant, purchase date, and total to find matching expenses.")
                return
            try:
                fields = ReceiptFields.from_inputs(merchant, purchase_date, total)
            except ValueError as error:
                st.error(str(error))
                return
            render_receipt_matches(db, fields, image, upload_key, revision)


def render_transaction_details(
    db: BudgetStore, month: str, transactions: list[dict], *, personal: bool = False,
) -> None:
    by_id = {row["transaction_id"]: row for row in transactions}
    key = f"transaction_detail_{month}"
    previous = st.session_state.get(key)
    if previous is not None and previous not in by_id:
        st.session_state.pop(key)
    with st.expander("Transaction details", expanded=st.session_state.get(key) in by_id):
        selected = st.selectbox(
            "Transaction", list(by_id), index=None,
            format_func=lambda transaction_id: transaction_label(by_id[transaction_id]),
            key=key,
        )
        if selected is None:
            return
        transaction = by_id[selected]
        st.text(f"{transaction_label(transaction)} · {transaction['category']}")
        if notice := st.session_state.pop("receipt_remove_notice", None):
            st.success(notice)

        attachments = db.list_receipts(selected)
        if not attachments:
            st.caption("No receipt attachments.")
            return
        for attachment in attachments:
            with st.container(border=True):
                st.text(f"{attachment.merchant} · {attachment.purchase_date} · {usd(-transaction['amount_cents'])}")
                image = private_receipt_url(attachment.image) if personal else attachment.image
                st.image(image, width=320)
                if st.button("Remove receipt", key=f"remove_receipt_{selected}_{attachment.image_hash}"):
                    db.remove_receipt(selected, attachment.image_hash)
                    st.session_state["receipt_remove_notice"] = "Receipt removed."
                    st.rerun()


def clear_transaction_filters() -> None:
    st.session_state["transaction_search"] = ""
    st.session_state["transaction_category"] = "All categories"
    reset_category_editor()


def render_ledger(db: BudgetStore, month: str | None, transactions: list[dict]) -> None:
    st.header("Transactions")
    with st.container(key="transactions_toolbar"):
        if transactions:
            search, category, actions = st.columns([2, 1, 1], vertical_alignment="bottom")
            query = search.text_input(
                "Search descriptions", key="transaction_search", on_change=reset_category_editor,
            ).strip().casefold()
            selected_category = category.selectbox(
                "Category filter", ("All categories", *CATEGORIES),
                key="transaction_category", on_change=reset_category_editor,
            )
        else:
            actions = st.container()
        actions.html('<a class="ledger-import" href="#import-csv">Import CSV</a>')

    if month is None:
        st.info("No transactions yet. Import a CSV to start your ledger.")
        return
    if not transactions:
        st.info(f"No transactions in {month_label(month)}. Choose another month in Overview or import a CSV.")
        return
    if notice := st.session_state.pop("category_notice", None):
        st.success(notice)

    matching = [
        item for item in transactions
        if query in item["description"].casefold()
        and (selected_category == "All categories" or item["category"] == selected_category)
    ]
    if not matching:
        st.info(f"No transactions match these filters in {month_label(month)}.")
        st.button("Clear filters", on_click=clear_transaction_filters)
        return

    rows = [{
        "Date": item["date"],
        "Description": item["description"],
        "Category": item["category"],
        "Amount": usd(item["amount_cents"], signed=True),
    } for item in matching]
    amount_width = max(112, 24 + 9 * max(len(row["Amount"]) for row in rows))
    editor_key = f"transactions_{month}_{st.session_state.get('editor_revision', 0)}"
    with st.container(border=True, key="transactions_ledger"):
        count_label = str(len(transactions)) if len(matching) == len(transactions) else f"{len(matching)} of {len(transactions)}"
        st.caption(f"{count_label} transactions · {month_label(month)}")
        st.html('<p class="ledger-scroll-hint">Scroll for more columns.</p>')
        with st.form("category_form", border=False):
            edited = st.data_editor(
                rows, key=editor_key, hide_index=True, width="stretch", num_rows="fixed", row_height=34,
                disabled=["Date", "Description", "Amount"],
                column_config={
                    "Date": st.column_config.TextColumn(width=112),
                    "Description": st.column_config.TextColumn(width=232),
                    "Category": st.column_config.SelectboxColumn(options=list(CATEGORIES), width=144, required=True),
                    "Amount": st.column_config.TextColumn(alignment="right", width=amount_width),
                },
            )
            save_clicked = st.form_submit_button("Save categories", type="primary")

        if save_clicked:
            changes = {
                original["transaction_id"]: changed["Category"]
                for original, changed in zip(matching, edited)
                if original["category"] != changed["Category"]
            }
            try:
                db.update_categories(changes)
            except (ValueError, sqlite3.Error, BudgetStorageError) as exc:
                st.error(f"Categories could not be saved. {exc}")
            else:
                reset_category_editor()
                count = len(changes)
                st.session_state["category_notice"] = f"Saved {count} categor{'y' if count == 1 else 'ies'}."
                st.rerun()


def render_category_budgets(db: BudgetStore, month: str, spending: dict[str, int]) -> None:
    period = month_label(month)
    st.subheader("Budget progress")
    if notice := st.session_state.pop("budget_notice", None):
        st.success(notice)

    limits = db.list_budget_limits(month)
    rows = []
    for category in dict.fromkeys([*limits, *spending]):
        name = escape(category)
        spent = spending.get(category, 0)
        limit = limits.get(category)
        if limit is None:
            status = f"<p>{usd(spent)} spent · No budget set</p>"
        else:
            left = limit - spent
            balance = f"{usd(left)} left" if left >= 0 else f"{usd(-left)} over budget"
            tone = ' class="overview-over-budget"' if left < 0 else ""
            status = (
                f'<p>{usd(spent)} spent of {usd(limit)} · <span{tone}>{balance}</span></p>'
                f'<progress aria-label="{name} budget used" max="{limit}" value="{min(spent, limit)}"></progress>'
            )
        rows.append(f'<li class="overview-budget-row"><strong>{name}</strong>{status}</li>')
    if rows:
        st.html(f'<ul class="overview-budget-list">{"".join(rows)}</ul>')
    else:
        st.caption("No budget set for this month.")

    with st.expander("Set limit"):
        category = st.selectbox("Budget category", CATEGORIES, key=f"budget_category_{month}")
        current_limit = limits.get(category)
        initial_value = ""
        if current_limit is not None:
            dollars, cents = divmod(current_limit, 100)
            initial_value = f"{dollars}.{cents:02d}"

        with st.form(f"budget_form_{month}_{category}"):
            limit_usd = st.text_input(
                "Spending limit (USD)", value=initial_value, placeholder="100.00",
                help="Enter a positive amount with up to two decimal places.",
            )
            save, remove = st.columns(2)
            save_clicked = save.form_submit_button("Save limit", type="primary")
            remove_clicked = remove.form_submit_button("Remove limit", disabled=current_limit is None)

    if save_clicked or remove_clicked:
        try:
            if save_clicked:
                db.set_budget_limit(month, category, limit_usd.strip())
            else:
                db.remove_budget_limit(month, category)
        except (ValueError, sqlite3.Error, BudgetStorageError) as exc:
            st.error(f"Could not update the spending limit. {exc}")
        else:
            action = "Saved" if save_clicked else "Removed"
            st.session_state["budget_notice"] = f"{action} the {category} limit for {period}."
            st.rerun()


def render_category_spending(spending: dict[str, int], has_transactions: bool) -> None:
    st.subheader("Spending by category")
    if not spending:
        st.caption("No spending this month." if has_transactions else "No transactions this month.")
        return

    # Keep order and labels in exact cents. Only the plotted coordinates use floats.
    categories = sorted(spending, key=lambda category: (-spending[category], category))
    rows = [{"Category": category, "Spending (USD)": spending[category] / 100, "Amount": usd(spending[category])}
            for category in categories]
    label_space = 16 + 8 * max(len(row["Amount"]) for row in rows)
    st.vega_lite_chart(
        rows,
        {
            "height": {"step": 32},
            "background": "#FFFFFF",
            "encoding": {"y": {
                "field": "Category", "type": "nominal", "sort": categories,
                "axis": {"title": None, "domain": False, "ticks": False, "labelPadding": 8, "labelLimit": 110},
            }},
            "layer": [
                {
                    "mark": {"type": "bar", "size": 12, "cornerRadiusEnd": 4, "color": "#17212E", "opacity": 0.55},
                    "encoding": {"x": {
                        "field": "Spending (USD)", "type": "quantitative", "axis": None,
                        "scale": {"nice": False, "range": [0, {"expr": f"max(1, width - {label_space})"}]},
                    }},
                },
                {
                    "mark": {"type": "text", "align": "right", "color": "#17212E", "fontSize": 13},
                    "encoding": {"x": {"value": {"expr": "width"}}, "text": {"field": "Amount"}},
                },
            ],
            "config": {"view": {"stroke": None}, "axis": {"labelColor": "#17212E", "labelFontSize": 13}},
        },
        theme=None, width="stretch",
    )


def render_overview(
    db: BudgetStore, demo_data: bool, *, personal: bool = False,
) -> tuple[str | None, list[dict]]:
    st.html(APP_DIR / "overview.css")
    months = db.list_months()
    with st.container(key="overview_heading"):
        badge = '<span class="overview-demo">Demo data</span>' if demo_data else ""
        st.html(f'<div class="overview-identity">Pennybook{badge}</div>')
        title, month_control = st.columns([2, 1], vertical_alignment="center")
        title.title("Overview")
        if months:
            # Offer empty months within imported years, while defaulting to actual data.
            years = sorted({month[:4] for month in months}, reverse=True)
            options = [f"{year}-{month:02d}" for year in years for month in range(12, 0, -1)]
            if st.session_state.get("selected_month") not in options:
                st.session_state["selected_month"] = months[0]
            selected_month = month_control.selectbox("Month", options, format_func=month_label, key="selected_month")

    if not months:
        st.info("Your budget starts here. Import a CSV to see your spending and limits.")
        if personal:
            with st.container(horizontal=True):
                st.html('<a class="overview-import" href="#import-csv">Import a bank statement</a>')
                st.html('<a class="overview-skip" href="#recurring-charges">Skip setup</a>')
        else:
            st.html('<a class="overview-import" href="#import-csv">Import CSV</a>')
        return None, []

    summary = db.monthly_summary(selected_month)
    with st.container(border=True, key="overview_totals"):
        credits, spending, net = st.columns(3, gap=None)
        credits.metric("Total credits", usd(summary.credits_cents))
        spending.metric("Spending", usd(summary.spending_cents))
        net.metric("Net cash flow", usd(summary.net_cents))

    transactions = db.list_transactions(selected_month)
    by_category = db.spending_by_category(selected_month)
    with st.container(key="overview_panels"):
        chart, budgets = st.columns([1.1, 1])
        with chart, st.container(border=True, key="overview_spending"):
            render_category_spending(by_category, bool(transactions))
        with budgets, st.container(border=True, key="overview_budgets"):
            render_category_budgets(db, selected_month, by_category)
    return selected_month, transactions


def render_confirmed_ledger(charges: list[RecurringCharge]) -> None:
    rows = "".join(
        f"<tr><td>{escape(charge.description)}</td><td>{usd(-charge.amount_cents)}</td>"
        f"<td>{charge.last_charge_date}</td></tr>"
        for charge in charges
    )
    st.html(
        '<table class="recurring-ledger" aria-label="Confirmed recurring charges">'
        '<thead><tr><th scope="col">Description</th><th scope="col">Amount</th>'
        f'<th scope="col">Last charge date</th></tr></thead><tbody>{rows}</tbody></table>'
    )


def save_recurring_decision(db: BudgetStore, charge: RecurringCharge, decision: str) -> None:
    try:
        db.set_recurring_decision(charge.normalized_description, charge.amount_cents, decision)
    except (ValueError, sqlite3.Error, BudgetStorageError) as exc:
        st.session_state["recurring_error"] = f"Decision could not be saved. {exc}"
    else:
        st.session_state["recurring_notice"] = f"Recurring charge {decision}."


def render_recurring_reviews(db: BudgetStore, charges: list[RecurringCharge]) -> None:
    for index, charge in enumerate(charges):
        if index:
            st.divider()
        summary, actions = st.columns([2, 1], vertical_alignment="center")
        summary.html(
            f'<div class="recurring-match"><strong>{escape(charge.description)}</strong>'
            f'<span>{usd(-charge.amount_cents)}</span></div>'
        )
        status = (
            f"{charge.charge_count} matching monthly charges"
            if charge.decision == "pending" else charge.decision.capitalize()
        )
        summary.caption(f"{status} · Last charged {charge.last_charge_date}")

        # Match the stored identity even if the latest description has changed spelling.
        identity = json.dumps([charge.normalized_description, charge.amount_cents])
        options = [("Confirm", "confirmed"), ("Dismiss", "dismissed")]
        options = [(label, decision) for label, decision in options if decision != charge.decision]
        for control, (label, decision) in zip(actions.columns(len(options)), options):
            control.button(
                label, key=f"recurring_{label.lower()}:{identity}",
                type="primary" if decision == "confirmed" else "secondary", width="stretch",
                on_click=save_recurring_decision, args=(db, charge, decision),
            )


def render_recurring_charges(db: BudgetStore, *, has_history: bool) -> None:
    with st.container(key="recurring_charges"):
        st.html(APP_DIR / "recurring.css")
        st.header("Recurring Charges")
        charges = db.list_recurring_charges()
        confirmed = [charge for charge in charges if charge.decision == "confirmed"]
        with st.container(border=True, key="recurring_confirmed"):
            st.metric("Confirmed recurring charges", usd(db.confirmed_recurring_total()))
            st.caption("Estimated monthly total across all imported history.")
            if not has_history:
                st.info("No transaction history yet. Import a CSV to look for recurring charges.")
                return
            if confirmed:
                render_confirmed_ledger(confirmed)
            else:
                st.caption("No confirmed recurring charges yet.")

        if notice := st.session_state.pop("recurring_notice", None):
            st.success(notice)
        if error := st.session_state.pop("recurring_error", None):
            st.error(error)

        pending = [charge for charge in charges if charge.decision == "pending"]
        with st.container(border=True, key="recurring_suggestions"):
            st.subheader(
                "Suggestions",
                help="Matches have the same expense amount and description, ignoring case and extra spaces, "
                "on at least three distinct dates with consecutive gaps of 25–35 days.",
            )
            if pending:
                render_recurring_reviews(db, pending)
            else:
                st.caption("No suggestions to review.")

        reviewed = [charge for charge in charges if charge.decision != "pending"]
        if reviewed:
            with st.expander("Saved decisions"):
                render_recurring_reviews(db, reviewed)


def public_demo_database() -> BudgetDatabase:
    # The directory handle lives as long as the Streamlit session that owns it.
    if "public_demo_directory" not in st.session_state:
        directory = TemporaryDirectory(prefix="pennybook-demo-")
        try:
            db = BudgetDatabase(Path(directory.name) / "budget.sqlite3")
            db.import_csv(PORTFOLIO_SAMPLE_PATH.read_bytes(), filename=PORTFOLIO_SAMPLE_PATH.name)
        except Exception:
            directory.cleanup()
            raise
        st.session_state["public_demo_directory"] = directory
        return db
    return BudgetDatabase(Path(st.session_state["public_demo_directory"].name) / "budget.sqlite3")


def main() -> None:
    st.set_page_config(page_title="Pennybook · Local budget", page_icon="💵", layout="wide")
    default_db_path = APP_DIR / "data" / "budget.sqlite3"
    db_path = Path(os.environ.get("BUDGET_DB_PATH", str(default_db_path)))
    demo_data = os.environ.get("BUDGET_DEMO") == "1" and db_path.resolve() != default_db_path.resolve()
    try:
        db = BudgetDatabase(db_path)
    except (OSError, sqlite3.Error) as exc:
        st.error(f"Could not open the budget database: {exc}")
        return
    render_workspace(db, demo_data=demo_data)


def render_workspace(
    db: BudgetStore, *, mode: Literal["local", "demo", "account"] = "local", demo_data: bool = False,
) -> None:
    personal = mode == "account"
    public_demo = mode == "demo"
    overview = st.container(key="overview")
    try:
        with st.container(key="transactions"):
            st.html(APP_DIR / "transactions.css")
            ledger = st.container()
            render_import_panel(db, public_demo=public_demo)
            render_import_history(db)

        render_receipt_matching(db, mode=mode)
        # Process imports and undo before registering the month and ledger widgets.
        with overview:
            selected_month, transactions = render_overview(db, demo_data or public_demo, personal=personal)
        with ledger:
            render_ledger(db, selected_month, transactions)
            if transactions and selected_month is not None:
                render_transaction_details(db, selected_month, transactions, personal=personal)
        render_recurring_charges(db, has_history=selected_month is not None)
    except BudgetStorageError as exc:
        st.error(str(exc))
    except sqlite3.Error as exc:
        st.error(f"Could not read the local budget: {exc}")


if __name__ == "__main__":
    main()
