"""Monthly plans and recorded savings, expressed in exact cents."""

from dataclasses import dataclass
from datetime import date


ALLOCATION_TYPES = {"savings": "Savings", "investing": "Investing"}


@dataclass(frozen=True)
class PlanAllocation:
    allocation_id: str
    name: str
    kind: str
    amount_cents: int
    goal_id: str | None


@dataclass(frozen=True)
class MonthlyPlan:
    expected_income_cents: int = 0
    planned_expenses_cents: int = 0
    allocations: tuple[PlanAllocation, ...] = ()

    @property
    def earmarked_cents(self) -> int:
        return sum(allocation.amount_cents for allocation in self.allocations)

    @property
    def left_cents(self) -> int:
        return self.expected_income_cents - self.planned_expenses_cents - self.earmarked_cents


@dataclass(frozen=True)
class GoalContribution:
    contribution_id: str
    contribution_date: date
    amount_cents: int


@dataclass(frozen=True)
class SavingsGoal:
    goal_id: str
    name: str
    target_cents: int
    deadline: date | None
    contributions: tuple[GoalContribution, ...]

    @property
    def saved_cents(self) -> int:
        return sum(contribution.amount_cents for contribution in self.contributions)

    @property
    def remaining_cents(self) -> int:
        return max(0, self.target_cents - self.saved_cents)
