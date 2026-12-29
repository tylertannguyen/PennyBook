"""Monthly plans and recorded goal contributions in a disposable SQLite workspace."""

from datetime import date

import pytest

from budget.database import BudgetDatabase
from budget.goals import MonthlyPlan


MONTH = "2026-12"
NEXT_MONTH = "2027-01"


@pytest.fixture
def db(tmp_path):
    return BudgetDatabase(tmp_path / "goals.sqlite3")


def test_overallocated_plan_keeps_exact_cents_for_both_allocation_types(db):
    db.save_monthly_plan(MONTH, "1000.10", "900.05")
    db.save_plan_allocation(MONTH, "Emergency fund", "savings", "150.10")
    db.save_plan_allocation(MONTH, "Index fund", "investing", "25.01")
    plan = db.monthly_plan(MONTH)
    assert plan.earmarked_cents == 17511
    assert plan.left_cents == -7506
    assert {row.kind for row in plan.allocations} == {"savings", "investing"}


def test_trip_allocation_counts_once_and_only_recorded_contributions_advance_goal(db):
    db.import_csv(
        b"transaction_id,date,description,amount\n"
        b"pay,2026-12-01,Synthetic paycheck,+1400\n"
        b"market,2026-12-20,Synthetic market,-40.25\n"
    )
    db.update_categories({"market": "Groceries"})
    db.set_budget_limit(MONTH, "Groceries", "80")
    entries = db.list_transactions(MONTH)
    actuals = db.monthly_summary(MONTH)

    goal_id = db.save_savings_goal(" Trip ", "1200.00", date(2027, 6, 1))
    db.save_monthly_plan(MONTH, "2200.00", "1900.00")
    db.save_plan_allocation(MONTH, "Trip fund", "savings", "100.00", goal_id=goal_id)
    plan = db.monthly_plan(MONTH)
    assert (plan.earmarked_cents, plan.left_cents) == (10000, 20000)
    goal, = db.list_savings_goals()
    assert goal.name == "Trip"
    assert (goal.saved_cents, goal.remaining_cents) == (0, 120000)

    db.save_goal_contribution(goal_id, date(2026, 12, 20), "60.00")
    reopened = BudgetDatabase(db.path)
    goal, = reopened.list_savings_goals()
    assert (goal.saved_cents, goal.remaining_cents) == (6000, 114000)
    assert reopened.monthly_plan(MONTH) == plan
    assert reopened.list_transactions(MONTH) == entries
    assert reopened.monthly_summary(MONTH) == actuals
    assert reopened.spending_by_category(MONTH) == {"Groceries": 4025}
    assert reopened.list_budget_limits(MONTH) == {"Groceries": 8000}


def test_edit_and_remove_contributions_and_edit_goal_without_changing_allocations(db):
    goal_id = db.save_savings_goal("Old name", "120.00", date(2027, 6, 1))
    another_goal = db.save_savings_goal("Other goal", "100")
    first = db.save_goal_contribution(goal_id, date(2026, 12, 20), "60")
    second = db.save_goal_contribution(goal_id, date(2027, 1, 2), "70")
    allocation_id = db.save_plan_allocation(MONTH, "Original", "savings", "100", goal_id=goal_id)
    assert db.save_savings_goal("Trip", "85.50", goal_id=goal_id) == goal_id
    edited_date = date(2027, 1, 5)
    assert db.save_goal_contribution(goal_id, edited_date, "65.23", contribution_id=first) == first
    with pytest.raises(ValueError, match="no longer exists"):
        db.remove_goal_contribution(another_goal, first)

    goal = next(item for item in db.list_savings_goals() if item.goal_id == goal_id)
    assert (goal.name, goal.deadline, goal.saved_cents, goal.remaining_cents) == ("Trip", None, 13523, 0)
    assert [item.contribution_date for item in goal.contributions] == [edited_date, date(2027, 1, 2)]
    db.remove_goal_contribution(goal_id, second)
    reopened = BudgetDatabase(db.path)
    goal = next(item for item in reopened.list_savings_goals() if item.goal_id == goal_id)
    assert (goal.saved_cents, goal.remaining_cents) == (6523, 2027)
    allocation, = reopened.monthly_plan(MONTH).allocations
    assert (allocation.allocation_id, allocation.goal_id, allocation.amount_cents) == (allocation_id, goal_id, 10000)


def test_monthly_plan_and_allocation_edits_are_scoped_to_the_selected_month(db):
    first = db.save_plan_allocation(MONTH, "Trip", "savings", "100")
    assert db.monthly_plan(NEXT_MONTH) == MonthlyPlan()
    db.save_monthly_plan(MONTH, "2200", "1900")
    db.save_monthly_plan(NEXT_MONTH, "700", "600")
    next_id = db.save_plan_allocation(NEXT_MONTH, "Trip", "savings", "80")
    db.set_budget_limit("2026-11", "Groceries", "80")
    assert db.list_planning_months() == [NEXT_MONTH, MONTH, "2026-11"]
    assert db.list_months() == []

    with pytest.raises(ValueError, match="no longer exists"):
        db.save_plan_allocation(NEXT_MONTH, "Wrong month", "investing", "99", allocation_id=first)
    with pytest.raises(ValueError, match="no longer exists"):
        db.remove_plan_allocation(MONTH, next_id)
    assert db.save_plan_allocation(MONTH, "Invest", "investing", "120.01", allocation_id=first) == first
    db.save_monthly_plan(MONTH, "2000", "1900")
    assert db.monthly_plan(MONTH).left_cents == -2001
    db.remove_plan_allocation(MONTH, first)
    assert db.monthly_plan(MONTH).left_cents == 10000
    assert db.monthly_plan(NEXT_MONTH).left_cents == 2000


def test_invalid_amounts_dates_and_goal_links_leave_saved_data_intact(db):
    db.save_monthly_plan(MONTH, "0", "0")
    goal_id = db.save_savings_goal("Trip", "1200")
    with pytest.raises(ValueError, match="Expected income"):
        db.save_monthly_plan(MONTH, "-5.00", "20")
    with pytest.raises(ValueError, match="decimal"):
        db.save_monthly_plan(MONTH, "20", "3.001")
    with pytest.raises(ValueError, match="greater than zero"):
        db.save_savings_goal("Trip", "0", goal_id=goal_id)
    with pytest.raises(ValueError, match="contribution date"):
        db.save_goal_contribution(goal_id, None, "10")
    with pytest.raises(ValueError, match="greater than zero"):
        db.save_goal_contribution(goal_id, date(2026, 12, 1), "-10")
    with pytest.raises(ValueError, match="cents range"):
        db.save_plan_allocation(MONTH, "Too large", "savings", "92233720368547758.08")
    with pytest.raises(ValueError, match="savings goal no longer exists"):
        db.save_plan_allocation(NEXT_MONTH, "Trip", "savings", "50", goal_id="unknown")
    assert db.monthly_plan(MONTH) == MonthlyPlan()
    assert db.list_planning_months() == [MONTH]
    goal, = db.list_savings_goals()
    assert (goal.target_cents, goal.saved_cents) == (120000, 0)
