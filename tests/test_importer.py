from dataclasses import replace
from decimal import localcontext
from hashlib import sha256

import pytest

from budget.importer import CsvMapping, ImportValidationError, amount_to_cents, parse_csv, read_csv_columns


HEADER = b"transaction_id,date,description,amount\n"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0", 0),
        ("-0.00", 0),
        ("1", 100),
        ("+1.2", 120),
        ("0.29", 29),
        ("-12.34", -1234),
        ("001.01", 101),
        ("92233720368547758.07", 9223372036854775807),
        ("-92233720368547758.08", -9223372036854775808),
    ],
)
def test_exact_cents(value, expected):
    assert amount_to_cents(value) == expected


def test_decimal_context_cannot_round_cents():
    with localcontext() as context:
        context.prec = 2
        assert amount_to_cents("12345678901234567.89") == 1234567890123456789


@pytest.mark.parametrize(
    "value",
    [
        "", " ", "1.001", "1.000", "1.", ".50", "1e2", "NaN", "Infinity",
        "-Infinity", "$1.00", "1,000.00", "--1", "1 0", " 1.00", "1.00 ",
        "١.٠٠", "92233720368547758.08", "-92233720368547758.09",
        "999999999999999999999999999999999999999999999999999999",
    ],
)
def test_rejects_invalid_amounts(value):
    with pytest.raises(ValueError, match="amount"):
        amount_to_cents(value)


def test_parses_bom_reordered_header_and_preserves_original_text():
    rows = parse_csv(
        "\ufeffamount,description,date,transaction_id\n"
        '-0.29," Cafe, coffee ",2024-02-29, id-1 \n'.encode("utf-8")
    )
    assert len(rows) == 1
    assert rows[0].transaction_id == " id-1 "
    assert rows[0].date == "2024-02-29"
    assert rows[0].description == " Cafe, coffee "
    assert rows[0].amount_cents == -29
    assert rows[0].row_number == 2


def test_collects_all_row_errors_instead_of_returning_valid_rows():
    data = HEADER + (
        "ok,2026-01-01,Valid,-12.34\n"
        " ,2026-02-30, ,1.234\n"
        "bad,2026-01-01,Other,NaN\n"
    ).encode()
    with pytest.raises(ImportValidationError) as caught:
        parse_csv(data)
    issues = caught.value.issues
    assert [issue.row_number for issue in issues] == [3, 3, 3, 3, 4]
    assert "transaction_id" in str(caught.value)
    assert "description" in str(caught.value)
    assert "date" in str(caught.value)
    assert "amount" in str(caught.value)


@pytest.mark.parametrize(
    "value",
    ["2026-1-01", "2026-01-1", "20260101", "2026-01-01T00:00:00", "0000-01-01",
     "2026-02-29", "2026-13-01", " 2026-01-01", "2026-01-01 "],
)
def test_strict_valid_calendar_dates(value):
    with pytest.raises(ImportValidationError, match="YYYY-MM-DD"):
        parse_csv(HEADER + f"id,{value},Description,-1.00\n".encode())


@pytest.mark.parametrize(
    "header",
    [
        b"transaction_id,date,description\n",
        b"transaction_id,date,description,amount,category\n",
        b"transaction_id,date,amount,amount\n",
        b"transaction_id,date,description,Amount\n",
        b"transaction_id, date,description,amount\n",
    ],
)
def test_requires_exact_unique_columns(header):
    with pytest.raises(ImportValidationError, match="header") as caught:
        parse_csv(header + b"id,2026-01-01,Description,1.00\n")
    assert caught.value.issues[0].row_number == 1


@pytest.mark.parametrize("data", [b"", HEADER])
def test_rejects_files_without_transactions(data):
    with pytest.raises(ImportValidationError):
        parse_csv(data)


def test_rejects_non_utf8():
    with pytest.raises(ImportValidationError, match="UTF-8") as caught:
        parse_csv(HEADER + b"id,2026-01-01,caf\xe9,1\n")
    assert caught.value.issues[0].row_number == 1


@pytest.mark.parametrize(
    "record",
    [b"id,2026-01-01,Description\n", b"id,2026-01-01,Description,1,extra\n", b"\n"],
)
def test_rejects_ragged_and_blank_rows(record):
    with pytest.raises(ImportValidationError, match="expected 4 fields") as caught:
        parse_csv(HEADER + record)
    assert caught.value.issues[0].row_number == 2


def test_quoted_multiline_descriptions_use_record_start_line():
    rows = parse_csv(HEADER + b'id1,2026-01-01,"Line one\nLine two",-1\nid2,2026-01-02,Other,2\n')
    assert rows[0].description == "Line one\nLine two"
    assert [row.row_number for row in rows] == [2, 4]


def test_malformed_csv_rejects_whole_file_at_record_start():
    with pytest.raises(ImportValidationError, match="invalid CSV") as caught:
        parse_csv(HEADER + b'ok,2026-01-01,Valid,1\nbad,2026-01-01,"unclosed,1\n')
    assert caught.value.issues[0].row_number == 3


def test_duplicates_are_kept_for_database_conflict_detection():
    rows = parse_csv(HEADER + b"id,2026-01-01,Description,-1\nid,2026-01-01,Description,-1.00\n")
    assert len(rows) == 2
    assert rows[0].amount_cents == rows[1].amount_cents


def test_mapped_columns_keep_explicit_id_and_apply_date_and_sign_options():
    data = (
        b"Memo,Net Change,Booked,Reference,Note\n"
        b'" Cafe, downtown ",10.29,03/02/2026, ref-1 ,ignore\n'
    )
    assert read_csv_columns(data) == ["Memo", "Net Change", "Booked", "Reference", "Note"]
    mapping = CsvMapping("Booked", "Memo", "Net Change", "Reference", "DD/MM/YYYY", reverse_signs=True)
    transaction, = parse_csv(data, mapping)
    assert transaction.transaction_id == " ref-1 "
    assert transaction.date == "2026-02-03"
    assert transaction.description == " Cafe, downtown "
    assert transaction.amount_cents == -1029
    assert parse_csv(data, replace(mapping, date_format="MM/DD/YYYY"))[0].date == "2026-03-02"


def test_idless_rows_use_file_bytes_and_physical_line_numbers():
    data = b'Booked,Memo,Net Change\n2026/03/02,"Cafe\ndowntown",-10.00\n2026/03/02,Other,-3.00\n'
    mapping = CsvMapping("Booked", "Memo", "Net Change", date_format="YYYY/MM/DD")
    rows = parse_csv(data, mapping)
    assert rows == parse_csv(data, mapping)
    fingerprint = sha256(data).hexdigest()
    assert [(row.row_number, row.transaction_id) for row in rows] == [
        (2, f"pennybook-file:{fingerprint}:2"),
        (4, f"pennybook-file:{fingerprint}:4"),
    ]
    assert parse_csv(data.replace(b"Other", b"Different"), mapping)[0].transaction_id != rows[0].transaction_id


@pytest.mark.parametrize(
    "mapping",
    [
        CsvMapping("Booked", "Booked", "Net Change"),
        CsvMapping("Missing", "Memo", "Net Change"),
        CsvMapping("Booked", "Memo", "Net Change", date_format="auto"),
    ],
)
def test_invalid_mappings_are_reported_at_header(mapping):
    with pytest.raises(ImportValidationError) as caught:
        parse_csv(b"Booked,Memo,Net Change\n2026-03-02,Cafe,-10\n", mapping)
    assert caught.value.issues[0].row_number == 1


def test_invalid_mapped_rows_include_row_numbers_for_date_amount_and_id():
    data = b"Booked,Memo,Net Change,Ref\n02/30/2026,Cafe,1.001, \n"
    mapping = CsvMapping("Booked", "Memo", "Net Change", "Ref", "MM/DD/YYYY", reverse_signs=True)
    with pytest.raises(ImportValidationError) as caught:
        parse_csv(data, mapping)
    assert [issue.row_number for issue in caught.value.issues] == [2, 2, 2]
    assert "MM/DD/YYYY" in str(caught.value)
    assert "transaction_id must not be blank" in str(caught.value)
    assert "two decimal places" in str(caught.value)


def test_sign_reversal_checks_range_after_reversal_in_exact_cents():
    assert amount_to_cents("92233720368547758.08", reverse_sign=True) == -(2 ** 63)
    with pytest.raises(ValueError, match="range"):
        amount_to_cents("-92233720368547758.08", reverse_sign=True)
