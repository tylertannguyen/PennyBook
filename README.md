# Pennybook

A budgeting app built with Python and Streamlit. Import transactions, assign
categories, set monthly spending limits, review recurring charges and upcoming
bills, and match receipts to expenses. Run it locally with SQLite or host it
with Google sign-in and PostgreSQL.

![Pennybook Overview with synthetic December spending and category budgets](docs/overview.png)

## Run locally with SQLite

Use Python 3.11 or newer and run the setup from the repository root. The
release walkthrough was checked on macOS with Python 3.14.2 and Streamlit 1.69.0.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
```

Launch Pennybook from the repository root so Streamlit loads `.streamlit/config.toml`.

```sh
python -m streamlit run app.py --server.address=127.0.0.1
```

Open [http://127.0.0.1:8501](http://127.0.0.1:8501). Stop the server with Ctrl+C.
For normal use without pytest, install `requirements.txt` instead.
Streamlit binds to your own computer and usage telemetry is disabled.

Local mode needs no Google or PostgreSQL setup. It creates
`data/budget.sqlite3` alongside `app.py`. Transactions, import
history, category edits, monthly limits, plans, savings goals, recurring decisions,
and receipt attachments persist across restarts. Keep personal CSVs and receipt photos
outside the checkout or in its ignored `work/` folder. The `data/` folder is
ignored. Back up the SQLite file while the app is stopped.

## Hosted app and public demo

Run the hosted entry point locally to try the landing page.

```sh
python -m streamlit run streamlit_app.py --server.address=127.0.0.1
```

Choose **Try the demo** to open a synthetic ledger without signing in. Each browser
session gets its own temporary SQLite database. Try **Import CSV → Sample statement**
with the [bank CSV walkthrough](#bank-csv-demo) or select **Use sample Market receipt**
and confirm the matched expense. Open a private browser window for a fresh demo.

Choose **Continue with Google** for a personal workspace once the secrets below
are set. On first sign-in, **Import a bank statement** takes you to the CSV
preview workflow. **Skip setup** lets you browse the workspace immediately. Your
account and **Sign out** appear in the sidebar. Transactions, budgets, plans, savings
goals, recurring decisions, import history, and receipts are saved in PostgreSQL and appear on
return. Hosted receipt details are entered manually. Optional OCR is available in
local mode.

### Community Cloud staging checklist

1. **Choose the staging URL.** Publish the reviewed branch with
   `git push -u origin staging`. In Community Cloud, select **Create app**, then
   use these settings.

   | Setting | Value |
   | --- | --- |
   | Repository | `tylertannguyen/PennyBook` |
   | Branch | `staging` |
   | Main file path | `streamlit_app.py` |
   | Python version | `3.12` |
   | Custom subdomain | `<STAGING_SUBDOMAIN>` |
   | Staging URL | `https://<STAGING_SUBDOMAIN>.streamlit.app` |

   Confirm the final hostname before registering the callback. Community Cloud
   installs the root `requirements.txt`. For a completely anonymous browser
   check, Cloud sharing must allow public viewers. Cloud describes that setting
   as **public and searchable**, and apps from public GitHub repositories use it
   by default. With **Only specific people can view this app**, Streamlit
   requires viewer sign-in before showing Pennybook. **Try the demo** still
   bypasses Pennybook sign-in once a viewer reaches the page. Use synthetic data
   and keep the launch announcement pending review. [Community Cloud sharing](https://docs.streamlit.io/deploy/streamlit-community-cloud/share-your-app)

2. **Set up Google OAuth.** In Google Auth Platform, set the external audience to
   **Testing**, add `<TEST_USER_A_EMAIL>` and `<TEST_USER_B_EMAIL>`, and create a
   dedicated **Web application** client. Register the exact authorized redirect
   URI `https://<STAGING_SUBDOMAIN>.streamlit.app/oauth2callback`. Google can
   exempt basic OIDC scopes from the Testing user list. Set the same two emails
   in Pennybook’s `test_user_emails` so the app can restrict personal workspaces
   to those verified email addresses. Workspace identities still use the OIDC
   issuer and subject. [Google testing rules](https://support.google.com/cloud/answer/15549945)

3. **Provision staging PostgreSQL.** Use a separate managed database with
   synthetic data. Connect as its migration owner, create the restricted
   `pennybook_app` login, and set its password interactively with
   `\password pennybook_app` in `psql` or through your provider.

   ```sql
   CREATE ROLE pennybook_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
       NOREPLICATION NOBYPASSRLS NOINHERIT;
   ```

   Apply migrations [001](migrations/001_hosted_workspaces.sql),
   [002](migrations/002_category_rules.sql),
   [003](migrations/003_financial_accounts_and_transfers.sql),
   [004](migrations/004_upcoming_bills.sql), and
   [005](migrations/005_goals.sql) in order as the
   migration owner. For an existing workspace, start with its first unapplied
   migration. Use a private libpq service for the migration connection.

   ```sh
   psql 'service=PENNYBOOK_STAGING_MIGRATIONS' -X -v ON_ERROR_STOP=1 \
     -f migrations/001_hosted_workspaces.sql -f migrations/002_category_rules.sql \
     -f migrations/003_financial_accounts_and_transfers.sql \
     -f migrations/004_upcoming_bills.sql -f migrations/005_goals.sql
   ```

   Use the runtime login in the app’s connection URL and keep the migration owner
   credentials in the database provider. Verify the runtime login can connect
   with certificate verification and gives `pennybook_app` for
   `SELECT current_user;`. Add the provider’s CA settings if required and
   percent-encode special characters in the password. Keep parameter logging and
   verbose SQL error details disabled.

4. **Enter the staging secrets.** Paste this template with your values into
   **Advanced settings → Secrets** when creating the app, or **Settings →
   Secrets** for an existing app. Generate a random cookie secret unique to
   staging with `python -c 'import secrets; print(secrets.token_urlsafe(48))'`.

   ```toml
   [auth]
   redirect_uri = "https://<STAGING_SUBDOMAIN>.streamlit.app/oauth2callback"
   cookie_secret = "<RANDOM_STAGING_COOKIE_SECRET>"

   [auth.google]
   client_id = "<GOOGLE_STAGING_CLIENT_ID>"
   client_secret = "<GOOGLE_STAGING_CLIENT_SECRET>"
   server_metadata_url = "https://accounts.google.com/.well-known/openid-configuration"

   [pennybook]
   database_url = "postgresql://pennybook_app:<ENCODED_PASSWORD>@<DB_HOST>:<DB_PORT>/<STAGING_DB_NAME>?sslmode=verify-full&sslrootcert=system"
   test_user_emails = ["<TEST_USER_A_EMAIL>", "<TEST_USER_B_EMAIL>"]
   ```

   Keep credentials and personal files out of Git. For local hosted-mode testing,
   use the ignored `.streamlit/secrets.toml` and register
   `http://localhost:8501/oauth2callback` with your local OAuth client. The
   callback origin has to match the browser URL. Leave trusted identity-header
   mappings for `iss`, `sub`, and `is_logged_in` unset.

### Verify staging from fresh browser profiles

- **Anonymous demo.** Open the staging URL in two fresh browser profiles.
  Choose **Try the demo** in both. Confirm **Cloud Music** in one and check
  the other still shows a `$0.00` recurring estimate and the same suggestion.
- **Account A.** Sign in with `<TEST_USER_A_EMAIL>` and check for an empty
  Overview. Import `sample_data/portfolio_demo.csv`. Expect 19 added and
  December spending of `$1,551.65`. Categorize the Market purchase as Groceries,
  set a `$100.00` limit, confirm **Cloud Music**, and attach
  `sample_data/market_receipt.png` using `Market`, `2026-12-05`, and `92.47`.
- **Account B.** Sign in with `<TEST_USER_B_EMAIL>` in the other profile. Check
  for an empty workspace, import the same portfolio file, and verify 19 were
  added. Check that A’s budget, recurring decision, and receipt are absent.
  Undo B’s import and verify A’s totals, history, and receipt are still present.
- **Sign-out and reboot.** Sign out of Pennybook and refresh to check the
  landing page. Google can keep its own browser session. Reboot the staging app
  from the Cloud workspace menu, then sign in to A and B again. Check that A’s
  totals, budget, confirmed charge, and receipt are restored and B’s import is
  still undone. [Community Cloud reboot](https://docs.streamlit.io/deploy/streamlit-community-cloud/manage-your-app/reboot-your-app)

## Two-minute demo

Launch with a fresh demo database path. Overview shows **Demo data** with this command.
The included CSVs and receipt image are synthetic.

```sh
BUDGET_DEMO=1 BUDGET_DB_PATH=data/portfolio-demo.sqlite3 \
  python -m streamlit run app.py --server.address=127.0.0.1
```

1. **Import.** Open **Import CSV** and upload `sample_data/portfolio_demo.csv`.
   Click **Preview import** and **Confirm import**. Expect **19 added** in Import
   History. December 2026 is selected automatically and shows **$3,218.50** in credits,
   **$1,551.65** in spending, and **$1,666.85** in net cash flow.
2. **Categorize and budget.** Double-click the Category cell for **Market, weekly
   groceries**, choose **Groceries**, and click **Save categories**. In Overview,
   open **Set limit**, select **Groceries**, and save `100.00`. The budget shows
   **$92.47 spent of $100.00 · $7.53 left**.
3. **Confirm and attach.** Confirm **Cloud Music** in Recurring Charges to see
   an estimated **$12.99** per month. In Receipts, upload
   `sample_data/market_receipt.png` and enter **Market**, **2026-12-05**, and
   **92.47**. Select the Market transaction and click **Attach receipt**.
4. **Import a second statement.** Upload `sample_data/bank_statement.csv`. Map
   **Posted On**, **Payee**, and **Net Amount** to date, description, and amount.
   Use **No ID column**, choose **MM/DD/YYYY**, and turn on **Reverse amount
   signs**. Preview, select **Row 2** under **Possible duplicates to skip**, and
   confirm. Expect **3 added · 1 skipped** and December spending of **$1,560.15**.
5. **Undo and check.** In **Import History**, click **Undo latest import** and
   **Confirm undo** after checking that it will remove three transactions. The
   baseline totals return.
   Open **Transaction details** and select **Market, weekly groceries** (`dec-003`)
   to see the receipt from the first import.

## Preview and import a CSV

```csv
transaction_id,date,description,amount
txn-001,2026-12-01,Paycheck,3200.00
txn-002,2026-12-05,"Market, groceries",-42.75
```

- Upload a UTF-8 CSV with unique, nonblank headers. A UTF-8 BOM is accepted. The
  headers above map automatically. For other files, map three different columns
  to date, description, and amount, and optionally choose a transaction ID
  column. Extra columns are ignored. CSV quoting supports commas, quotes, and
  multiline descriptions.
- Choose `YYYY-MM-DD`, `MM/DD/YYYY`, `DD/MM/YYYY`, or `YYYY/MM/DD` to match the
  file. Dates are stored in `YYYY-MM-DD` format. Descriptions must be nonblank.
- Select a **Destination account** before previewing. When you map an ID
  column, every row must have a stable, nonblank ID. IDs and
  descriptions retain their exact text, including surrounding whitespace. The
  app reserves `pennybook-file:` for IDs it generates.
- Amounts accept an optional `+` or `-`, digits, and optionally one or two decimal
  places: `42`, `+42.5`, `-42.75`. Do not include currency symbols, commas,
  surrounding whitespace, scientific notation, or more than two decimal places.
  Each amount must fit the signed 64-bit integer cents range:
  `-92233720368547758.08` through `92233720368547758.07` USD.
- Turn on **Reverse amount signs** for files that use positive expenses and
  negative credits. The preview shows converted amounts. Pennybook treats
  negatives as expenses and positives as credits. Zero counts toward neither.

Click **Preview import** to validate the full file and review the parsed rows
before saving. Errors identify the physical CSV line
where the record starts (header is line 1), and **nothing is saved** if any row is
invalid. Encoding/header errors appear at line 1. Empty and header-only files are
rejected. For malformed quoting, validation stops when the next record boundary
cannot be determined.

In the destination account, an existing ID is skipped when its date, exact
description, and amount in cents match. For example, `1.0` and `1.00` represent the same amount. Identical rows
with the same ID within an upload also count as skipped. Changed details under
the same ID block the whole import and show both versions.

With **No ID column**, the app generates IDs from the exact file bytes and each
row's starting line number. Repeating the same file skips its previously saved
rows in that account. Across statements in the same account, rows with a
matching date, amount, and description after ignoring case and extra whitespace
are flagged as **Possible duplicate**.
Select any matches you recognize in **Possible duplicates to skip**. The app
keeps unselected matches, including legitimate repeat purchases. A row you
chose to skip is available for review again on a later upload.

Click **Confirm import** after reviewing the counts. The app saves the chosen
rows together in one database transaction, preserves existing categories, and
reports the added and skipped counts. The preview shows the proposed category
for each row that can be added. Changes to the destination account, file, mapping,
or a proposed category require a new preview.

## Review inbox and category rules

1. In a fresh local demo database, import `sample_data/transactions.csv`. In
   **December 2026**, click **Needs Review · 8** in Overview. Transactions
   opens with December’s uncategorized rows. Turn on **Include all months**
   to review older purchases too.
2. Select **Market, weekly groceries**, choose **Groceries**, check **Use
   this category for future matches**, and click **Apply category**. The
   December count drops to 7 and the chart puts **$92.47** in Groceries.
   For a bulk edit, select several rows and apply one category to them.
3. Preview `sample_data/category_rule_followup.csv`. Its new Market purchase
   shows **Groceries** in **Proposed category**. Confirm the import and find it
   in the **Groceries** filter. December’s Groceries total is **$122.72**.
   In the hosted demo, the first Market purchase is already in the sample
   ledger and the follow-up CSV is available under **Sample statement**.
4. Open **Saved category rules** to view the stored descriptions and categories.
   Select a row and click **Remove selected rule** to stop future matches.
   Saved categories stay on the transactions.

Rules match the entire original description after ignoring case and extra
whitespace. A single-row save with the rule option checked can replace an
existing match. Rules apply to new rows, and undoing an import leaves the
workspace’s rules available for future imports.

## Named accounts and transfers

Existing transactions open in **Default account**. Use **Manage accounts** in
Transactions to create checking, savings, or credit card accounts, then use
**Account filter** to view one account’s ledger. Overview totals cover the
workspace.

1. Create two accounts named **Everyday Checking** and **Rewards Card**. Import
   `sample_data/checking_payments.csv` into Everyday Checking and
   `sample_data/credit_card_purchases.csv` into Rewards Card. Both files are
   available as built-in sample statements in the public demo. On a fresh
   local budget, December spending starts at **$250.00** and credits at
   **$1,125.00**.
2. Open **Transfers** and select the **Credit card payment** out of checking and
   **Payment received** in the card. Check both dates and accounts, then click
   **Confirm transfer**. The ledger marks both rows as transfers. Spending is
   **$125.00**, the sum of the two purchases, and credits are **$1,000.00**.
3. Pick the pair under **Linked transfer** and click **Unlink transfer** to
   restore the original totals.

Suggestions require equal amounts in opposite directions, two different
accounts, and dates no more than three days apart. Review each candidate when
amounts repeat. Confirmed pairs are excluded from credits, spending, category
budgets, and recurring-charge detection.

## Import history and undo

**Import History** in Transactions shows each confirmed CSV’s filename, import
time in UTC, destination account, and added and skipped counts. Transactions saved before import
history was introduced stay in the ledger without a batch.

1. In a fresh demo database, import `sample_data/transactions.csv` twice. History
   shows one import with **16 added** and a newer one with **16 skipped**.
2. Click **Undo latest import**. It selects the latest active import that added
   rows, so the review shows **16 transactions** to remove. Click **Confirm undo**
   to remove those transactions and mark the batch **Undone**. Overview refreshes
   immediately. Transactions skipped by that batch stay with their original import.
3. Preview the same CSV again and confirm to add the rows back as a new batch.

If an import owns a transaction with a receipt, the review lists the affected
transactions and blocks undo. You can remove those attachments in **Transaction
details** before reviewing the import again. If undo removes one side of a
transfer, the remaining row returns to the reports in the same database transaction.

## Two-month sample totals

The smaller `sample_data/transactions.csv` contains 16 synthetic transactions and
is available under **Sample files and CSV format**. With just that file imported,
Overview shows these totals.

| Month | Total credits | Spending | Net cash flow |
| --- | ---: | ---: | ---: |
| November 2026 | $3,224.99 | $1,492.48 | $1,732.51 |
| December 2026 | $3,218.50 | $1,538.66 | $1,679.84 |

Categories are fixed: Uncategorized, Housing, Groceries, Dining, Transport,
Utilities, Health, Shopping, Entertainment, Travel, Income, and Other. Category
edits are saved together. Use **Search descriptions** or **Category filter** to
find a row. Save any edits before changing filters. Imported IDs, dates,
descriptions, and amounts are read-only in the app.

## Month-over-month spending demo

1. Import `sample_data/transactions.csv` into a fresh demo database. Select
   **November 2026**, set **Market, weekly groceries** to **Groceries**, and save.
   Repeat for the December Market purchase.
2. With **December 2026** selected, open **Month-over-Month Spending** in Overview.
   For full months the Groceries row shows **$92.47**, **$84.23**, and **+$8.24**.
   For the current month, the first range ends today. The prior range ends on
   the same day of its month, capped at that month's last day.
3. Select the **Groceries** row and check the subtotals and contributing
   transactions under **This Period** and **Previous Period**. Use **Account
   filter** in Transactions to scope both lists and the comparison to one
   account. When that account has no prior-period transactions, the comparison
   shows a message and omits the dollar change.

## Bank CSV demo

1. After importing `sample_data/transactions.csv`, upload
   `sample_data/bank_statement.csv` or use **Download bank sample CSV**.
2. Map **Posted On** to date, **Payee** to description, and **Net Amount** to
   amount. Use **No ID column**, choose **MM/DD/YYYY**, and turn on
   **Reverse amount signs**. Click **Preview import**.
3. Row 2 is a possible match for the groceries transaction already saved.
   Select it to skip. Keep both **Station Kiosk** purchases for **$4.25** each.
   Click **Confirm import** and expect **3 added · 1 skipped**.
4. Preview the same CSV again. The three saved rows are automatically skipped.
   Select row 2 again and confirm to see **0 added · 4 skipped**.

## Monthly category budget demo

1. Import `sample_data/transactions.csv` and select **December 2026**. Set the
   Market transaction to **Groceries** and click **Save categories**.
2. Open **Set limit** under **Budget progress** in Overview and select **Groceries** as the
   budget category. Enter `100.00` and click **Save limit**. The row shows
   **$92.47** spent of **$100.00**, with **$7.53 left**.
3. Change that limit to `80.00` and save again. The balance shows **$12.47 over
   budget**. Add a **Travel** limit to see a budget with **$0.00** in spending.
4. Select **November 2026** and save a separate Groceries limit there. Return to
   December, select **Groceries**, and click **Remove limit**. After a restart,
   November's Groceries limit and December's Travel limit are still available.

Enter a positive USD amount with up to two decimal places. Spending reflects
expenses in the selected month and updates when you import or save categories.

## Monthly plan and savings goals demo

1. Open **Goals** and use the **Month** selector in Overview. Under **Edit monthly
   plan**, enter expected income of `2200.00` and planned expenses of `1900.00`,
   then click **Save monthly plan**. If you already set category limits in that
   month, **Prefill from category limits** fills in the editable expense field.
2. Under **Savings goals**, click **Add goal** and save **Trip** with a target
   of **$1,200.00** and an optional deadline. In **Add allocation**, choose
   **Savings**, enter **Trip fund** and `100.00`, and link it
   to **Trip**. The monthly plan shows **$100.00 earmarked** and **$200.00 left to
   allocate**. The goal starts at **$0.00 saved**.
3. On **Trip**, click **Log contribution** and record `60.00` with a date.
   Trip shows **$60.00 saved** and **$1,140.00 remaining**. The plan still shows
   **$100.00 earmarked**, and Overview's actual totals stay the same.
4. Use **Manage allocations**, **Edit goal**, or **Contributions** to revise
   entries. Switch months in Overview to see a separate plan and the same
   savings goal progress.

## Recurring charges and demo

The **Recurring Charges** section analyzes expenses across all imported history,
independently of the selected month. It groups descriptions after trimming,
collapsing whitespace, and ignoring case, and requires an exact amount in cents.
A group qualifies only with at least three distinct dates and **every** consecutive
gap between 25 and 35 days, inclusive. Same-day duplicates count once. Credits,
zero amounts, changed prices, irregular purchases, and one-time charges do not
combine into a monthly match. The latest matching description supplies its display
name; imported descriptions are unchanged.

**Suggestions** lists each unreviewed description-and-amount pair once, with the
count of matching monthly charges and the last charge date. **Confirm** moves it into
the ledger under **Confirmed recurring charges** and adds it to the estimate.
**Dismiss** removes a suggestion from review. To reverse a decision, open **Saved
decisions**. Decisions survive re-imports, new matching charges, and restarts. A
new price is a separate suggestion. If additional history breaks the rule, the
group leaves the list and estimate and its saved decision is retained.

1. Upload `sample_data/recurring_transactions.csv` (also downloadable in the app).
   Expect **7 added · 0 skipped** in a fresh database. It contains a subscription,
   three irregular bookshop purchases, and a one-time lamp purchase.
2. Find **Cloud Music** in Suggestions. It shows **$12.99**, **3 matching monthly
   charges**, and a last charge date of **2026-12-05**. The estimate starts at **$0.00**.
3. Click **Confirm**. The estimate becomes **$12.99** and Cloud Music appears in
   the confirmed ledger. Switch months to see the same recurring estimate. In a
   fresh database December spending is **$117.98** and net cash flow is **-$117.98**.
4. Restart and import the same sample again. Expect **0 added · 7 skipped** and
   the confirmed decision retained. Open **Saved decisions** and click **Dismiss**.
   Cloud Music is marked dismissed and the estimate returns to **$0.00**, including
   after another restart.

## Upcoming bills demo

1. Open **Recurring Charges → Upcoming Bills** in a fresh demo. The list and
   total cover today through 29 days from today.
2. Click **Add bill** and save **Internet** for **$60.00** due tomorrow as
   **One-time**. Add **Transit** for **$25.00** due today. The list shows Transit
   first and the upcoming total is **$85.00**. Use **Manage manual bills** to edit
   or remove either bill. A **Monthly** bill due on the 31st uses the last day of
   shorter months and returns to the 31st when possible.
3. Confirm or reconfirm **Cloud Music** from the recurring sample above. Its
   estimated bill starts one calendar month after its last charge. In **Edit estimated bill**,
   choose Cloud Music and set its due date to today and its amount to **$14.00**.
   It appears once as **Estimated**, bringing the upcoming total to **$99.00**
   if both manual bills are still present. The date override applies to this
   billing cycle. The amount override carries forward until changed or reset.
   Bills have no effect on the ledger or budget totals.

## Receipt matching demo

1. Import `sample_data/transactions.csv`. Under **Receipts**, upload the synthetic
   `sample_data/market_receipt.png`.
2. In **Review details**, check the preview and enter **Market**, **2026-12-05**,
   and **92.47**. If you have set up Tesseract, use **Extract receipt details**
   to fill blanks. Try `92.48` first to see the no-match message, then correct it.
3. In **Match transaction**, select **Market, weekly groceries** (`dec-003`),
   review the selected transaction, and click **Attach receipt**. The
   confirmation names the transaction that received the receipt. Matches use
   the exact total in cents and a date within three days of the purchase date.
4. In December's **Transaction details**, select `dec-003` to see the saved
   receipt, including after a restart. Click **Remove receipt** to clear that
   attachment. December spending remains **$1,538.66** throughout the demo.

The app accepts JPG and PNG images up to 10 MB and 25 megapixels and stores the
image and its link in the active workspace.

### Optional receipt OCR

On macOS with Homebrew, install Tesseract and check that English (`eng`) is listed.
Run these commands in the terminal you use to launch Pennybook.

```sh
brew install tesseract
tesseract --version
tesseract --list-langs
```

For other platforms, install Tesseract and its English language data, then make
the `tesseract` executable available on `PATH`. [Tesseract installation guide](https://tesseract-ocr.github.io/tessdoc/Installation.html)

**Extract receipt details** runs Tesseract locally with a ten-second timeout.
It fills blank fields with clear results and preserves values you already entered.
The parser looks for a labeled total such as **TOTAL** or **AMOUNT DUE** and leaves
conflicting totals or ambiguous dates such as `04/05/2026` blank. If extraction is
unavailable or fails, enter or correct the details by hand. Select an expense and
click **Attach receipt** to save the match.

## Tests

```sh
python -m pytest -q
```

Tests use temporary SQLite databases; they do not touch your budget. Coverage
includes exact Decimal-to-cents conversion and boundaries, CSV validation and row
numbers, invalid-row rollback, repeat and overlapping imports, conflicting IDs
within and across files, category validation and persistence, monthly totals
after recategorization, and aggregate amounts beyond SQLite's SUM limit.
Import preview tests cover mapped dates and amounts, confirmation, file-based IDs,
overlapping statements, and keeping legitimate purchases with identical details.
Import history tests cover overlapping ownership, receipt protection, undo rollback,
refreshed totals, legacy transactions, and re-importing an undone file.
Category budget tests cover saving and removing limits, month isolation, invalid
amounts, zero spending, overspending, and updates after imports and category edits.
Goals tests cover plan shortfalls, category-limit prefill, linked allocations,
recorded contributions, edits, month isolation, and workspace isolation.
Review tests cover single and bulk edits, older months, rule normalization,
replacement, preview and undo, and isolation across workspaces and demo sessions.
Transfer tests cover existing-data migration, duplicate IDs across accounts,
ambiguous suggestions, reporting after linking and unlinking, and receipt-safe undo.
Spending comparison tests cover full and partial date ranges, shorter months,
missing history, transfer exclusion, and account-filtered drill-down subtotals.
Receipt tests cover same-amount expenses, date boundaries, no-match revisions,
image validation, confirmation, attachment persistence, removal, and budget totals.
OCR tests parse synthetic text and simulate local Tesseract output and failures.
The default suite requires no Tesseract installation. To include the image
regression, save the public template locally and run with Tesseract on your
`PATH`. Keep personal receipt photos outside the checkout or in its ignored
`work/` directory. [Grocery receipt template](https://expensesreceipt.com/assets/img/standard-grocery-receipt-template.png?ver=1.231)

```sh
PENNYBOOK_OCR_GROCERY_IMAGE='/absolute/path/to/grocery-template.png' python -m pytest -q
```
Recurring tests cover normalization, exact amounts, distinct dates, cadence
boundaries, false positives, saved decisions, existing-database upgrades, and the
confirmed monthly total. Streamlit tests smoke-test the recurring sample through
import, confirm/dismiss, month changes, re-import, and a new app session.
Upcoming bills tests cover the date window, month-end scheduling, overrides,
manual bill edits, forecast totals, and workspace isolation.

Streamlit AppTest exercises the empty state, sample import, month selection,
metrics, category editing/saving, persistence, repeat imports, and import errors.
These app tests supply sample bytes at the file-uploader boundary because AppTest
cannot drive the native browser file chooser. They execute the real app and
database logic; they do not replace either layer.

### Hosted integration tests

Apply the hosted migrations to a disposable PostgreSQL database. Supply the
restricted app login for that database and run the suite. The integration
tests create synthetic accounts and exercise persistence and cross-account
access checks against PostgreSQL. Use a separate test database from any
personal workspace.

```sh
PENNYBOOK_TEST_POSTGRES_URL='service=pennybook-tests' python -m pytest -q
```

To check the Google integration after configuring the provider, use two
separate browser profiles. Import a synthetic file and attach a sample receipt
in account A. In account B, check that the ledger starts empty and import the
same file. Check that B has its own history and no receipt from A. Sign A out,
restart the app, and sign back in to verify its saved workspace.

## Code layout

```text
app.py                         Streamlit page and display formatting
streamlit_app.py               Hosted sign-in, account navigation, and public demo
budget/importer.py             CSV mapping, validation, and exact cents conversion
budget/database.py             Shared storage operations for imports, accounts, transfers, and reports
budget/sqlite_schema.py        Local schema and existing database upgrades
budget/receipts.py             Receipt field and image validation
budget/receipt_ocr.py          Optional local Tesseract invocation
budget/receipt_text.py         Receipt text parsing
budget/recurring.py            Pure monthly-charge matching rule
budget/bills.py                Date scheduling and upcoming bill forecast
budget/goals.py                Monthly plan and savings goal totals
sample_data/transactions.csv   Synthetic two-month demo
sample_data/portfolio_demo.csv Synthetic ledger with a monthly subscription
sample_data/bank_statement.csv  Synthetic bank-style CSV without transaction IDs
sample_data/checking_payments.csv, credit_card_purchases.csv  Synthetic transfer walkthrough
sample_data/category_rule_followup.csv  Synthetic purchase for the category-rule demo
sample_data/market_receipt.png  Synthetic receipt for the Market expense
sample_data/recurring_transactions.csv  Subscription and false-positive demo
budget/postgres.py             Identity-scoped PostgreSQL storage
migrations/                    Hosted schema and access policies
tests/                        Importer, database, and app tests
```

Financial calculations and displays use integer cents. Decimal is used only when
parsing amounts, with precision sufficient to avoid rounding. The chart uses
dollar coordinates for plotting and labels bars with the exact category totals.
SQL values use bound parameters.

Pennybook is USD-only. Bank connections, exchange-rate conversion, recurring-charge
reminders, other billing intervals, and fuzzy merchant matching are deferred.
