"""Calculate upcoming bill dates and amounts without changing the ledger."""

from calendar import monthrange
from dataclasses import dataclass
from datetime import date
from typing import Literal

from budget.recurring import RecurringCharge


BILL_FREQUENCIES = {"one-time": "One-time", "monthly": "Monthly"}


@dataclass(frozen=True)
class ManualBill:
    bill_id: str
    name: str
    amount_cents: int
    due_date: date
    frequency: str


@dataclass(frozen=True)
class BillOverride:
    due_date: date | None
    observed_charge_date: date | None
    amount_cents: int | None


@dataclass(frozen=True)
class UpcomingBill:
    name: str
    due_date: date
    amount_cents: int
    source: Literal["Manual", "Estimated"]


def charge_key(charge: RecurringCharge) -> tuple[str, int]:
    return charge.normalized_description, charge.amount_cents


def _month_index(day: date) -> int:
    return (day.year - 1) * 12 + day.month - 1


def _month_occurrence(anchor: date, month_index: int) -> date | None:
    year, month = divmod(month_index, 12)
    year, month = year + 1, month + 1
    if year > date.max.year:
        return None
    return date(year, month, min(anchor.day, monthrange(year, month)[1]))


def estimated_bill(charge: RecurringCharge, override: BillOverride | None = None) -> UpcomingBill | None:
    if charge.decision != "confirmed":
        return None
    last = date.fromisoformat(charge.last_charge_date)
    due = _month_occurrence(last, _month_index(last) + 1)
    cents = -charge.amount_cents
    if override is not None:
        if override.due_date is not None and override.observed_charge_date == last:
            due = override.due_date
        if override.amount_cents is not None:
            cents = override.amount_cents
    if due is None:
        return None
    return UpcomingBill(charge.description, due, cents, "Estimated")


def upcoming_bills(
    today: date,
    manual_bills: list[ManualBill],
    charges: list[RecurringCharge],
    overrides: dict[tuple[str, int], BillOverride],
) -> list[UpcomingBill]:
    """Return bills falling on today through today plus 29 days."""
    end = date.fromordinal(min(today.toordinal() + 29, date.max.toordinal()))
    result = []
    for bill in manual_bills:
        if bill.frequency == "monthly":
            first_month = max(_month_index(today), _month_index(bill.due_date))
            dates = (
                _month_occurrence(bill.due_date, month)
                for month in range(first_month, _month_index(end) + 1)
            )
        else:
            dates = (bill.due_date,)
        result.extend(
            UpcomingBill(bill.name, due, bill.amount_cents, "Manual")
            for due in dates if due is not None and today <= due <= end
        )

    for charge in charges:
        estimate = estimated_bill(charge, overrides.get(charge_key(charge)))
        if estimate is not None and today <= estimate.due_date <= end:
            result.append(estimate)

    return sorted(result, key=lambda bill: (bill.due_date, bill.name.casefold(), bill.source, bill.amount_cents))
