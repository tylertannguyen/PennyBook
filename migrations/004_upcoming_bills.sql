BEGIN;

CREATE TABLE pennybook.manual_bills (
    account_id bigint NOT NULL DEFAULT pennybook.current_account_id()
        REFERENCES pennybook.accounts (account_id),
    bill_id text COLLATE "C" NOT NULL,
    name text NOT NULL CHECK (length(trim(name)) > 0),
    amount_cents bigint NOT NULL CHECK (amount_cents > 0),
    due_date text COLLATE "C" NOT NULL,
    frequency text NOT NULL CHECK (frequency IN ('one-time', 'monthly')),
    PRIMARY KEY (account_id, bill_id)
);

CREATE TABLE pennybook.bill_overrides (
    account_id bigint NOT NULL DEFAULT pennybook.current_account_id(),
    normalized_description text COLLATE "C" NOT NULL,
    observed_amount_cents bigint NOT NULL,
    due_date text COLLATE "C",
    observed_charge_date text COLLATE "C",
    amount_cents bigint CHECK (amount_cents > 0),
    CHECK ((due_date IS NULL) = (observed_charge_date IS NULL)),
    CHECK (due_date IS NOT NULL OR amount_cents IS NOT NULL),
    PRIMARY KEY (account_id, normalized_description, observed_amount_cents),
    FOREIGN KEY (account_id, normalized_description, observed_amount_cents)
        REFERENCES pennybook.recurring_decisions (account_id, normalized_description, amount_cents) ON DELETE CASCADE
);

ALTER TABLE pennybook.manual_bills ENABLE ROW LEVEL SECURITY;
ALTER TABLE pennybook.manual_bills FORCE ROW LEVEL SECURITY;
CREATE POLICY own_workspace ON pennybook.manual_bills TO pennybook_app
    USING (account_id = (SELECT pennybook.current_account_id()))
    WITH CHECK (account_id = (SELECT pennybook.current_account_id()));
GRANT SELECT, INSERT, UPDATE, DELETE ON pennybook.manual_bills TO pennybook_app;

ALTER TABLE pennybook.bill_overrides ENABLE ROW LEVEL SECURITY;
ALTER TABLE pennybook.bill_overrides FORCE ROW LEVEL SECURITY;
CREATE POLICY own_workspace ON pennybook.bill_overrides TO pennybook_app
    USING (account_id = (SELECT pennybook.current_account_id()))
    WITH CHECK (account_id = (SELECT pennybook.current_account_id()));
GRANT SELECT, INSERT, UPDATE, DELETE ON pennybook.bill_overrides TO pennybook_app;

COMMIT;
