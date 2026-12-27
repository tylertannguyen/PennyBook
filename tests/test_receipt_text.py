from datetime import date

import pytest

from budget.receipt_text import ParsedReceipt, parse_receipt_text


def test_parses_clear_merchant_date_and_total():
    text = """
    MARKET
    SYNTHETIC DEMO RECEIPT
    Date            2026-12-05
    Produce         23.45
    Pantry          34.72
    Dairy           28.30
    Sales tax        6.00
    TOTAL USD       $92.47
    """
    assert parse_receipt_text(text) == ParsedReceipt("MARKET", date(2026, 12, 5), 9247)


def test_amount_due_wins_over_subtotal_tax_tender_and_change():
    text = """
    Sales receipt
    Corner Market
    123 Oak Street
    Dec 19, 2026 14:32
    SUBTOTAL       1,000.00
    TOTAL TAX         20.50
    AMOUNT DUE
    $1,020.50
    Cash tendered 1,100.00
    CHANGE           79.50
    """
    assert parse_receipt_text(text) == ParsedReceipt("Corner Market", date(2026, 12, 19), 102050)


def test_subtotal_and_tax_alone_do_not_supply_a_total():
    parsed = parse_receipt_text("Market\nDate: 2026-12-05\nSubtotal $10.00\nTax $0.60\nCash $20.00\nChange $9.40")
    assert parsed == ParsedReceipt("Market", date(2026, 12, 5), None)


@pytest.mark.parametrize(
    "text",
    ["TOTAL $11.00\nAMOUNT DUE $12.00", "TOTAL $11.00 $12.00", "TOTAL\n$11.00\n$12.00", "TOTAL $0.00"],
)
def test_ambiguous_or_zero_totals_are_blank(text):
    assert parse_receipt_text(text).total_cents is None


def test_repeated_labels_with_the_same_amount_agree():
    assert parse_receipt_text("GRAND TOTAL $11.00\nAMOUNT DUE USD 11.00").total_cents == 1100


@pytest.mark.parametrize("value", ["04/05/2026", "2026-04-05\nDate: 2026-04-06", "06/30/26"])
def test_ambiguous_dates_are_blank(value):
    parsed = parse_receipt_text(f"Market\nDate: {value}\nTotal: $11.00")
    assert parsed.purchase_date is None
    assert parsed.total_cents == 1100


@pytest.mark.parametrize("value", ["30/12/2026", "12/30/2026", "2026/12/30", "30 December 2026"])
def test_unambiguous_dates_survive_expiry_dates(value):
    parsed = parse_receipt_text(f"Market\n{value}\nCoupon expires 2027-01-22\nTotal: $11.00")
    assert parsed.purchase_date == date(2026, 12, 30)


def test_missing_fields_stay_blank():
    assert parse_receipt_text("TAX INVOICE\nReceipt #462\nTax $1.05\nChange $2.00") == ParsedReceipt()
    assert parse_receipt_text("\n  \n") == ParsedReceipt()


def test_generic_receipt_headings_and_total_labels_are_not_merchant_names():
    assert parse_receipt_text("Thank you for shopping\nGrand total\n$15.00") == ParsedReceipt(total_cents=1500)


def test_conflicting_merchant_labels_are_blank():
    parsed = parse_receipt_text("Merchant: Market\nMerchant: Bakery\nTOTAL $11.00")
    assert parsed.merchant is None
    assert parsed.total_cents == 1100
