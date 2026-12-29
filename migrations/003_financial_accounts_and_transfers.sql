BEGIN;

CREATE TABLE pennybook.financial_accounts (
    account_id bigint NOT NULL DEFAULT pennybook.current_account_id()
        REFERENCES pennybook.accounts (account_id),
    financial_account_id text COLLATE "C" NOT NULL,
    name text COLLATE "C" NOT NULL CHECK (length(trim(name)) > 0),
    kind text NOT NULL CHECK (kind IN ('checking', 'savings', 'credit_card')),
    PRIMARY KEY (account_id, financial_account_id),
    UNIQUE (account_id, name)
);

-- The migration owner needs to provision the default for every existing workspace.
-- This owner-only change and the restored policy take effect in the same transaction.
ALTER TABLE pennybook.accounts NO FORCE ROW LEVEL SECURITY;
INSERT INTO pennybook.financial_accounts (account_id, financial_account_id, name, kind)
    SELECT account_id, 'default', 'Default account', 'checking' FROM pennybook.accounts;
ALTER TABLE pennybook.accounts FORCE ROW LEVEL SECURITY;

ALTER TABLE pennybook.receipts DROP CONSTRAINT receipts_account_id_transaction_id_fkey;
ALTER TABLE pennybook.transactions
    ADD COLUMN financial_account_id text COLLATE "C" NOT NULL DEFAULT 'default',
    DROP CONSTRAINT transactions_pkey,
    ADD PRIMARY KEY (account_id, financial_account_id, transaction_id),
    ADD FOREIGN KEY (account_id, financial_account_id)
        REFERENCES pennybook.financial_accounts (account_id, financial_account_id);

ALTER TABLE pennybook.receipts
    ADD COLUMN financial_account_id text COLLATE "C" NOT NULL DEFAULT 'default',
    DROP CONSTRAINT receipts_pkey,
    ADD PRIMARY KEY (account_id, financial_account_id, transaction_id, image_hash),
    ADD FOREIGN KEY (account_id, financial_account_id, transaction_id)
        REFERENCES pennybook.transactions (account_id, financial_account_id, transaction_id) ON DELETE CASCADE;

ALTER TABLE pennybook.import_batches
    ADD COLUMN financial_account_id text COLLATE "C" NOT NULL DEFAULT 'default',
    ADD FOREIGN KEY (account_id, financial_account_id)
        REFERENCES pennybook.financial_accounts (account_id, financial_account_id);

CREATE TABLE pennybook.transfer_pairs (
    account_id bigint NOT NULL DEFAULT pennybook.current_account_id(),
    outgoing_account_id text COLLATE "C" NOT NULL,
    outgoing_transaction_id text COLLATE "C" NOT NULL,
    incoming_account_id text COLLATE "C" NOT NULL,
    incoming_transaction_id text COLLATE "C" NOT NULL,
    PRIMARY KEY (account_id, outgoing_account_id, outgoing_transaction_id),
    UNIQUE (account_id, incoming_account_id, incoming_transaction_id),
    CHECK (outgoing_account_id <> incoming_account_id),
    FOREIGN KEY (account_id, outgoing_account_id, outgoing_transaction_id)
        REFERENCES pennybook.transactions (account_id, financial_account_id, transaction_id) ON DELETE CASCADE,
    FOREIGN KEY (account_id, incoming_account_id, incoming_transaction_id)
        REFERENCES pennybook.transactions (account_id, financial_account_id, transaction_id) ON DELETE CASCADE
);

ALTER TABLE pennybook.financial_accounts ENABLE ROW LEVEL SECURITY;
ALTER TABLE pennybook.financial_accounts FORCE ROW LEVEL SECURITY;
CREATE POLICY own_workspace ON pennybook.financial_accounts TO pennybook_app
    USING (account_id = (SELECT pennybook.current_account_id()))
    WITH CHECK (account_id = (SELECT pennybook.current_account_id()));
GRANT SELECT, INSERT ON pennybook.financial_accounts TO pennybook_app;

ALTER TABLE pennybook.transfer_pairs ENABLE ROW LEVEL SECURITY;
ALTER TABLE pennybook.transfer_pairs FORCE ROW LEVEL SECURITY;
CREATE POLICY own_workspace ON pennybook.transfer_pairs TO pennybook_app
    USING (account_id = (SELECT pennybook.current_account_id()))
    WITH CHECK (account_id = (SELECT pennybook.current_account_id()));
GRANT SELECT, INSERT, DELETE ON pennybook.transfer_pairs TO pennybook_app;

COMMIT;
