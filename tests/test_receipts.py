from datetime import date
from io import BytesIO

import pytest
from PIL import Image

from budget.database import BudgetDatabase
from budget.receipts import ReceiptFields, validate_receipt_image


def receipt_image(format="PNG"):
    output = BytesIO()
    Image.new("RGB", (20, 32), "white").save(output, format=format)
    return output.getvalue()


@pytest.fixture
def db(tmp_path):
    database = BudgetDatabase(tmp_path / "budget.sqlite3")
    database.import_csv(
        b"transaction_id,date,description,amount\n"
        b"earlier,2026-12-27,Outside date window,-92.47\n"
        b"market,2026-12-28,Market groceries,-92.47\n"
        b"other,2027-01-03,Other grocery store,-92.47\n"
        b"later,2027-01-04,Outside date window,-92.47\n"
        b"refund,2026-12-31,Refund,92.47\n"
        b"different,2026-12-31,Different total,-92.48\n"
    )
    return database


def test_receipt_candidates_include_distinct_same_amount_expenses_across_months(db):
    fields = ReceiptFields.from_inputs("Market", date(2026, 12, 31), "92.47")
    assert [(row["transaction_id"], row["amount_cents"]) for row in db.receipt_candidates(fields)] == [
        ("market", -9247), ("other", -9247),
    ]


@pytest.mark.parametrize("purchase_date, total", [(date(2026, 12, 31), "92.46"), (date(2026, 12, 15), "92.47")])
def test_receipt_matching_returns_no_candidates_for_wrong_total_or_date(db, purchase_date, total):
    fields = ReceiptFields.from_inputs("Market", purchase_date, total)
    assert db.receipt_candidates(fields) == []


def test_receipts_persist_and_removing_one_preserves_the_expense_and_other_image(db):
    fields = ReceiptFields.from_inputs(" Market ", date(2026, 12, 31), "92.47")
    png, jpg = receipt_image(), receipt_image("JPEG")
    transaction_before = db.list_transactions("2026-12")
    summary_before = db.monthly_summary("2026-12")

    assert db.attach_receipt("market", fields, png)
    assert db.attach_receipt("market", fields, jpg)
    assert not db.attach_receipt("market", fields, png)
    reopened = BudgetDatabase(db.path)
    attachments = reopened.list_receipts("market")
    assert len(attachments) == 2
    assert {item.image for item in attachments} == {png, jpg}
    assert {(item.merchant, item.purchase_date) for item in attachments} == {("Market", "2026-12-31")}
    assert reopened.list_receipts("other") == []

    image_hash = next(item.image_hash for item in attachments if item.image == png)
    reopened.remove_receipt("other", image_hash)
    assert len(reopened.list_receipts("market")) == 2
    reopened.remove_receipt("market", image_hash)
    assert [item.image for item in BudgetDatabase(db.path).list_receipts("market")] == [jpg]
    assert reopened.list_transactions("2026-12") == transaction_before
    assert reopened.monthly_summary("2026-12") == summary_before


@pytest.mark.parametrize("transaction_id", ["missing", "refund", "different", "later"])
def test_attachment_rechecks_expense_amount_and_date(db, transaction_id):
    fields = ReceiptFields.from_inputs("Market", date(2026, 12, 31), "92.47")
    with pytest.raises(ValueError, match="no longer matches"):
        db.attach_receipt(transaction_id, fields, receipt_image())
    assert db.list_receipts(transaction_id) == []


@pytest.mark.parametrize("total", ["0", "-92.47", "92.471"])
def test_receipt_total_requires_a_positive_usd_amount_with_at_most_two_decimals(total):
    with pytest.raises(ValueError):
        ReceiptFields.from_inputs("Market", date(2026, 12, 31), total)


@pytest.mark.parametrize("data", [b"not a receipt", receipt_image("GIF"), receipt_image("JPEG")[:50]])
def test_receipt_upload_rejects_unsupported_or_damaged_images(data):
    with pytest.raises(ValueError, match="JPG or PNG"):
        validate_receipt_image(data)
