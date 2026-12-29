BEGIN;

CREATE TABLE pennybook.monthly_plans (
    account_id bigint NOT NULL DEFAULT pennybook.current_account_id()
        REFERENCES pennybook.accounts (account_id),
    month text COLLATE "C" NOT NULL,
    expected_income_cents bigint NOT NULL DEFAULT 0 CHECK (expected_income_cents >= 0),
    planned_expenses_cents bigint NOT NULL DEFAULT 0 CHECK (planned_expenses_cents >= 0),
    PRIMARY KEY (account_id, month)
);

CREATE TABLE pennybook.savings_goals (
    account_id bigint NOT NULL DEFAULT pennybook.current_account_id()
        REFERENCES pennybook.accounts (account_id),
    goal_id text COLLATE "C" NOT NULL,
    name text NOT NULL CHECK (length(trim(name)) > 0),
    target_cents bigint NOT NULL CHECK (target_cents > 0),
    deadline text COLLATE "C",
    PRIMARY KEY (account_id, goal_id)
);

CREATE TABLE pennybook.plan_allocations (
    account_id bigint NOT NULL DEFAULT pennybook.current_account_id(),
    allocation_id text COLLATE "C" NOT NULL,
    month text COLLATE "C" NOT NULL,
    name text NOT NULL CHECK (length(trim(name)) > 0),
    kind text NOT NULL CHECK (kind IN ('savings', 'investing')),
    amount_cents bigint NOT NULL CHECK (amount_cents > 0),
    goal_id text COLLATE "C",
    PRIMARY KEY (account_id, allocation_id),
    FOREIGN KEY (account_id, month) REFERENCES pennybook.monthly_plans (account_id, month),
    FOREIGN KEY (account_id, goal_id) REFERENCES pennybook.savings_goals (account_id, goal_id)
);
CREATE INDEX plan_allocations_month ON pennybook.plan_allocations (account_id, month);

CREATE TABLE pennybook.goal_contributions (
    account_id bigint NOT NULL DEFAULT pennybook.current_account_id(),
    contribution_id text COLLATE "C" NOT NULL,
    goal_id text COLLATE "C" NOT NULL,
    contribution_date text COLLATE "C" NOT NULL,
    amount_cents bigint NOT NULL CHECK (amount_cents > 0),
    PRIMARY KEY (account_id, contribution_id),
    FOREIGN KEY (account_id, goal_id) REFERENCES pennybook.savings_goals (account_id, goal_id)
);
CREATE INDEX goal_contributions_goal_date ON pennybook.goal_contributions (account_id, goal_id, contribution_date);

DO $$
DECLARE
    table_name text;
BEGIN
    FOREACH table_name IN ARRAY ARRAY['monthly_plans', 'savings_goals', 'plan_allocations', 'goal_contributions']
    LOOP
        EXECUTE format('ALTER TABLE pennybook.%I ENABLE ROW LEVEL SECURITY', table_name);
        EXECUTE format('ALTER TABLE pennybook.%I FORCE ROW LEVEL SECURITY', table_name);
        EXECUTE format(
            'CREATE POLICY own_workspace ON pennybook.%I TO pennybook_app
                USING (account_id = (SELECT pennybook.current_account_id()))
                WITH CHECK (account_id = (SELECT pennybook.current_account_id()))',
            table_name
        );
        EXECUTE format('GRANT SELECT, INSERT, UPDATE ON pennybook.%I TO pennybook_app', table_name);
    END LOOP;
END
$$;

GRANT DELETE ON pennybook.plan_allocations, pennybook.goal_contributions TO pennybook_app;

COMMIT;
