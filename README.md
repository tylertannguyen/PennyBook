# Pennybook

A local, single-user budgeting app built with Python, Streamlit, and SQLite.
Import transactions, assign categories, set monthly spending limits, review
likely monthly charges, and match receipt images to expenses.

![Pennybook Overview with synthetic December spending and category budgets](docs/overview.png)

## Setup and run

Use Python 3.11 or newer and run the setup from the repository root. The
release walkthrough was checked on macOS with Python 3.14.2 and Streamlit 1.69.0.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
```

Launch Pennybook from the repository root so Streamlit loads `.streamlit/config.toml`.

```sh
python -m streamlit run app.py
```

Open [http://127.0.0.1:8501](http://127.0.0.1:8501). Stop the server with Ctrl+C.
For normal use without pytest, install `requirements.txt` instead.
Streamlit binds to your own computer and usage telemetry is disabled.

The app creates `data/budget.sqlite3` alongside `app.py`. Transactions, import
history, category edits, monthly limits, recurring decisions, and receipt
attachments persist across restarts. Keep personal CSVs and receipt photos
outside the checkout or in its ignored `work/` folder. The `data/` folder is
ignored. Back up the SQLite file while the app is stopped.

## Two-minute demo

Launch with a fresh demo database path. Overview shows **Demo data** with this command.
The included CSVs and receipt image are synthetic.

```sh
BUDGET_DEMO=1 BUDGET_DB_PATH=data/portfolio-demo.sqlite3 python -m streamlit run app.py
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
- When you map an ID column, every row must have a stable, nonblank ID. IDs and
  descriptions retain their exact text, including surrounding whitespace. The
  app reserves `pennybook-file:` for IDs it generates.
- Amounts accept an optional `+` or `-`, digits, and optionally one or two decimal
  places: `42`, `+42.5`, `-42.75`. Do not include currency symbols, commas,
  surrounding whitespace, scientific notation, or more than two decimal places.
  Each amount must fit SQLite's signed 64-bit integer cents range:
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

An existing ID is skipped when its date, exact description, and amount in cents
match. For example, `1.0` and `1.00` represent the same amount. Identical rows
with the same ID within an upload also count as skipped. Changed details under
the same ID block the whole import and show both versions.

With **No ID column**, the app generates IDs from the exact file bytes and each
row's starting line number. Repeating the same file skips its previously saved
rows. Across different files, rows with a matching date, amount, and description
after ignoring case and extra whitespace are flagged as **Possible duplicate**.
Select any matches you recognize in **Possible duplicates to skip**. The app
keeps unselected matches, including legitimate repeat purchases. A row you
chose to skip is available for review again on a later upload.

Click **Confirm import** after reviewing the counts. The app saves the chosen
rows together in one SQLite transaction, preserves existing categories, and
reports the added and skipped counts. Changes to the file or its settings require
a new preview.

## Import history and undo

**Import History** in Transactions shows each confirmed CSV’s filename, import
time in UTC, and added and skipped counts. Transactions saved before import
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
details** before reviewing the import again.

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
image and its link in the local SQLite database.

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

Streamlit AppTest exercises the empty state, sample import, month selection,
metrics, category editing/saving, persistence, repeat imports, and import errors.
These app tests supply sample bytes at the file-uploader boundary because AppTest
cannot drive the native browser file chooser. They execute the real app and
database logic; they do not replace either layer.

## Code layout

```text
app.py                         Streamlit page and display formatting
budget/importer.py             CSV mapping, validation, and exact cents conversion
budget/database.py             SQLite storage, imports, categories, budgets, and receipts
budget/receipts.py             Receipt field and image validation
budget/receipt_ocr.py          Optional local Tesseract invocation
budget/receipt_text.py         Receipt text parsing
budget/recurring.py            Pure monthly-charge matching rule
sample_data/transactions.csv   Synthetic two-month demo
sample_data/portfolio_demo.csv Synthetic ledger with a monthly subscription
sample_data/bank_statement.csv  Synthetic bank-style CSV without transaction IDs
sample_data/market_receipt.png  Synthetic receipt for the Market expense
sample_data/recurring_transactions.csv  Subscription and false-positive demo
tests/                        Importer, database, and app tests
```

Financial calculations and displays use integer cents. Decimal is used only when
parsing amounts, with precision sufficient to avoid rounding. The chart uses
dollar coordinates for plotting and labels bars with the exact category totals.
SQL values use bound parameters.

Pennybook is local, single-user, and USD-only. Bank connections, accounts,
exchange-rate conversion, recurring-charge reminders, other billing intervals,
and fuzzy merchant matching are deferred.
