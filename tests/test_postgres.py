"""Opt-in integration tests against a disposable, migrated PostgreSQL database."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import os
from pathlib import Path
import re
from uuid import uuid4

import psycopg
import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from budget.database import DEFAULT_ACCOUNT_ID, BudgetStorageError, ImportUndoBlockedError, TransactionRef
from budget.postgres import PostgresBudgetDatabase
from budget.receipts import ReceiptFields
from test_app import button, import_bytes, metric_values, receipt_upload, set_receipt_fields


APP_DIR = Path(__file__).resolve().parents[1]
SAMPLE = (APP_DIR / "sample_data" / "portfolio_demo.csv").read_bytes()
IMAGE = (APP_DIR / "sample_data" / "market_receipt.png").read_bytes()
MONTH = "2026-12"
ISSUER = "https://pennybook-test.example"


@pytest.fixture
def postgres_url():
    url = os.environ.get("PENNYBOOK_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set PENNYBOOK_TEST_POSTGRES_URL for the disposable PostgreSQL integration tests.")
    return url


def workspace(url, subject, issuer=ISSUER):
    return PostgresBudgetDatabase(url, issuer=issuer, subject=subject)


def test_known_ids_and_matching_keys_stay_in_their_workspace(postgres_url):
    subject = uuid4().hex
    first = workspace(postgres_url, subject)
    second = workspace(postgres_url, f"{subject}-second")
    assert workspace(postgres_url, subject, issuer="https://another-issuer.example").list_months() == []
    assert first.list_months() == second.list_months() == []

    first.import_csv(SAMPLE, filename="first.csv")
    first.update_categories({"dec-003": "Groceries"})
    first.set_budget_limit(MONTH, "Groceries", "100")
    first.set_recurring_decision("cloud music", -1299, "confirmed")
    receipt = ReceiptFields.from_inputs("Market", date(2026, 12, 5), "92.47")
    assert first.attach_receipt("dec-003", receipt, IMAGE)
    with pytest.raises(ValueError, match="Unknown transaction ID"):
        second.update_categories({"dec-003": "Dining"})
    original_batch, = first.list_import_batches()
    original_summary = first.monthly_summary(MONTH)
    digest = first.list_receipts("dec-003")[0].image_hash
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", original_batch.imported_at)

    incoming = SAMPLE.replace(b'"Market, weekly groceries",-92.47', b'Bluebird Cafe,-17.00')
    incoming = incoming.replace(b"dec-004,", b"dec-second-only,")
    assert incoming != SAMPLE
    assert all(row.status == "new" for row in second.preview_csv(incoming))
    assert second.import_csv(incoming, filename="second.csv").added == 19
    assert second.import_csv(incoming).skipped == 19
    for current, foreign_id in ((first, "dec-second-only"), (second, "dec-004")):
        assert all(row["transaction_id"] != foreign_id for row in current.list_transactions(MONTH))
        with pytest.raises(ValueError, match="Unknown transaction ID"):
            current.update_categories({foreign_id: "Dining"})
    assert second.list_receipts("dec-003") == []
    assert second.receipt_candidates(receipt) == []
    with pytest.raises(ValueError, match="no longer matches"):
        second.attach_receipt("dec-003", receipt, IMAGE)
    second.remove_receipt("dec-003", digest)
    second.set_budget_limit(MONTH, "Groceries", "45")
    second.set_recurring_decision("cloud music", -1299, "dismissed")
    second.update_categories({"dec-003": "Dining"})
    assert second.spending_by_category(MONTH)["Dining"] == 1700
    assert second.list_budget_limits(MONTH) == {"Groceries": 4500}
    assert second.confirmed_recurring_total() == 0

    visible_batches = second.list_import_batches()
    assert all(batch.filename != original_batch.filename for batch in visible_batches)
    with pytest.raises(ValueError, match="latest import changed"):
        second.undo_import(original_batch.batch_id, expected_count=19)
    own_undo = second.preview_import_undo()
    assert own_undo is not None and not own_undo.protected_transactions
    with pytest.raises(ValueError, match="latest import changed"):
        first.undo_import(own_undo.batch.batch_id, expected_count=19)
    assert second.undo_import(own_undo.batch.batch_id, expected_count=19) == 19

    reopened = workspace(postgres_url, subject)
    assert reopened.monthly_summary(MONTH) == original_summary
    assert reopened.spending_by_category(MONTH)["Groceries"] == 9247
    assert reopened.list_budget_limits(MONTH) == {"Groceries": 10000}
    assert reopened.confirmed_recurring_total() == 1299
    assert reopened.list_receipts("dec-003")[0].image == IMAGE
    assert reopened.list_import_batches() == [original_batch]
    with pytest.raises(ImportUndoBlockedError):
        reopened.undo_import(original_batch.batch_id, expected_count=19)

    second.remove_budget_limit(MONTH, "Groceries")
    assert second.list_months() == []
    assert second.list_budget_limits(MONTH) == {}
    assert reopened.list_budget_limits(MONTH) == {"Groceries": 10000}
    assert workspace(postgres_url, subject, issuer="https://another-issuer.example").list_months() == []


def test_postgres_policies_block_unscoped_access_and_explicit_foreign_account_ids(postgres_url):
    first = workspace(postgres_url, uuid4().hex)
    second = workspace(postgres_url, uuid4().hex)
    first.import_csv(SAMPLE)
    first.set_budget_limit(MONTH, "Groceries", "100")
    with first._session() as connection:
        foreign_id = connection.execute("SELECT current_account_id() AS account_id").fetchone()["account_id"]

    with psycopg.connect(postgres_url) as connection:
        assert connection.execute("SELECT count(*) FROM pennybook.accounts").fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM pennybook.transactions").fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM pennybook.import_batches").fetchone() == (0,)

    with second._session(write=True) as connection:
        changed = connection.execute(
            "UPDATE transactions SET category = 'Dining' WHERE account_id = ? AND transaction_id = ?",
            (foreign_id, "dec-003"),
        )
        assert changed.rowcount == 0
        removed = connection.execute("DELETE FROM import_batches WHERE account_id = ?", (foreign_id,))
        assert removed.rowcount == 0
    with pytest.raises(BudgetStorageError, match="temporarily unavailable"):
        with second._session(write=True) as connection:
            connection.execute(
                "INSERT INTO category_budgets (account_id, month, category, limit_cents) VALUES (?, ?, ?, ?)",
                (foreign_id, MONTH, "Travel", 1000),
            )
    assert first.list_budget_limits(MONTH) == {"Groceries": 10000}
    assert second.list_budget_limits(MONTH) == {}


def test_concurrent_first_sign_in_and_duplicate_import_share_one_workspace(postgres_url):
    subject = uuid4().hex

    def sign_in_and_import():
        db = workspace(postgres_url, subject)
        return db.import_csv(SAMPLE).added

    with ThreadPoolExecutor(max_workers=2) as pool:
        added = list(pool.map(lambda _: sign_in_and_import(), range(2)))

    assert sorted(added) == [0, 19]
    assert len(workspace(postgres_url, subject).list_import_batches()) == 2


def hosted_page(url=None, *, test_emails=None):
    ui = AppTest.from_file(str(APP_DIR / "streamlit_app.py"), default_timeout=20)
    if url is not None:
        ui.secrets["pennybook"] = {"database_url": url}
        if test_emails is not None:
            ui.secrets["pennybook"]["test_user_emails"] = test_emails
        ui.secrets["auth"] = {
            "redirect_uri": "http://localhost:8501/oauth2callback",
            "cookie_secret": "unused-synthetic-cookie-secret-for-tests",
            "google": {
                "client_id": "test-client",
                "client_secret": "unused",
                "server_metadata_url": f"{ISSUER}/.well-known/openid-configuration",
            },
        }
    return ui.run()


def test_hosted_oidc_client_dependencies_are_installed():
    # AppTest stubs redirects, so also load the client Streamlit uses for the real login.
    from authlib.integrations.starlette_client import OAuth

    assert isinstance(OAuth(), OAuth)


def test_hosted_landing_refuses_missing_verified_claims(monkeypatch):
    monkeypatch.setattr(st, "user", {"is_logged_in": True, "email": "pennybook@example.test", "sub": "test"})
    ui = hosted_page()
    assert not ui.exception
    assert button(ui, "Sign out")
    assert any("verified issuer and subject" in error.value for error in ui.error)
    assert not metric_values(ui)


@pytest.mark.parametrize(
    ("email", "verified", "test_emails", "allowed"),
    [
        ("tester-a@example.test", True, [" Tester-A@example.test "], True),
        ("someone-else@example.test", True, ["tester-a@example.test"], False),
        ("tester-a@example.test", False, ["tester-a@example.test"], False),
        ("tester-a@example.test", True, [], False),
        ("tester-a@example.test", True, "tester-a@example.test", False),
    ],
)
def test_staging_test_user_access_precedes_workspace_creation(monkeypatch, email, verified, test_emails, allowed):
    monkeypatch.setattr(st, "user", {
        "is_logged_in": True, "iss": ISSUER, "sub": "test-subject",
        "email": email, "email_verified": verified,
    })
    connections = []

    def connect(url, *, issuer, subject):
        connections.append((issuer, subject))
        raise BudgetStorageError("Storage reached.")

    monkeypatch.setattr("budget.postgres.PostgresBudgetDatabase", connect)
    ui = hosted_page("unused-test-url", test_emails=test_emails)
    assert not ui.exception
    assert connections == ([(ISSUER, "test-subject")] if allowed else [])
    expected = "Storage reached." if allowed else "approved Google test users"
    assert any(expected in error.value for error in ui.error)


def test_hosted_first_and_returning_sign_in_sign_out_and_private_receipt(postgres_url, monkeypatch, tmp_path):
    sentinel = tmp_path / "personal-local.sqlite3"
    monkeypatch.setenv("BUDGET_DB_PATH", str(sentinel))
    subject = uuid4().hex
    identity = {}
    login_calls = []
    monkeypatch.setattr(st, "user", identity)
    monkeypatch.setattr(st, "login", login_calls.append)
    monkeypatch.setattr(st, "logout", identity.clear)
    ui = hosted_page(postgres_url)
    assert not ui.exception
    assert not metric_values(ui)
    button(ui, "Continue with Google").click().run()
    assert login_calls == ["google"]

    identity.update(is_logged_in=True, iss=ISSUER, sub=subject, email="first@example.test")
    ui.run()
    assert not ui.exception
    panels = [element.proto.body for element in ui.get("html")]
    assert button(ui, "Import a bank statement")
    assert any("Skip setup" in panel for panel in panels)
    assert any(item.value == "first@example.test" for item in ui.sidebar.text)
    assert not metric_values(ui)

    import_bytes(ui, SAMPLE, filename="private-synthetic.csv")
    baseline = metric_values(ui)
    assert baseline["Spending"] == "$1,551.65"
    with receipt_upload():
        ui.run()
        set_receipt_fields(ui, "92.47")
        previews = [*ui.get("image"), *ui.get("imgs")]
        assert any(img.url.startswith("data:image/png;base64,") for item in previews for img in item.proto.imgs)
        assert not any(item.label == "Extract receipt details" for item in ui.button)

    receipt = ReceiptFields.from_inputs("Market", date(2026, 12, 5), "92.47")
    assert workspace(postgres_url, subject).attach_receipt("dec-003", receipt, IMAGE)
    button(ui, "Sign out").click().run()
    assert identity == {}
    ui.run()
    assert button(ui, "Continue with Google")
    assert not metric_values(ui)
    assert not any("private-synthetic.csv" in element.proto.body for element in ui.get("html"))

    identity.update(is_logged_in=True, iss=ISSUER, sub=subject, email="updated@example.test")
    returned = hosted_page(postgres_url)
    assert not returned.exception
    assert metric_values(returned) == baseline
    assert any(item.value == "updated@example.test" for item in returned.sidebar.text)
    returned.selectbox(key=f"transaction_detail_{MONTH}").select(TransactionRef(DEFAULT_ACCOUNT_ID, "dec-003")).run()
    images = [*returned.get("image"), *returned.get("imgs")]
    assert any(img.url.startswith("data:image/png;base64,") for item in images for img in item.proto.imgs)
    assert not sentinel.exists()


def test_postgres_category_rules_are_scoped_by_workspace(postgres_url):
    subject = uuid4().hex
    first = workspace(postgres_url, subject)
    second = workspace(postgres_url, f"{subject}-second")
    seed = b"transaction_id,date,description,amount\nseed,2026-12-01,Corner  Market,-7.00\n"
    additional = b"transaction_id,date,description,amount\nnew,2026-12-05, CORNER market ,-4.00\n"

    first.import_csv(seed)
    first.update_categories({"seed": "Groceries"}, remember_rule=True)
    assert second.list_category_rules() == {}
    second.remove_category_rule("corner market")
    assert first.list_category_rules() == {"corner market": "Groceries"}
    assert second.preview_csv(additional)[0].proposed_category == "Uncategorized"

    second.import_csv(seed)
    second.update_categories({"seed": "Shopping"}, remember_rule=True)
    assert first.preview_csv(additional)[0].proposed_category == "Groceries"
    assert second.preview_csv(additional)[0].proposed_category == "Shopping"
    first.import_csv(additional)
    second.import_csv(additional)

    reconnected = workspace(postgres_url, subject)
    assert reconnected.list_category_rules() == {"corner market": "Groceries"}
    assert reconnected.spending_by_category(MONTH) == {"Groceries": 1100}
    reconnected.update_categories({"seed": "Dining"}, remember_rule=True)
    assert reconnected.list_category_rules() == {"corner market": "Dining"}
    assert reconnected.spending_by_category(MONTH) == {"Dining": 700, "Groceries": 400}
    assert second.list_category_rules() == {"corner market": "Shopping"}
    assert second.spending_by_category(MONTH) == {"Shopping": 1100}
    with psycopg.connect(postgres_url) as connection:
        assert connection.execute("SELECT count(*) FROM pennybook.category_rules").fetchone() == (0,)


def test_financial_accounts_and_transfers_are_workspace_scoped(postgres_url):
    subject = uuid4().hex
    first = workspace(postgres_url, subject)
    second = workspace(postgres_url, subject + "-other")
    first_card = first.create_account("Rewards Card", "credit_card").financial_account_id
    second_card = second.create_account("Rewards Card", "credit_card").financial_account_id
    outgoing = TransactionRef(DEFAULT_ACCOUNT_ID, "statement-02")
    first_incoming = TransactionRef(first_card, "statement-03")
    second_incoming = TransactionRef(second_card, "statement-03")

    for db, card in ((first, first_card), (second, second_card)):
        db.import_csv((APP_DIR / "sample_data" / "checking_payments.csv").read_bytes())
        assert db.import_csv(
            (APP_DIR / "sample_data" / "credit_card_purchases.csv").read_bytes(), financial_account_id=card,
        ).added == 3
    with pytest.raises(ValueError, match="destination account"):
        second.import_csv(SAMPLE, financial_account_id=first_card)
    with pytest.raises(ValueError, match="opposite amounts"):
        second.confirm_transfer(outgoing, first_incoming)

    first.confirm_transfer(outgoing, first_incoming)
    assert first.monthly_summary(MONTH).spending_cents == 12500
    report = first.spending_comparison(MONTH, date(2027, 1, 1), financial_account_id=first_card)
    group, = report.categories
    assert (group.current_cents, group.change_cents) == (12500, None)
    assert len(group.current_expenses) == 2
    assert not second.spending_comparison(MONTH, date(2027, 1, 1), financial_account_id=first_card).current_has_transactions
    assert second.monthly_summary(MONTH).spending_cents == 25000
    assert second.transfer_review(MONTH)[1] == []
    second.confirm_transfer(outgoing, second_incoming)
    second.unlink_transfer(outgoing, second_incoming)
    assert second.monthly_summary(MONTH).spending_cents == 25000

    second.confirm_transfer(outgoing, second_incoming)
    preview = second.preview_import_undo()
    assert preview.batch.financial_account_id == second_card
    assert second.undo_import(preview.batch.batch_id, expected_count=3) == 3
    assert not second.transfer_review(MONTH)[1]
    assert second.monthly_summary(MONTH).spending_cents == 12500
    assert len(second.list_transactions(MONTH)) == 2
    assert workspace(postgres_url, subject).transfer_review(MONTH)[1]
    assert first.monthly_summary(MONTH).spending_cents == 12500
    assert len(first.list_transactions(MONTH)) == 5
    with psycopg.connect(postgres_url) as connection:
        assert connection.execute("SELECT count(*) FROM pennybook.financial_accounts").fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM pennybook.transfer_pairs").fetchone() == (0,)


def test_bill_settings_and_estimate_overrides_are_workspace_scoped(postgres_url):
    first = workspace(postgres_url, uuid4().hex)
    second = workspace(postgres_url, uuid4().hex)
    each = (APP_DIR / "sample_data" / "recurring_transactions.csv").read_bytes()
    charges = []
    for db in (first, second):
        db.import_csv(each)
        db.set_recurring_decision("cloud music", -1299, "confirmed")
        charges.append(db.list_recurring_charges()[0])

    bill_id = first.save_manual_bill("Internet", "58.21", date(2027, 1, 12), "monthly")
    first.save_bill_override(charges[0], due_date=date(2027, 1, 6), amount_usd="11.24")
    assert second.bill_settings() == ([], {})
    with pytest.raises(ValueError, match="no longer exists"):
        second.save_manual_bill("Changed", "1.00", date(2027, 1, 13), "one-time", bill_id=bill_id)
    with pytest.raises(ValueError, match="no longer exists"):
        second.remove_manual_bill(bill_id)

    second.save_manual_bill("Internet", "60.18", date(2027, 1, 14), "one-time")
    second.save_bill_override(charges[1], amount_usd="16.29")
    first_manual, first_estimates = first.bill_settings()
    second_manual, second_estimates = second.bill_settings()
    assert first_manual[0].bill_id == bill_id and first_manual[0].amount_cents == 5821
    assert second_manual[0].amount_cents == 6018
    assert first_estimates["cloud music", -1299].amount_cents == 1124
    assert second_estimates["cloud music", -1299].amount_cents == 1629
    second.save_bill_override(charges[1])
    assert second.bill_settings()[1] == {}
    assert first.bill_settings()[1] == first_estimates
    with psycopg.connect(postgres_url) as connection:
        assert connection.execute("SELECT count(*) FROM pennybook.manual_bills").fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM pennybook.bill_overrides").fetchone() == (0,)


def test_monthly_plans_goals_and_contributions_are_workspace_scoped(postgres_url):
    first_subject, second_subject = uuid4().hex, uuid4().hex
    first = workspace(postgres_url, first_subject)
    second = workspace(postgres_url, second_subject)
    trip = first.save_savings_goal("Trip", "1200", date(2027, 6, 1))
    first.save_monthly_plan(MONTH, "2200", "1900")
    allocation = first.save_plan_allocation(MONTH, "Trip fund", "savings", "100", goal_id=trip)
    contribution = first.save_goal_contribution(trip, date(2026, 12, 20), "60")
    assert not second.list_planning_months()
    assert not second.list_savings_goals()
    assert second.monthly_plan(MONTH).earmarked_cents == 0

    with pytest.raises(ValueError, match="no longer exists"):
        second.save_plan_allocation(MONTH, "Invalid link", "savings", "100", goal_id=trip)
    with pytest.raises(ValueError, match="no longer exists"):
        second.save_savings_goal("Changed", "2.00", goal_id=trip)
    with pytest.raises(ValueError, match="no longer exists"):
        second.save_goal_contribution(trip, date(2026, 12, 23), "50")
    with pytest.raises(ValueError, match="no longer exists"):
        second.remove_goal_contribution(trip, contribution)
    with pytest.raises(ValueError, match="no longer exists"):
        second.remove_plan_allocation(MONTH, allocation)
    assert not second.list_planning_months()

    other_trip = second.save_savings_goal("Trip", "800")
    second.save_monthly_plan(MONTH, "500", "450")
    second.save_plan_allocation(MONTH, "Trip fund", "investing", "50", goal_id=other_trip)
    second.save_goal_contribution(other_trip, date(2026, 12, 20), "15")
    assert second.monthly_plan(MONTH).left_cents == 0
    assert second.list_savings_goals()[0].saved_cents == 1500

    reopened = workspace(postgres_url, first_subject)
    assert reopened.monthly_plan(MONTH).left_cents == 20000
    assert reopened.list_savings_goals()[0].saved_cents == 6000
    assert reopened.monthly_summary(MONTH).spending_cents == 0
    assert reopened.list_transactions(MONTH) == []

    with psycopg.connect(postgres_url) as connection:
        counts = connection.execute(
            """
            SELECT (SELECT count(*) FROM pennybook.monthly_plans),
                   (SELECT count(*) FROM pennybook.savings_goals),
                   (SELECT count(*) FROM pennybook.plan_allocations),
                   (SELECT count(*) FROM pennybook.goal_contributions)
            """
        ).fetchone()
        assert counts == (0, 0, 0, 0)
        connection.execute(
            "SELECT set_config('pennybook.oidc_issuer', %s, true), set_config('pennybook.oidc_subject', %s, true)",
            (ISSUER, second_subject),
        )
        with pytest.raises(psycopg.errors.ForeignKeyViolation), connection.transaction():
            connection.execute(
                """
                INSERT INTO pennybook.goal_contributions (contribution_id, goal_id, contribution_date, amount_cents)
                VALUES (%s, %s, '2026-12-20', 1500)
                """,
                (uuid4().hex, trip),
            )
