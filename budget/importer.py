"""Validate an entire CSV before returning transactions for storage.

Row numbers refer to the physical line where a CSV record starts, including
the header as row 1. IDs and descriptions are preserved exactly as supplied.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, localcontext
from hashlib import sha256
import io
import re


REQUIRED_COLUMNS = ("transaction_id", "date", "description", "amount")
DATE_FORMATS = {
    "YYYY-MM-DD": "%Y-%m-%d",
    "MM/DD/YYYY": "%m/%d/%Y",
    "DD/MM/YYYY": "%d/%m/%Y",
    "YYYY/MM/DD": "%Y/%m/%d",
}
_AMOUNT_PATTERN = re.compile(r"[+-]?[0-9]+(?:\.[0-9]{1,2})?")
_DATE_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_MIN_AMOUNT = Decimal("-92233720368547758.08")
_MAX_AMOUNT = Decimal("92233720368547758.07")
_FILE_ID_PREFIX = "pennybook-file:"


@dataclass(frozen=True)
class CsvMapping:
    date: str
    description: str
    amount: str
    transaction_id: str | None = None
    date_format: str = "YYYY-MM-DD"
    reverse_signs: bool = False


@dataclass(frozen=True)
class Transaction:
    transaction_id: str
    date: str
    description: str
    amount_cents: int
    row_number: int


@dataclass(frozen=True)
class ValidationIssue:
    row_number: int
    message: str


class ImportValidationError(ValueError):
    """All validation problems found before an import could be saved."""

    def __init__(self, issues: list[ValidationIssue]) -> None:
        self.issues = issues
        super().__init__(
            "; ".join(f"Row {issue.row_number}: {issue.message}" for issue in issues)
        )


def amount_to_cents(value: str, *, reverse_sign: bool = False) -> int:
    """Parse ordinary signed decimal USD without ever passing through float."""
    if not isinstance(value, str) or _AMOUNT_PATTERN.fullmatch(value) is None:
        raise ValueError(
            "amount must be a signed decimal USD amount with at most two "
            "decimal places (for example -12.34 or 100.00)"
        )

    amount = Decimal(value)
    if reverse_sign:
        amount = amount.copy_negate()
    if amount < _MIN_AMOUNT or amount > _MAX_AMOUNT:
        raise ValueError("amount exceeds SQLite's signed 64-bit cents range")

    # Decimal construction and comparison are exact. Use our own precision so
    # caller context settings can never round multiplication by 100.
    with localcontext() as context:
        context.prec = max(28, len(amount.as_tuple().digits) + 2)
        return int(amount * 100)


def _csv_reader(data: bytes):
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ImportValidationError(
            [ValidationIssue(1, "file must use UTF-8 encoding")]
        ) from error

    return csv.reader(io.StringIO(text, newline=""), strict=True)


def _read_header(reader) -> list[str]:
    try:
        header = next(reader)
    except StopIteration as error:
        raise ImportValidationError(
            [ValidationIssue(1, "CSV is empty; a header and transactions are required")]
        ) from error
    except csv.Error as error:
        raise ImportValidationError(
            [ValidationIssue(1, f"invalid CSV: {error}")]
        ) from error

    if not header or any(not column.strip() for column in header) or len(header) != len(set(header)):
        raise ImportValidationError(
            [ValidationIssue(1, "CSV header names must be nonblank and unique")]
        )
    return header


def read_csv_columns(data: bytes) -> list[str]:
    """Return the upload's column names for the mapping controls."""
    return _read_header(_csv_reader(data))


def _validate_mapping(mapping: CsvMapping, header: list[str]) -> None:
    columns = [mapping.date, mapping.description, mapping.amount]
    if mapping.transaction_id is not None:
        columns.append(mapping.transaction_id)
    if any(column not in header for column in columns) or len(set(columns)) != len(columns):
        raise ImportValidationError([ValidationIssue(1, "Map each field to a different CSV column")])
    if mapping.date_format not in DATE_FORMATS:
        raise ImportValidationError([ValidationIssue(1, "Select a supported date format")])


def _parse_date(value: str, date_format: str) -> str:
    if date_format == "YYYY-MM-DD":
        if _DATE_PATTERN.fullmatch(value) is None:
            raise ValueError
        return date.fromisoformat(value).isoformat()
    return datetime.strptime(value, DATE_FORMATS[date_format]).date().isoformat()


def parse_csv(data: bytes, mapping: CsvMapping | None = None) -> list[Transaction]:
    """Return validated rows, using the original four-column format by default."""
    reader = _csv_reader(data)
    header = _read_header(reader)
    if mapping is None:
        if set(header) != set(REQUIRED_COLUMNS):
            raise ImportValidationError(
                [ValidationIssue(1, "header must contain exactly: " + ",".join(REQUIRED_COLUMNS))]
            )
        mapping = CsvMapping("date", "description", "amount", "transaction_id")
    _validate_mapping(mapping, header)
    file_hash = sha256(data).hexdigest() if mapping.transaction_id is None else None

    issues: list[ValidationIssue] = []
    transactions: list[Transaction] = []
    row_count = 0
    while True:
        row_number = reader.line_num + 1
        try:
            row = next(reader)
        except StopIteration:
            break
        except csv.Error as error:
            issues.append(ValidationIssue(row_number, f"invalid CSV: {error}"))
            # The next record boundary is unknown after a CSV syntax error.
            break

        row_count += 1
        if len(row) != len(header):
            issues.append(
                ValidationIssue(
                    row_number,
                    f"expected {len(header)} fields, found {len(row)}",
                )
            )
            continue

        fields = dict(zip(header, row))
        row_issues: list[str] = []
        if mapping.transaction_id is None:
            transaction_id = f"{_FILE_ID_PREFIX}{file_hash}:{row_number}"
        else:
            transaction_id = fields[mapping.transaction_id]
            if not transaction_id.strip():
                row_issues.append("transaction_id must not be blank")
            elif transaction_id.startswith(_FILE_ID_PREFIX):
                row_issues.append(f"transaction_id cannot start with the reserved prefix {_FILE_ID_PREFIX}")
        description = fields[mapping.description]
        if not description.strip():
            row_issues.append("description must not be blank")

        try:
            posted_date = _parse_date(fields[mapping.date], mapping.date_format)
        except ValueError:
            row_issues.append(f"date must be a valid {mapping.date_format} date")

        try:
            amount_cents = amount_to_cents(fields[mapping.amount], reverse_sign=mapping.reverse_signs)
        except ValueError as error:
            row_issues.append(str(error))

        if row_issues:
            issues.extend(ValidationIssue(row_number, message) for message in row_issues)
        else:
            transactions.append(
                Transaction(
                    transaction_id=transaction_id,
                    date=posted_date,
                    description=description,
                    amount_cents=amount_cents,
                    row_number=row_number,
                )
            )

    if row_count == 0 and not issues:
        issues.append(ValidationIssue(reader.line_num + 1, "CSV must contain at least one transaction"))
    if issues:
        raise ImportValidationError(issues)
    return transactions
