BEGIN;

CREATE TABLE pennybook.category_rules (
    account_id bigint NOT NULL DEFAULT pennybook.current_account_id()
        REFERENCES pennybook.accounts (account_id),
    description_key text COLLATE "C" NOT NULL,
    normalized_description text COLLATE "C" NOT NULL CHECK (length(trim(normalized_description)) > 0),
    category text NOT NULL CHECK (category IN (
        'Housing', 'Groceries', 'Dining', 'Transport', 'Utilities',
        'Health', 'Shopping', 'Entertainment', 'Travel', 'Income', 'Other'
    )),
    PRIMARY KEY (account_id, description_key)
);

ALTER TABLE pennybook.category_rules ENABLE ROW LEVEL SECURITY;
ALTER TABLE pennybook.category_rules FORCE ROW LEVEL SECURITY;
CREATE POLICY own_workspace ON pennybook.category_rules TO pennybook_app
    USING (account_id = (SELECT pennybook.current_account_id()))
    WITH CHECK (account_id = (SELECT pennybook.current_account_id()));
GRANT SELECT, INSERT, UPDATE, DELETE ON pennybook.category_rules TO pennybook_app;

COMMIT;
