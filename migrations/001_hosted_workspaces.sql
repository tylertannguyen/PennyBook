BEGIN;

CREATE SCHEMA pennybook;
REVOKE ALL ON SCHEMA pennybook FROM PUBLIC;
GRANT USAGE ON SCHEMA pennybook TO pennybook_app;

CREATE TABLE pennybook.accounts (
    account_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    issuer text COLLATE "C" NOT NULL CHECK (length(trim(issuer)) > 0),
    subject text COLLATE "C" NOT NULL CHECK (length(trim(subject)) > 0),
    UNIQUE (issuer, subject)
);

ALTER TABLE pennybook.accounts ENABLE ROW LEVEL SECURITY;
ALTER TABLE pennybook.accounts FORCE ROW LEVEL SECURITY;
CREATE POLICY own_identity ON pennybook.accounts TO pennybook_app
    USING (
        issuer = current_setting('pennybook.oidc_issuer', true)
        AND subject = current_setting('pennybook.oidc_subject', true)
    )
    WITH CHECK (
        issuer = current_setting('pennybook.oidc_issuer', true)
        AND subject = current_setting('pennybook.oidc_subject', true)
    );
GRANT SELECT ON pennybook.accounts TO pennybook_app;
GRANT INSERT (issuer, subject) ON pennybook.accounts TO pennybook_app;

CREATE FUNCTION pennybook.current_account_id() RETURNS bigint
    LANGUAGE SQL STABLE SECURITY INVOKER SET search_path = pg_catalog
    AS $$
        SELECT account_id FROM pennybook.accounts
        WHERE issuer = current_setting('pennybook.oidc_issuer', true)
        AND subject = current_setting('pennybook.oidc_subject', true)
    $$;
REVOKE EXECUTE ON FUNCTION pennybook.current_account_id() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pennybook.current_account_id() TO pennybook_app;

CREATE TABLE pennybook.transactions (
    account_id bigint NOT NULL DEFAULT pennybook.current_account_id()
        REFERENCES pennybook.accounts (account_id),
    transaction_id text COLLATE "C" NOT NULL,
    date text COLLATE "C" NOT NULL,
    description text NOT NULL,
    amount_cents bigint NOT NULL,
    category text NOT NULL DEFAULT 'Uncategorized'
        CHECK (category IN (
            'Uncategorized', 'Housing', 'Groceries', 'Dining', 'Transport',
            'Utilities', 'Health', 'Shopping', 'Entertainment', 'Travel', 'Income', 'Other'
        )),
    PRIMARY KEY (account_id, transaction_id)
);
CREATE INDEX transactions_account_date_amount ON pennybook.transactions (account_id, date, amount_cents);

CREATE TABLE pennybook.import_batches (
    account_id bigint NOT NULL DEFAULT pennybook.current_account_id()
        REFERENCES pennybook.accounts (account_id),
    batch_id bigint GENERATED ALWAYS AS IDENTITY,
    filename text NOT NULL,
    imported_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    rows_added bigint NOT NULL CHECK (rows_added >= 0),
    rows_skipped bigint NOT NULL CHECK (rows_skipped >= 0),
    undone_at timestamptz,
    PRIMARY KEY (account_id, batch_id)
);

-- Keep original ownership in history after undo, even if an ID is imported again.
CREATE TABLE pennybook.import_batch_transactions (
    account_id bigint NOT NULL DEFAULT pennybook.current_account_id(),
    batch_id bigint NOT NULL,
    transaction_id text COLLATE "C" NOT NULL,
    PRIMARY KEY (account_id, batch_id, transaction_id),
    FOREIGN KEY (account_id, batch_id) REFERENCES pennybook.import_batches (account_id, batch_id)
);

CREATE TABLE pennybook.recurring_decisions (
    account_id bigint NOT NULL DEFAULT pennybook.current_account_id()
        REFERENCES pennybook.accounts (account_id),
    normalized_description text COLLATE "C" NOT NULL,
    amount_cents bigint NOT NULL CHECK (amount_cents < 0),
    decision text NOT NULL CHECK (decision IN ('confirmed', 'dismissed')),
    PRIMARY KEY (account_id, normalized_description, amount_cents)
);

CREATE TABLE pennybook.category_budgets (
    account_id bigint NOT NULL DEFAULT pennybook.current_account_id()
        REFERENCES pennybook.accounts (account_id),
    month text COLLATE "C" NOT NULL,
    category text NOT NULL,
    limit_cents bigint NOT NULL CHECK (limit_cents > 0),
    PRIMARY KEY (account_id, month, category)
);

CREATE TABLE pennybook.receipts (
    account_id bigint NOT NULL DEFAULT pennybook.current_account_id(),
    transaction_id text COLLATE "C" NOT NULL,
    image_hash text COLLATE "C" NOT NULL,
    merchant text NOT NULL CHECK (length(trim(merchant)) > 0),
    purchase_date text COLLATE "C" NOT NULL,
    image bytea NOT NULL,
    PRIMARY KEY (account_id, transaction_id, image_hash),
    FOREIGN KEY (account_id, transaction_id)
        REFERENCES pennybook.transactions (account_id, transaction_id) ON DELETE CASCADE
);

DO $$
DECLARE
    table_name text;
BEGIN
    FOREACH table_name IN ARRAY ARRAY[
        'transactions', 'import_batches', 'import_batch_transactions',
        'recurring_decisions', 'category_budgets', 'receipts'
    ]
    LOOP
        EXECUTE format('ALTER TABLE pennybook.%I ENABLE ROW LEVEL SECURITY', table_name);
        EXECUTE format('ALTER TABLE pennybook.%I FORCE ROW LEVEL SECURITY', table_name);
        EXECUTE format(
            'CREATE POLICY own_workspace ON pennybook.%I TO pennybook_app
                USING (account_id = (SELECT pennybook.current_account_id()))
                WITH CHECK (account_id = (SELECT pennybook.current_account_id()))',
            table_name
        );
        EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON pennybook.%I TO pennybook_app', table_name);
    END LOOP;
END
$$;

COMMIT;
