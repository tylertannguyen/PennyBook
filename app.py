"""Streamlit presentation only; validation and persistence live in budget/."""

import json
import os
import sqlite3
from base64 import b64encode
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime
from hashlib import sha256
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import streamlit as st

from budget.bills import BILL_FREQUENCIES, BillOverride, ManualBill, charge_key, upcoming_bills
from budget.database import (
    ACCOUNT_TYPES,
    CATEGORIES,
    DEFAULT_ACCOUNT_ID,
    UNCATEGORIZED,
    BudgetDatabase,
    BudgetStorageError,
    BudgetStore,
    FinancialAccount,
    ImportConflictError,
    ImportUndoBlockedError,
    ImportUndoPreview,
    TransactionRef,
)
from budget.goals import ALLOCATION_TYPES, GoalContribution, MonthlyPlan, PlanAllocation, SavingsGoal
from budget.importer import DATE_FORMATS, CsvMapping, ImportValidationError, read_csv_columns
from budget.receipt_ocr import ReceiptOCRError, extract_receipt_text
from budget.receipt_text import parse_receipt_text
from budget.receipts import ReceiptFields, validate_receipt_image
from budget.recurring import RecurringCharge
from budget.transfers import TransferPair


APP_DIR = Path(__file__).resolve().parent
SAMPLE_PATH = APP_DIR / "sample_data" / "transactions.csv"
BANK_SAMPLE_PATH = APP_DIR / "sample_data" / "bank_statement.csv"
CHECKING_SAMPLE_PATH = APP_DIR / "sample_data" / "checking_payments.csv"
CARD_SAMPLE_PATH = APP_DIR / "sample_data" / "credit_card_purchases.csv"
RECURRING_SAMPLE_PATH = APP_DIR / "sample_data" / "recurring_transactions.csv"
RULE_SAMPLE_PATH = APP_DIR / "sample_data" / "category_rule_followup.csv"
PORTFOLIO_SAMPLE_PATH = APP_DIR / "sample_data" / "portfolio_demo.csv"
RECEIPT_SAMPLE_PATH = APP_DIR / "sample_data" / "market_receipt.png"
NEEDS_REVIEW = "Needs Review"
TRANSFER_STATUS = "Transfer"
RULE_OPTION = "Use this category for future matches"
RULE_HELP = "Matches the original description after ignoring case and extra whitespace."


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
    return f"{details(record)} · {record['financial_account_name']} · ID {record['transaction_id']}"


def reset_category_editor() -> None:
    st.session_state["editor_revision"] = st.session_state.get("editor_revision", 0) + 1


def render_workspace_styles() -> None:
    colors = {
        "action": st.get_option("theme.primaryColor"),
        "surface": st.get_option("theme.secondaryBackgroundColor"),
        "text": st.get_option("theme.textColor"),
        "border": st.get_option("theme.borderColor"),
        "error": st.get_option("theme.redTextColor"),
    }
    variables = " ".join(f"--workspace-{name}: {value};" for name, value in colors.items() if value)
    st.html(f"<style>:root {{ {variables} }}</style>")
    st.html(APP_DIR / "workspace.css")


def render_workspace_navigation() -> None:
    render_workspace_styles()
    with st.sidebar.container(key="workspace_navigation"):
        st.markdown("**Pennybook**")
        st.html(
            '<nav aria-label="Budget views">'
            '<a href="#overview">Overview</a>'
            '<a href="#goals">Goals</a>'
            '<a href="#transactions">Transactions</a>'
            '<a href="#recurring-charges">Recurring Charges</a>'
            '<a href="#receipts">Receipts</a>'
            '</nav>'
        )


def request_workspace_jump(anchor: str) -> None:
    serial = st.session_state.get("workspace_jump_serial", 0) + 1
    st.session_state["workspace_jump_serial"] = serial
    st.session_state["workspace_jump"] = (anchor, serial)


def render_workspace_jumps() -> None:
    st.html(APP_DIR / "workspace_navigation.html", unsafe_allow_javascript=True)
    if pending := st.session_state.pop("workspace_jump", None):
        anchor, serial = pending
        st.html(
            f'<script>/* jump {serial} */ requestAnimationFrame(() => '
            f'window.pennybookNavigation?.go({json.dumps(anchor)}));</script>',
            unsafe_allow_javascript=True,
        )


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


def render_csv_preview(db: BudgetStore, data: bytes, filename: str | None, financial_account_id: str) -> None:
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
    context = (file_hash, filename, mapping, financial_account_id)
    previous_context, preview = st.session_state.get("csv_preview", (None, None))
    if previous_context != context:
        st.session_state.pop("csv_preview", None)
        preview = None

    if st.button("Preview import"):
        st.session_state.pop("csv_preview", None)
        try:
            preview = db.preview_csv(data, mapping, financial_account_id=financial_account_id)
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
            "Proposed category": item.proposed_category if item.status != "same_id" else "—",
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
    if st.button("Confirm import"):
        try:
            result = db.import_csv(
                data, mapping=mapping, skip_duplicate_rows=skipped_rows, expected_preview=preview, filename=filename,
                financial_account_id=financial_account_id,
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


def render_accounts(db: BudgetStore, accounts: dict[str, FinancialAccount]) -> None:
    with st.expander("Manage accounts"):
        if notice := st.session_state.pop("financial_account_notice", None):
            st.success(notice)
        st.dataframe(
            [{"Account": account.name, "Type": ACCOUNT_TYPES[account.kind]} for account in accounts.values()],
            hide_index=True,
        )
        with st.form("create_financial_account", clear_on_submit=True):
            name = st.text_input("Account name")
            kind = st.selectbox("Account type", list(ACCOUNT_TYPES), format_func=ACCOUNT_TYPES.__getitem__)
            create = st.form_submit_button("Create account")
        if create:
            try:
                account = db.create_account(name, kind)
            except (ValueError, sqlite3.Error, BudgetStorageError) as error:
                st.error(f"Could not create the account. {error}")
            else:
                st.session_state["import_account"] = account.financial_account_id
                st.session_state["financial_account_notice"] = f"Created {account.name}."
                st.rerun()


def render_import_panel(
    db: BudgetStore, accounts: dict[str, FinancialAccount], *, public_demo: bool = False,
) -> None:
    with st.container(border=True, key="transactions_import"):
        st.subheader("Import CSV", anchor="import-csv")
        if notice := st.session_state.pop("import_notice", None):
            st.success(notice)
        if st.session_state.get("import_account") not in accounts:
            st.session_state["import_account"] = DEFAULT_ACCOUNT_ID
        financial_account_id = st.selectbox(
            "Destination account", list(accounts), key="import_account",
            format_func=lambda key: accounts[key].name,
        )
        if public_demo:
            samples = {path.name: path for path in (
                BANK_SAMPLE_PATH, RECURRING_SAMPLE_PATH, SAMPLE_PATH, RULE_SAMPLE_PATH,
                CHECKING_SAMPLE_PATH, CARD_SAMPLE_PATH,
            )}
            filename = st.selectbox("Sample statement", list(samples), index=None)
            if filename is None:
                st.session_state.pop("csv_preview", None)
                st.button("Preview import", disabled=True)
            else:
                render_csv_preview(db, samples[filename].read_bytes(), filename, financial_account_id)
            return

        upload_column, help_column = st.columns([3, 2])
        with upload_column:
            uploaded = st.file_uploader("Transactions CSV", type=["csv"], key="csv_upload")
        with help_column.expander("Sample files and CSV format"):
            for label, path, filename in (
                ("Download sample CSV", SAMPLE_PATH, "sample_transactions.csv"),
                ("Download bank sample CSV", BANK_SAMPLE_PATH, "bank_statement.csv"),
                ("Download recurring sample CSV", RECURRING_SAMPLE_PATH, "recurring_transactions.csv"),
                ("Download category rule follow-up CSV", RULE_SAMPLE_PATH, RULE_SAMPLE_PATH.name),
                ("Download transfer demo checking CSV", CHECKING_SAMPLE_PATH, CHECKING_SAMPLE_PATH.name),
                ("Download transfer demo credit card CSV", CARD_SAMPLE_PATH, CARD_SAMPLE_PATH.name),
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
            render_csv_preview(db, uploaded.getvalue(), getattr(uploaded, "name", None), financial_account_id)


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

    st.text(f"{batch.filename} · {batch.financial_account_name}")
    unit = "transaction" if count == 1 else "transactions"
    st.warning(f"Undo will remove {count:,} {unit} from this import. Any linked transfers will be unlinked.")
    if preview.protected_transactions:
        show_import_undo_receipts(preview.protected_transactions)

    confirm, cancel = st.columns(2)
    if cancel.button("Cancel undo"):
        st.session_state.pop("import_undo_target", None)
        st.rerun()
    if confirm.button(
        "Confirm undo", key=f"confirm_import_undo_{batch.batch_id}_{count}",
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
                f'<span class="import-history-account">{escape(batch.financial_account_name)}</span>'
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

    names = Counter((item["financial_account_id"], item["date"], item["description"]) for item in matches)
    rows = []
    for item in matches:
        description = item["description"]
        if names[item["financial_account_id"], item["date"], description] > 1:
            description = f"{description} · ID {item['transaction_id']}"
        rows.append({
            "Date": item["date"], "Description": description,
            "Account": item["financial_account_name"], "Amount": usd(item["amount_cents"]),
        })

    # Row selection is positional, so reset it when the ordered candidates change.
    candidate_ids = json.dumps([TransactionRef.from_row(item) for item in matches]).encode("utf-8")
    match_key = f"{upload_key}_{fields.purchase_date}_{fields.total_cents}_{sha256(candidate_ids).hexdigest()}"
    st.caption("Select the expense that matches this receipt.")
    # Give descriptions enough room to wrap when the list narrows.
    selection = st.dataframe(
        rows, hide_index=True, width="stretch", row_height=68,
        column_config={
            "Date": st.column_config.TextColumn(width=84),
            "Description": st.column_config.TextColumn(width=98),
            "Account": st.column_config.TextColumn(width=96),
            "Amount": st.column_config.TextColumn(width=max(76, 16 + 8 * len(rows[0]["Amount"])), alignment="right"),
        },
        key=f"{match_key}_expense", on_select="rerun", selection_mode="single-row",
    ).selection.rows
    selected = matches[selection[0]] if selection and 0 <= selection[0] < len(matches) else None
    if selected is not None:
        st.text(f"Attach to {transaction_label(selected)}")
    attach = st.button("Attach receipt", type="primary", disabled=selected is None, key=f"{match_key}_attach")
    if attach and selected is not None:
        ref = TransactionRef.from_row(selected)
        try:
            added = db.attach_receipt(ref, fields, image)
        except (ValueError, sqlite3.Error, BudgetStorageError) as error:
            st.error(f"Could not attach the receipt. {error}")
        else:
            month = selected["date"][:7]
            st.session_state[f"transaction_detail_{month}"] = ref
            if st.session_state.get("transaction_account") not in (None, ref.financial_account_id):
                st.session_state["transaction_account"] = ref.financial_account_id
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
    by_id = {TransactionRef.from_row(row): row for row in transactions}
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
        status = TRANSFER_STATUS if transaction["is_transfer"] else transaction["category"]
        st.text(f"{transaction_label(transaction)} · {status}")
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


def set_transaction_category(category: str) -> None:
    st.session_state["transaction_search"] = ""
    st.session_state["transaction_category"] = category
    st.session_state["review_all_months"] = False
    reset_category_editor()


def clear_transaction_filters(category: str = "All categories") -> None:
    st.session_state["transaction_account"] = None
    set_transaction_category(category)


def open_review_inbox() -> None:
    clear_transaction_filters(NEEDS_REVIEW)
    request_workspace_jump("transactions")


def open_spending_transactions(category: str) -> None:
    set_transaction_category(category)
    request_workspace_jump("transactions")


def save_categories(
    db: BudgetStore, changes: dict[TransactionRef, str], *, remember_rule: bool, review_only: bool = False,
) -> None:
    try:
        db.update_categories(changes, remember_rule=remember_rule, only_uncategorized=review_only)
    except (ValueError, sqlite3.Error, BudgetStorageError) as exc:
        st.error(f"Categories could not be saved. {exc}")
    else:
        reset_category_editor()
        count = len(changes)
        notice = f"Saved {count} categor{'y' if count == 1 else 'ies'}."
        if remember_rule:
            st.session_state.pop("csv_preview", None)
            notice += " Category rule saved."
        st.session_state["category_notice"] = notice
        st.rerun()


def render_review_rows(db: BudgetStore, matching: list[dict], rows: list[dict], columns: dict, key: str) -> None:
    selection = st.dataframe(
        rows, key=key, hide_index=True, width="stretch", row_height=34,
        column_config=columns, on_select="rerun", selection_mode="multi-row",
    ).selection.rows
    selected = [matching[index] for index in selection if 0 <= index < len(matching)]
    if not selected:
        st.caption("Select one or more transactions to apply a category.")
        return

    # A rule checkbox belongs to the current selection and never carries over.
    selection_key = sha256(json.dumps([TransactionRef.from_row(row) for row in selected]).encode()).hexdigest()
    with st.form(f"{key}_{selection_key}", border=False):
        st.caption(f"{len(selected)} selected")
        category = st.selectbox(
            "Category to apply", [category for category in CATEGORIES if category != UNCATEGORIZED], index=None,
        )
        remember = len(selected) == 1 and st.checkbox(RULE_OPTION, help=RULE_HELP)
        apply_clicked = st.form_submit_button("Apply category")
    if apply_clicked:
        if category is None:
            st.error("Choose a category to apply.")
            return
        changes = {TransactionRef.from_row(row): category for row in selected}
        save_categories(db, changes, remember_rule=remember, review_only=True)


def ledger_table_data(transactions: list[dict]) -> tuple[list[dict], dict]:
    rows = [{
        "Date": item["date"],
        "Description": item["description"],
        "Account": item["financial_account_name"],
        "Category": item["category"],
        "Amount": usd(item["amount_cents"], signed=True),
    } for item in transactions]
    amount_width = max(112, 24 + 9 * max(len(row["Amount"]) for row in rows))
    columns = {
        "Date": st.column_config.TextColumn(width=112),
        "Description": st.column_config.TextColumn(width=232),
        "Account": st.column_config.TextColumn(width=136),
        "Category": st.column_config.SelectboxColumn(options=list(CATEGORIES), width=144, required=True),
        "Amount": st.column_config.TextColumn(alignment="right", width=amount_width),
    }
    if any(item["is_transfer"] for item in transactions):
        for row, item in zip(rows, transactions):
            row["Status"] = TRANSFER_STATUS if item["is_transfer"] else ""
        columns["Status"] = st.column_config.TextColumn(width=100)
    return rows, columns


def render_transaction_toolbar(
    month: str | None, accounts: dict[str, FinancialAccount],
) -> tuple[str, str, str | None, bool]:
    st.header("Transactions", anchor="transactions")
    with st.container(key="transactions_toolbar"):
        if month is not None:
            search, category_control, account_control, actions = st.columns([2, 1, 1, 1], vertical_alignment="bottom")
            query = search.text_input(
                "Search descriptions", key="transaction_search", on_change=reset_category_editor,
            ).strip().casefold()
            selected_category = category_control.selectbox(
                "Category filter", ("All categories", NEEDS_REVIEW, TRANSFER_STATUS, *CATEGORIES),
                key="transaction_category", on_change=reset_category_editor,
            )
            account_filter = account_control.selectbox(
                "Account filter", [None, *accounts], key="transaction_account", on_change=reset_category_editor,
                format_func=lambda key: "All accounts" if key is None else accounts[key].name,
            )
        else:
            actions = st.container()
        actions.button(
            "Import CSV", key="transactions_import_action", type="primary",
            on_click=request_workspace_jump, args=("import-csv",),
        )
    if month is None:
        return "", "All categories", None, False

    reviewing = selected_category == NEEDS_REVIEW
    with st.container(key="transactions_review_actions", horizontal=True, vertical_alignment="center"):
        st.button(
            "All transactions" if reviewing else "Review uncategorized",
            key="toggle_transaction_review", on_click=set_transaction_category,
            args=("All categories" if reviewing else NEEDS_REVIEW,),
        )
        all_months = reviewing and st.checkbox(
            "Include all months", key="review_all_months", on_change=reset_category_editor,
        )
    return query, selected_category, account_filter, all_months


def render_ledger(
    db: BudgetStore, month: str | None, transactions: list[dict],
    query: str, selected_category: str, account_filter: str | None, all_months: bool,
) -> None:
    if month is None:
        st.info("No transactions yet. Import a CSV to start your ledger.")
        return
    if notice := st.session_state.pop("category_notice", None):
        st.success(notice)

    reviewing = selected_category == NEEDS_REVIEW
    period = "All months" if all_months else month_label(month)
    visible_transactions = db.list_uncategorized_transactions() if all_months else transactions
    if not visible_transactions and not reviewing:
        st.info(f"No transactions in {period}. Choose another month in Overview or import a CSV.")
        return

    category = UNCATEGORIZED if reviewing else selected_category
    matching = [
        item for item in visible_transactions
        if query in item["description"].casefold()
        and (account_filter is None or item["financial_account_id"] == account_filter)
        and (category == "All categories" or (
            TRANSFER_STATUS if item["is_transfer"] else item["category"]
        ) == category)
    ]
    if not matching:
        if reviewing and not query:
            st.info(f"No transactions need review · {period}.")
        else:
            st.info(f"No transactions match these filters in {period}.")
        st.button("Clear filters", on_click=clear_transaction_filters)
        return

    rows, columns = ledger_table_data(matching)
    read_only = [name for name in columns if name != "Category"]

    revision = st.session_state.get("editor_revision", 0)
    row_key = sha256(json.dumps(matching, sort_keys=True).encode()).hexdigest()
    with st.container(border=True, key="transactions_ledger"):
        count = len(matching)
        if reviewing:
            phrase = "transaction needs" if count == 1 else "transactions need"
            st.caption(f"{count:,} {phrase} review · {period}")
        else:
            count_label = str(count) if count == len(transactions) else f"{count} of {len(transactions)}"
            st.caption(f"{count_label} transactions · {period}")
        st.html('<p class="ledger-scroll-hint">Scroll for more columns.</p>')
        if reviewing:
            render_review_rows(db, matching, rows, columns, f"review_{month}_{revision}_{row_key}")
            return

        editor_key = f"transactions_{month}_{revision}_{row_key}"
        with st.form("category_form", border=False):
            edited = st.data_editor(
                rows, key=editor_key, hide_index=True, width="stretch", num_rows="fixed", row_height=34,
                disabled=read_only, column_config=columns,
            )
            remember = st.checkbox(
                RULE_OPTION, key=f"{editor_key}_remember",
                help=f"{RULE_HELP} Available when saving a category for one transaction.",
            )
            save_clicked = st.form_submit_button("Save categories")

        if save_clicked:
            changes = {
                TransactionRef.from_row(original): changed["Category"]
                for original, changed in zip(matching, edited)
                if original["category"] != changed["Category"]
            }
            save_categories(db, changes, remember_rule=remember)


def render_category_rules(db: BudgetStore) -> None:
    with st.expander("Saved category rules"):
        if notice := st.session_state.pop("category_rule_notice", None):
            st.success(notice)
        rules = db.list_category_rules()
        if not rules:
            st.caption("No category rules saved.")
            return

        rule_key = sha256(json.dumps(rules).encode()).hexdigest()
        selection = st.dataframe(
            [{"Matched description": description, "Category": category} for description, category in rules.items()],
            key=f"category_rules_{rule_key}", hide_index=True, on_select="rerun", selection_mode="single-row",
        ).selection.rows
        selected = list(rules)[selection[0]] if selection and 0 <= selection[0] < len(rules) else None
        if st.button("Remove selected rule", disabled=selected is None) and selected is not None:
            try:
                db.remove_category_rule(selected)
            except (ValueError, sqlite3.Error, BudgetStorageError) as exc:
                st.error(f"Category rule could not be removed. {exc}")
            else:
                st.session_state.pop("csv_preview", None)
                st.session_state["category_rule_notice"] = "Category rule removed."
                st.rerun()


def transfer_label(pair: TransferPair) -> str:
    return (
        f"{pair.outgoing['financial_account_name']} · {details(pair.outgoing)} → "
        f"{pair.incoming['financial_account_name']} · {details(pair.incoming)}"
    )


def render_transfer_choices(db: BudgetStore, pairs: list[TransferPair], month: str, *, confirming: bool) -> None:
    choices = {
        (TransactionRef.from_row(pair.outgoing), TransactionRef.from_row(pair.incoming)): pair
        for pair in pairs
    }
    options_key = sha256(json.dumps(list(choices)).encode()).hexdigest()
    key = f"transfer_{'suggested' if confirming else 'linked'}_{month}_{options_key}"
    selected = st.selectbox(
        "Suggested transfer" if confirming else "Linked transfer",
        list(choices), format_func=lambda refs: transfer_label(choices[refs]), index=None, key=key,
    )
    if selected is not None:
        pair = choices[selected]
        outgoing, incoming = st.columns(2)
        for column, heading, row in (
            (outgoing, "Money out", pair.outgoing),
            (incoming, "Money in", pair.incoming),
        ):
            column.caption(heading)
            column.text(f"{row['financial_account_name']} · {details(row)}")

    action = "Confirm transfer" if confirming else "Unlink transfer"
    selection_key = sha256(json.dumps(selected).encode()).hexdigest()
    if st.button(action, disabled=selected is None, key=f"{key}_{selection_key}_save") and selected is not None:
        try:
            if confirming:
                db.confirm_transfer(*selected)
            else:
                db.unlink_transfer(*selected)
        except (ValueError, sqlite3.Error, BudgetStorageError) as error:
            st.error(f"Could not update the transfer. {error}")
        else:
            st.session_state["transfer_notice"] = "Transfer confirmed." if confirming else "Transfer unlinked."
            reset_category_editor()
            st.rerun()


def render_transfers(db: BudgetStore, month: str) -> None:
    suggested, linked = db.transfer_review(month)
    with st.expander("Transfers", expanded=bool(suggested or linked)):
        if notice := st.session_state.pop("transfer_notice", None):
            st.success(notice)
        if suggested:
            st.caption("Matches use opposite amounts in different accounts with dates within three days.")
            counts = Counter(
                TransactionRef.from_row(row)
                for pair in suggested for row in (pair.outgoing, pair.incoming)
            )
            if max(counts.values()) > 1:
                st.info("Some entries have several possible matches. Check both rows before confirming a pair.")
            render_transfer_choices(db, suggested, month, confirming=True)
        else:
            st.caption("No transfer suggestions for this month.")

        if linked:
            render_transfer_choices(db, linked, month, confirming=False)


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

    with st.expander("Set limit", key="set_overview_limit"):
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
            save_clicked = save.form_submit_button("Save limit")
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
    text_color = st.get_option("theme.textColor")
    st.vega_lite_chart(
        rows,
        {
            "height": {"step": 32},
            "background": "transparent",
            "encoding": {"y": {
                "field": "Category", "type": "nominal", "sort": categories,
                "axis": {"title": None, "domain": False, "ticks": False, "labelPadding": 8, "labelLimit": 110},
            }},
            "layer": [
                {
                    "mark": {"type": "bar", "size": 12, "cornerRadiusEnd": 4, "color": text_color, "opacity": 0.55},
                    "encoding": {"x": {
                        "field": "Spending (USD)", "type": "quantitative", "axis": None,
                        "scale": {"nice": False, "range": [0, {"expr": f"max(1, width - {label_space})"}]},
                    }},
                },
                {
                    "mark": {"type": "text", "align": "right", "color": text_color, "fontSize": 13},
                    "encoding": {"x": {"value": {"expr": "width"}}, "text": {"field": "Amount"}},
                },
            ],
            "config": {"view": {"stroke": None}, "axis": {"labelColor": text_color, "labelFontSize": 13}},
        },
        theme=None, width="stretch",
    )


def render_period_expenses(label: str, expenses: list[dict], subtotal: int, has_transactions: bool) -> None:
    if not has_transactions:
        st.markdown(f"**{label}**")
        st.caption("No transactions for the selected account filter.")
        return

    st.markdown(f"**{label}** · Subtotal **{usd(subtotal)}**")
    if expenses:
        rows, columns = ledger_table_data(expenses)
        st.dataframe(
            rows, hide_index=True, width="stretch", row_height=34, column_config=columns,
            column_order=("Date", "Description", "Account", "Amount"),
        )
    else:
        st.caption("No spending in this category.")


def render_spending_comparison(db: BudgetStore, month: str, accounts: dict[str, FinancialAccount]) -> None:
    account_filter = st.session_state.get("transaction_account")
    account = accounts.get(account_filter)
    report = db.spending_comparison(month, workspace_today(), financial_account_id=account_filter if account else None)
    previous = report.previous

    with st.container(border=True, key="overview_comparison"):
        st.subheader("Month-over-Month Spending")
        st.html(
            f'<p class="overview-comparison-account">Account filter · {escape(account.name if account else "All accounts")}'
            ' · <a href="#transactions">Change account filter</a></p>'
        )
        st.caption(f"**This Period** · {report.current.start} to {report.current.end}")
        previous_dates = f"{previous.start} to {previous.end}" if previous else "No earlier calendar month"
        st.caption(f"**Previous Period** · {previous_dates}")
        if not report.current_has_transactions:
            st.info("No transactions in this period for the selected account filter.")
        if not report.previous_has_transactions:
            st.info("No transactions in the previous period for the selected account filter.")
        if not report.categories:
            if report.current_has_transactions or report.previous_has_transactions:
                st.caption("No spending in either period.")
            return

        rows = []
        for category in report.categories:
            row = {
                "Category": category.category,
                "This Period": usd(category.current_cents) if report.current_has_transactions else "—",
                "Previous Period": usd(category.previous_cents) if report.previous_has_transactions else "—",
            }
            if category.change_cents is not None:
                row["Dollar Change"] = usd(category.change_cents, signed=True)
            rows.append(row)
        columns = {label: st.column_config.TextColumn(alignment="right") for label in rows[0] if label != "Category"}
        identity = sha256(json.dumps([month, account_filter, [row["Category"] for row in rows]]).encode()).hexdigest()

        st.caption("Select a category to see its transactions.")
        selected = st.dataframe(
            rows, hide_index=True, width="stretch", row_height=34, column_config=columns,
            key=f"spending_comparison_{identity}", on_select="rerun", selection_mode="single-row",
        ).selection.rows
        if selected and 0 <= selected[0] < len(report.categories):
            category = report.categories[selected[0]]
            with st.container(key="overview_comparison_details"):
                st.markdown(f"#### {category.category} transactions")
                st.button("View in Transactions", on_click=open_spending_transactions, args=(category.category,))
                render_period_expenses(
                    "This Period", category.current_expenses, category.current_cents, report.current_has_transactions,
                )
                render_period_expenses(
                    "Previous Period", category.previous_expenses, category.previous_cents, report.previous_has_transactions,
                )


def render_overview(
    db: BudgetStore, demo_data: bool, accounts: dict[str, FinancialAccount], months: list[str], today: date,
    *, personal: bool = False,
) -> tuple[str, list[dict]]:
    st.html(APP_DIR / "overview.css")
    planning_months = db.list_planning_months()
    years = {int(month[:4]) for month in (*months, *planning_months)}
    years.update((today.year, min(today.year + 1, date.max.year)))
    options = [f"{year:04d}-{month:02d}" for year in sorted(years, reverse=True) for month in range(12, 0, -1)]
    with st.container(key="overview_heading"):
        if demo_data:
            st.html('<p class="overview-demo">Demo data</p>')
        title, month_control, actions = st.columns([2, 1, 1], vertical_alignment="center")
        title.title("Overview", anchor="overview")
        if st.session_state.get("selected_month") not in options:
            st.session_state["selected_month"] = months[0] if months else today.isoformat()[:7]
        selected_month = month_control.selectbox("Month", options, format_func=month_label, key="selected_month")

    transactions = db.list_transactions(selected_month) if months else []
    if months:
        review_count = sum(row["category"] == UNCATEGORIZED and not row["is_transfer"] for row in transactions)
        actions.button(f"{NEEDS_REVIEW} · {review_count:,}", type="primary", on_click=open_review_inbox)
    else:
        actions.button(
            "Import a bank statement" if personal else "Import CSV", key="overview_import_action",
            type="primary", on_click=request_workspace_jump, args=("import-csv",),
        )

    with st.container(key="overview_body"):
        if not months:
            st.info("Your budget starts here. Import a CSV to see your spending and limits.")
            if personal:
                st.html('<a href="#recurring-charges">Skip setup</a>')
            return selected_month, transactions

        summary = db.monthly_summary(selected_month)
        with st.container(border=True, key="overview_totals"):
            credits, spending, net = st.columns(3, gap=None)
            credits.metric("Total credits", usd(summary.credits_cents))
            spending.metric("Spending", usd(summary.spending_cents))
            net.metric("Net cash flow", usd(summary.net_cents))

        by_category = db.spending_by_category(selected_month)
        with st.container(key="overview_panels"):
            budgets, chart = st.columns([1, 1.1])
            with budgets, st.container(border=True, key="overview_budgets"):
                render_category_budgets(db, selected_month, by_category)
            with chart, st.container(border=True, key="overview_spending"):
                render_category_spending(by_category, bool(transactions))
        render_spending_comparison(db, selected_month, accounts)
    return selected_month, transactions


def amount_field_value(cents: int | None) -> str:
    return usd(cents).removeprefix("$").replace(",", "") if cents is not None else ""


def save_goals_change(action: Callable, notice: str, *args, **kwargs) -> None:
    try:
        action(*args, **kwargs)
    except (ValueError, sqlite3.Error, BudgetStorageError) as error:
        st.error(str(error))
    else:
        st.session_state["goals_notice"] = notice
        st.rerun()


def distinct_record_labels(records: dict[str, str]) -> dict[str, str]:
    counts = Counter(records.values())
    return {key: f"{label} · {key}" if counts[label] > 1 else label for key, label in records.items()}


def select_goal_record(label: str, records: dict[str, str], *, key: str) -> str | None:
    if st.session_state.get(key) not in records:
        st.session_state.pop(key, None)
    labels = distinct_record_labels(records)
    return st.selectbox(label, list(labels), index=None, key=key, format_func=labels.__getitem__)


def prefill_plan_expenses(key: str, cents: int) -> None:
    st.session_state[key] = amount_field_value(cents)


def render_plan_inputs(db: BudgetStore, month: str, plan: MonthlyPlan) -> None:
    limits = db.list_budget_limits(month)
    total = sum(limits.values())
    expenses_key = f"plan_expenses_{month}"
    with st.expander("Edit monthly plan"):
        with st.form(f"monthly_plan_inputs_{month}", border=False):
            income_control, expense_control = st.columns(2)
            income = income_control.text_input(
                "Expected income (USD)", value=amount_field_value(plan.expected_income_cents), key=f"plan_income_{month}",
            )
            expenses = expense_control.text_input(
                "Planned expenses (USD)", value=amount_field_value(plan.planned_expenses_cents), key=expenses_key,
            )
            with st.container(horizontal=True):
                save = st.form_submit_button("Save monthly plan", type="primary")
                st.form_submit_button(
                    "Prefill from category limits", disabled=not limits,
                    help=f"Use the total of this month's category limits ({usd(total)})." if limits
                    else "Set a category limit for this month to use it here.",
                    on_click=prefill_plan_expenses, args=(expenses_key, total),
                )
        if save:
            save_goals_change(db.save_monthly_plan, "Monthly plan saved.", month, income, expenses)


def render_plan_allocation_form(
    db: BudgetStore, month: str, goal_labels: dict[str, str], allocation: PlanAllocation | None = None,
) -> None:
    key = f"allocation_{allocation.allocation_id}" if allocation else f"add_allocation_{month}"
    with st.form(key, border=False, clear_on_submit=allocation is None):
        name = st.text_input("Allocation name", value=allocation.name if allocation else "", key=f"{key}_name")
        kinds = list(ALLOCATION_TYPES)
        kind = st.selectbox(
            "Allocation type", kinds, index=kinds.index(allocation.kind) if allocation else 0,
            format_func=ALLOCATION_TYPES.__getitem__, key=f"{key}_kind",
        )
        amount = st.text_input(
            "Allocation amount (USD)", value=amount_field_value(allocation.amount_cents if allocation else None),
            key=f"{key}_amount",
        )
        options = [None, *goal_labels]
        goal_id = st.selectbox(
            "Linked goal (optional)", options, index=options.index(allocation.goal_id) if allocation else 0,
            format_func=lambda item: "No goal" if item is None else goal_labels[item], key=f"{key}_goal",
        )
        save = st.form_submit_button("Save allocation", type="primary")
        remove = allocation is not None and st.form_submit_button("Remove allocation")
    if remove and allocation is not None:
        save_goals_change(db.remove_plan_allocation, "Allocation removed.", month, allocation.allocation_id)
    elif save:
        save_goals_change(
            db.save_plan_allocation, "Allocation saved.", month, name, kind, amount,
            goal_id=goal_id, allocation_id=allocation.allocation_id if allocation else None,
        )


def render_monthly_plan(db: BudgetStore, month: str, plan: MonthlyPlan, goal_labels: dict[str, str]) -> None:
    with st.container(border=True, key="monthly_plan"):
        st.subheader("Monthly plan")
        st.caption(month_label(month))
        with st.container(key="plan_totals"):
            income, expenses, earmarked, balance = st.columns(4)
            income.metric("Expected income", usd(plan.expected_income_cents))
            expenses.metric("Planned expenses", usd(plan.planned_expenses_cents))
            earmarked.metric("Earmarked", usd(plan.earmarked_cents))
            left = plan.left_cents
            if left < 0:
                balance.container(key="plan_shortfall").metric("Shortfall", usd(-left))
            else:
                balance.metric("Left to allocate", usd(left))
        render_plan_inputs(db, month, plan)

        st.markdown("#### Allocations")
        if plan.allocations:
            st.dataframe(
                [{
                    "Name": item.name, "Type": ALLOCATION_TYPES[item.kind],
                    "Linked goal": goal_labels.get(item.goal_id, "—"), "Amount": usd(item.amount_cents),
                } for item in plan.allocations],
                hide_index=True, width="stretch", row_height=34, key=f"plan_allocations_{month}",
                column_config={"Amount": st.column_config.TextColumn(alignment="right")},
            )
        else:
            st.caption("No allocations for this month.")
        with st.container(horizontal=True):
            with st.popover("Add allocation", type="primary"):
                render_plan_allocation_form(db, month, goal_labels)
            if plan.allocations:
                allocations = {item.allocation_id: item for item in plan.allocations}
                with st.popover("Manage allocations"):
                    selected = select_goal_record(
                        "Allocation to edit",
                        {key: f"{item.name} · {usd(item.amount_cents)}" for key, item in allocations.items()},
                        key=f"manage_allocation_{month}",
                    )
                    if selected is not None:
                        render_plan_allocation_form(db, month, goal_labels, allocations[selected])


def render_goal_form(db: BudgetStore, goal: SavingsGoal | None = None) -> None:
    key = f"edit_goal_{goal.goal_id}" if goal else "add_goal"
    with st.form(key, border=False, clear_on_submit=goal is None):
        name = st.text_input("Goal name", value=goal.name if goal else "", key=f"{key}_name")
        target = st.text_input(
            "Target amount (USD)", value=amount_field_value(goal.target_cents if goal else None), key=f"{key}_target",
        )
        deadline = st.date_input(
            "Deadline (optional)", value=goal.deadline if goal else None, min_value=date.min, max_value=date.max,
            format="YYYY-MM-DD", key=f"{key}_deadline",
        )
        save = st.form_submit_button("Save goal", type="primary")
    if save:
        save_goals_change(
            db.save_savings_goal, "Goal saved.", name, target, deadline, goal_id=goal.goal_id if goal else None,
        )


def render_goal_contribution_form(
    db: BudgetStore, goal_id: str, today: date, contribution: GoalContribution | None = None,
) -> None:
    key = f"contribution_{contribution.contribution_id}" if contribution else f"log_contribution_{goal_id}"
    with st.form(key, border=False, clear_on_submit=contribution is None):
        recorded = st.date_input(
            "Contribution date", value=contribution.contribution_date if contribution else today,
            min_value=date.min, max_value=date.max, format="YYYY-MM-DD", key=f"{key}_date",
        )
        amount = st.text_input(
            "Contribution amount (USD)", value=amount_field_value(contribution.amount_cents if contribution else None),
            key=f"{key}_amount",
        )
        save = st.form_submit_button("Save contribution", type="primary")
        remove = contribution is not None and st.form_submit_button("Remove contribution")
    if remove and contribution is not None:
        save_goals_change(db.remove_goal_contribution, "Contribution removed.", goal_id, contribution.contribution_id)
    elif save:
        save_goals_change(
            db.save_goal_contribution, "Contribution saved.", goal_id, recorded, amount,
            contribution_id=contribution.contribution_id if contribution else None,
        )


def render_savings_goal(db: BudgetStore, goal: SavingsGoal, today: date) -> None:
    name = escape(goal.name)
    saved = goal.saved_cents
    with st.container(border=True, key=f"savings_goal_{goal.goal_id}"):
        st.html(
            f'<div class="goal-progress"><h4>{name}</h4>'
            f'<p><strong>{usd(saved)} saved</strong> of {usd(goal.target_cents)} · {usd(goal.remaining_cents)} remaining</p>'
            f'<progress aria-label="Progress toward {name}" max="{goal.target_cents}" '
            f'value="{min(saved, goal.target_cents)}"></progress></div>'
        )
        if goal.deadline:
            st.caption(f"Deadline · {goal.deadline}")
        with st.container(horizontal=True):
            with st.popover("Log contribution", type="primary"):
                render_goal_contribution_form(db, goal.goal_id, today)
            with st.popover("Edit goal"):
                render_goal_form(db, goal)
        with st.expander("Contributions"):
            if not goal.contributions:
                st.caption("No contributions recorded.")
                return
            st.dataframe(
                [{"Date": item.contribution_date.isoformat(), "Amount": usd(item.amount_cents)} for item in goal.contributions],
                hide_index=True, width="stretch", row_height=34, key=f"goal_contributions_{goal.goal_id}",
                column_config={"Amount": st.column_config.TextColumn(alignment="right")},
            )
            contributions = {item.contribution_id: item for item in goal.contributions}
            selected = select_goal_record(
                "Contribution to edit",
                {key: f"{item.contribution_date} · {usd(item.amount_cents)}" for key, item in contributions.items()},
                key=f"manage_contribution_{goal.goal_id}",
            )
            if selected is not None:
                render_goal_contribution_form(db, goal.goal_id, today, contributions[selected])


def render_goals(db: BudgetStore, month: str, today: date) -> None:
    st.html(APP_DIR / "goals.css")
    st.header("Goals", anchor="goals")
    if notice := st.session_state.pop("goals_notice", None):
        st.success(notice)
    plan = db.monthly_plan(month)
    goals = db.list_savings_goals()
    render_monthly_plan(db, month, plan, distinct_record_labels({goal.goal_id: goal.name for goal in goals}))
    st.subheader("Savings goals")
    st.caption("Log contributions to record savings. Monthly allocations show what you plan to set aside.")
    with st.popover("Add goal", type="primary"):
        render_goal_form(db)
    if not goals:
        st.caption("No savings goals yet.")
    for goal in goals:
        render_savings_goal(db, goal, today)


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


def workspace_today() -> date:
    timezone = st.context.timezone
    if timezone:
        try:
            return datetime.now(ZoneInfo(timezone)).date()
        except (ValueError, ZoneInfoNotFoundError):
            pass
    return date.today()


def render_manual_bill_form(db: BudgetStore, today: date, bill: ManualBill | None = None) -> None:
    amount_value = usd(bill.amount_cents).removeprefix("$").replace(",", "") if bill else ""
    key = f"edit_bill_{bill.bill_id}" if bill else "add_manual_bill"
    frequencies = list(BILL_FREQUENCIES)
    with st.form(key, border=False, clear_on_submit=bill is None):
        name = st.text_input("Bill name", value=bill.name if bill else "", key=f"{key}_name")
        amount = st.text_input("Bill amount (USD)", value=amount_value, placeholder="25.00", key=f"{key}_amount")
        due_date = st.date_input(
            "Due date", value=bill.due_date if bill else today, min_value=date.min, max_value=date.max,
            format="YYYY-MM-DD", key=f"{key}_date",
        )
        frequency = st.selectbox(
            "Frequency", frequencies, index=frequencies.index(bill.frequency) if bill else 0,
            format_func=BILL_FREQUENCIES.__getitem__, key=f"{key}_frequency",
        )
        save = st.form_submit_button("Save bill", type="primary")
        remove = bill is not None and st.form_submit_button("Remove bill")
    if not save and not remove:
        return
    try:
        if remove and bill is not None:
            db.remove_manual_bill(bill.bill_id)
        else:
            db.save_manual_bill(name, amount, due_date, frequency, bill_id=bill.bill_id if bill else None)
    except (ValueError, sqlite3.Error, BudgetStorageError) as error:
        st.error(f"Could not update the bill. {error}")
    else:
        st.session_state["upcoming_bill_notice"] = "Bill removed." if remove else "Bill saved."
        st.rerun()


def render_estimate_override(
    db: BudgetStore, charge: RecurringCharge, override: BillOverride | None,
) -> None:
    key = sha256(json.dumps([*charge_key(charge), charge.last_charge_date]).encode()).hexdigest()
    active_date = (
        override.due_date if override and override.observed_charge_date == date.fromisoformat(charge.last_charge_date)
        else None
    )
    active_amount = (
        usd(override.amount_cents).removeprefix("$").replace(",", "")
        if override and override.amount_cents is not None else ""
    )
    with st.form(f"estimate_override_{key}", border=False):
        due_date = st.date_input(
            "Next due date override", value=active_date, min_value=date.min, max_value=date.max,
            format="YYYY-MM-DD", help="Leave blank to use the estimate. A new observed charge resets this date.",
        )
        amount = st.text_input(
            "Amount override (USD)", value=active_amount, placeholder=usd(-charge.amount_cents),
            help="Leave blank to use the observed amount.",
        )
        save = st.form_submit_button("Save override", type="primary")
        reset = st.form_submit_button("Reset estimate", disabled=override is None)
    if not save and not reset:
        return
    try:
        db.save_bill_override(
            charge, due_date=None if reset else due_date, amount_usd=None if reset else amount.strip() or None,
        )
    except (ValueError, sqlite3.Error, BudgetStorageError) as error:
        st.error(f"Could not update the estimate. {error}")
    else:
        st.session_state["upcoming_bill_notice"] = "Estimate reset." if reset else "Estimate updated."
        st.rerun()


def render_upcoming_bills(db: BudgetStore, confirmed: list[RecurringCharge]) -> None:
    today = workspace_today()
    manual, overrides = db.bill_settings()
    forecast = upcoming_bills(today, manual, confirmed, overrides)
    with st.container(border=True, key="upcoming_bills"):
        st.subheader("Upcoming Bills")
        if notice := st.session_state.pop("upcoming_bill_notice", None):
            st.success(notice)
        st.metric("Total due in the next 30 days", usd(sum(bill.amount_cents for bill in forecast)))
        if not forecast:
            st.caption("No bills due in the next 30 days")
        else:
            rows = "".join(
                f"<tr><td>{escape(bill.name)}</td><td>{bill.due_date.isoformat()}</td>"
                f"<td>{usd(bill.amount_cents)}</td><td>{bill.source}</td></tr>"
                for bill in forecast
            )
            st.html(
                '<table class="recurring-ledger bills-ledger" aria-label="Upcoming bills">'
                '<thead><tr><th scope="col">Name</th><th scope="col">Due date</th>'
                '<th scope="col">Amount</th><th scope="col">Source</th></tr></thead>'
                f"<tbody>{rows}</tbody></table>"
            )

        with st.container(horizontal=True):
            with st.popover("Add bill", type="primary"):
                render_manual_bill_form(db, today)

            if manual:
                with st.popover("Manage manual bills"):
                    bills = {bill.bill_id: bill for bill in manual}
                    labels = {
                        bill.bill_id: f"{bill.name} · {bill.due_date} · {usd(bill.amount_cents)}"
                        f" · {BILL_FREQUENCIES[bill.frequency]}"
                        for bill in manual
                    }
                    counts = Counter(labels.values())
                    for key, label in labels.items():
                        if counts[label] > 1:
                            labels[key] = f"{label} · {key}"
                    if st.session_state.get("bill_to_manage") not in bills:
                        st.session_state.pop("bill_to_manage", None)
                    selected = st.selectbox(
                        "Manual bill", list(bills), index=None, format_func=labels.__getitem__, key="bill_to_manage",
                    )
                    if selected is not None:
                        render_manual_bill_form(db, today, bills[selected])

            if confirmed:
                with st.popover("Edit estimated bill"):
                    charges = {charge_key(charge): charge for charge in confirmed}
                    selected = st.selectbox(
                        "Detected bill", list(charges), index=None,
                        format_func=lambda key: f"{charges[key].description} · {usd(-key[1])}",
                    )
                    if selected is not None:
                        render_estimate_override(db, charges[selected], overrides.get(selected))


def render_recurring_charges(db: BudgetStore, *, has_history: bool) -> None:
    with st.container(key="recurring_charges"):
        st.html(APP_DIR / "recurring.css")
        st.header("Recurring Charges", anchor="recurring-charges")
        charges = db.list_recurring_charges()
        confirmed = [charge for charge in charges if charge.decision == "confirmed"]
        with st.container(border=True, key="recurring_confirmed"):
            st.metric("Confirmed recurring charges", usd(sum(-charge.amount_cents for charge in confirmed)))
            st.caption("Estimated monthly total across all imported history.")
            if not has_history:
                st.info("No transaction history yet. Import a CSV to look for recurring charges.")
            elif confirmed:
                render_confirmed_ledger(confirmed)
            else:
                st.caption("No confirmed recurring charges yet.")

        render_upcoming_bills(db, confirmed)
        if not has_history:
            return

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
    render_workspace_navigation()
    overview = st.container(key="overview")
    goals = st.container(key="goals")
    try:
        accounts = {account.financial_account_id: account for account in db.list_accounts()}
        with st.container(key="transactions"):
            st.html(APP_DIR / "transactions.css")
            transaction_header = st.container(key="transactions_heading")
            with st.container(key="transactions_body"):
                ledger = st.container()
                render_accounts(db, accounts)
                render_import_panel(db, accounts, public_demo=public_demo)
                render_import_history(db)

        render_receipt_matching(db, mode=mode)
        # Process imports and undo before registering the month and ledger widgets.
        months = db.list_months()
        today = workspace_today()
        with overview:
            selected_month, transactions = render_overview(
                db, demo_data or public_demo, accounts, months, today, personal=personal,
            )
        ledger_month = selected_month if months else None
        with transaction_header:
            query, category, account_filter, all_months = render_transaction_toolbar(ledger_month, accounts)
        with ledger:
            render_ledger(db, ledger_month, transactions, query, category, account_filter, all_months)
            if months:
                account_rows = [
                    row for row in transactions if account_filter in (None, row["financial_account_id"])
                ]
                if account_rows:
                    render_transaction_details(db, selected_month, account_rows, personal=personal)
                if len(accounts) > 1:
                    render_transfers(db, selected_month)
            render_category_rules(db)
        with goals:
            render_goals(db, selected_month, today)
        render_recurring_charges(db, has_history=bool(months))
        render_workspace_jumps()
    except BudgetStorageError as exc:
        st.error(str(exc))
    except sqlite3.Error as exc:
        st.error(f"Could not read the local budget: {exc}")


if __name__ == "__main__":
    main()
