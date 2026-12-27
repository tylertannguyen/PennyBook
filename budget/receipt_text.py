"""Conservatively extract receipt fields from plain text."""

from dataclasses import dataclass
from datetime import date
import re

from budget.importer import amount_to_cents


_TOTAL_LABEL = re.compile(r"^(?:grand\s+total|total(?:\s+due)?|amount\s+due)\b\s*[:=]?\s*(.*)$", re.I)
_USD_AMOUNT = re.compile(
    r"(?:USD\s*)?\$?\s*((?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]{1,2})?)(?:\s*USD)?",
    re.I,
)
_NUMERIC_DATE = re.compile(r"(?<![\w/-])([0-9]{1,4})([-/])([0-9]{1,2})\2([0-9]{1,4})(?![0-9/-])")
_MONTH_DATE_PATTERNS = (
    re.compile(r"\b(?P<month>[A-Za-z]{3,9})\.? (?P<day>[0-9]{1,2}),? (?P<year>[0-9]{4})\b"),
    re.compile(r"\b(?P<day>[0-9]{1,2}) (?P<month>[A-Za-z]{3,9})\.?,? (?P<year>[0-9]{4})\b"),
)
_MONTHS = {
    name: index
    for index, month in enumerate(
        "january february march april may june july august september october november december".split(), 1,
    )
    for name in (month, month[:3])
}
_MONTHS["sept"] = 9
_NON_PURCHASE_DATE = re.compile(r"\b(?:return\s+by|valid\s+until|due\s+date|expires|expiration)\b", re.I)
_MERCHANT_LABEL = re.compile(r"^merchant\s*:\s*(.*)$", re.I)
_GENERIC_HEADER = re.compile(
    r"(?:(?:sales?|tax|purchase|payment|synthetic demo) )?(?:receipt|invoice)"
    r"|(?:merchant|customer) copy|(?:welcome|thank you)(?: .*)?[!.]*",
    re.I,
)
_DETAIL_LINE = re.compile(
    r"^(?:amount|card|cash|cashier|change|date|debit|invoice|order|payment|phone|receipt"
    r"|sub\s*total|tax|tendered|terminal|time|total|transaction)\b",
    re.I,
)
_ADDRESS_OR_PRICE = re.compile(
    r"^[0-9]+\s|https?://|\bwww\.|@|\$|\s[0-9]+\.[0-9]{1,2}$|\s[0-9]{5}(?:-[0-9]{4})?$", re.I,
)


@dataclass(frozen=True)
class ParsedReceipt:
    merchant: str | None = None
    purchase_date: date | None = None
    total_cents: int | None = None


def _parse_merchant(lines: list[str]) -> str | None:
    labels = [match[1] for line in lines if (match := _MERCHANT_LABEL.match(line))]
    if labels:
        names = labels
    else:
        names = []
        for line in lines:
            if _GENERIC_HEADER.fullmatch(line):
                continue
            if (
                _DETAIL_LINE.match(line) or _TOTAL_LABEL.match(line) or _ADDRESS_OR_PRICE.search(line)
                or _NUMERIC_DATE.search(line)
                or any(pattern.search(line) for pattern in _MONTH_DATE_PATTERNS)
                or not any(character.isalpha() for character in line)
            ):
                break
            names.append(line)
    unique = {name.casefold(): name for name in names if any(character.isalpha() for character in name)}
    return next(iter(unique.values())) if len(unique) == 1 else None


def _add_date(dates: set[date], year: int, month: int, day: int) -> None:
    try:
        dates.add(date(year, month, day))
    except ValueError:
        pass


def _parse_purchase_date(lines: list[str]) -> date | None:
    dates: set[date] = set()
    for line in lines:
        if _NON_PURCHASE_DATE.search(line):
            continue
        for first, _, middle, last in _NUMERIC_DATE.findall(line):
            if len(first) == 4 and len(last) <= 2:
                _add_date(dates, int(first), int(middle), int(last))
            elif len(last) == 4 and len(first) <= 2:
                # A numeric date is usable only if its possible orders agree.
                _add_date(dates, int(last), int(first), int(middle))
                _add_date(dates, int(last), int(middle), int(first))
        for pattern in _MONTH_DATE_PATTERNS:
            for match in pattern.finditer(line):
                month = _MONTHS.get(match["month"].casefold())
                if month is not None:
                    _add_date(dates, int(match["year"]), month, int(match["day"]))
    return next(iter(dates)) if len(dates) == 1 else None


def _parse_total(lines: list[str]) -> int | None:
    amounts: set[int] = set()
    for index, line in enumerate(lines):
        label = _TOTAL_LABEL.match(line)
        if label is None:
            continue
        value = label[1]
        if value.casefold() in ("", "usd") and index + 1 < len(lines):
            # OCR can put an entire column of prices after a column of labels.
            if index + 2 < len(lines) and _USD_AMOUNT.fullmatch(lines[index + 2]):
                continue
            value = lines[index + 1]
        amount = _USD_AMOUNT.fullmatch(value)
        if amount is None:
            continue
        try:
            amounts.add(-amount_to_cents(amount[1].replace(",", ""), reverse_sign=True))
        except ValueError:
            continue
    if len(amounts) == 1:
        cents = next(iter(amounts))
        return cents if cents > 0 else None
    return None


def parse_receipt_text(text: str) -> ParsedReceipt:
    """Return only fields with a single plausible value from receipt text."""
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    return ParsedReceipt(_parse_merchant(lines), _parse_purchase_date(lines), _parse_total(lines))
