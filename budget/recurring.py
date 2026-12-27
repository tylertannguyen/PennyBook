"""Conservative recurring-charge suggestions from existing transaction history."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any


@dataclass(frozen=True)
class RecurringCharge:
    normalized_description: str
    description: str
    amount_cents: int
    last_charge_date: str
    charge_count: int
    decision: str = "pending"


def normalize_description(text: str) -> str:
    """Ignore case and repeated whitespace, while preserving all other text."""
    return " ".join(text.split()).casefold()


def detect_recurring_charges(
    rows: Iterable[Mapping[str, Any]],
) -> list[RecurringCharge]:
    """Suggest exact-amount expenses with at least three monthly charge dates.

    Every adjacent distinct date must be 25 through 35 days apart. Same-day
    duplicates neither strengthen the evidence nor introduce a zero-day gap.
    Rows come from validated imports; no transaction data is changed here.
    """
    groups: dict[tuple[str, int], dict[date, tuple[str, str]]] = {}
    for row in rows:
        amount_cents = row["amount_cents"]
        if amount_cents >= 0:
            continue
        description = " ".join(row["description"].split())
        key = (normalize_description(row["description"]), amount_cents)
        charge_date = date.fromisoformat(row["date"])
        dates = groups.setdefault(key, {})
        # On the same date, use the greatest ID (then display text) so input
        # ordering cannot change which original capitalization is displayed.
        display = (str(row.get("transaction_id", "")), description)
        if charge_date not in dates or display > dates[charge_date]:
            dates[charge_date] = display

    recurring = []
    for (normalized_description, amount_cents), dates in groups.items():
        ordered_dates = sorted(dates)
        if len(ordered_dates) < 3:
            continue
        if any(
            not 25 <= (later - earlier).days <= 35
            for earlier, later in zip(ordered_dates, ordered_dates[1:])
        ):
            continue
        last_date = ordered_dates[-1]
        recurring.append(
            RecurringCharge(
                normalized_description=normalized_description,
                description=dates[last_date][1],
                amount_cents=amount_cents,
                last_charge_date=last_date.isoformat(),
                charge_count=len(ordered_dates),
            )
        )
    return sorted(
        recurring,
        key=lambda charge: (charge.normalized_description, charge.amount_cents),
    )
