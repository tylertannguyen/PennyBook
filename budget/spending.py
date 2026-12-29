"""Calendar periods and integer-cent spending comparisons."""

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta


@dataclass(frozen=True)
class DateRange:
    start: date
    end: date


@dataclass(frozen=True)
class CategoryComparison:
    category: str
    current_cents: int
    previous_cents: int
    change_cents: int | None
    current_expenses: list[dict]
    previous_expenses: list[dict]


@dataclass(frozen=True)
class SpendingComparison:
    current: DateRange
    previous: DateRange | None
    current_has_transactions: bool
    previous_has_transactions: bool
    categories: list[CategoryComparison]


def comparison_periods(month_start: date, today: date) -> tuple[DateRange, DateRange | None]:
    is_current_month = month_start == today.replace(day=1)
    last_day = monthrange(month_start.year, month_start.month)[1]
    current = DateRange(month_start, today if is_current_month else month_start.replace(day=last_day))
    if month_start == date.min:
        return current, None
    previous_end = month_start - timedelta(days=1)
    return current, DateRange(
        previous_end.replace(day=1),
        previous_end.replace(day=min(previous_end.day, today.day)) if is_current_month else previous_end,
    )


def expenses_by_category(rows):
    groups = {}
    for row in rows:
        if row["amount_cents"] < 0 and not row["is_transfer"]:
            groups.setdefault(row["category"], []).append(row)
    return groups


def expense_total(expenses) -> int:
    return -sum(row["amount_cents"] for row in expenses)


def compare_spending(
    current: DateRange, previous: DateRange | None, current_rows: list[dict], previous_rows: list[dict],
) -> SpendingComparison:
    current_by_category = expenses_by_category(current_rows)
    previous_by_category = expenses_by_category(previous_rows)
    categories = []
    for category in current_by_category.keys() | previous_by_category.keys():
        current_expenses = current_by_category.get(category, [])
        previous_expenses = previous_by_category.get(category, [])
        current_cents = expense_total(current_expenses)
        previous_cents = expense_total(previous_expenses)
        change = current_cents - previous_cents if previous_rows else None
        categories.append(CategoryComparison(
            category, current_cents, previous_cents, change, current_expenses, previous_expenses,
        ))
    categories.sort(key=lambda row: (
        -abs(row.change_cents) if row.change_cents is not None else -row.current_cents, row.category,
    ))
    return SpendingComparison(current, previous, bool(current_rows), bool(previous_rows), categories)
