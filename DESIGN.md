# Pennybook design

## Direction

Pennybook is a light, modern budgeting website for reviewing spending, setting monthly limits, and checking recurring charges. Put numbers first with flat surfaces, clear headings, and plain language. Keep it browser-only with Streamlit. Local mode uses SQLite, and hosted personal workspaces use PostgreSQL.

Pennybook runs on one Streamlit page. Overview, Transactions, Recurring Charges, and Receipts use the palette below. Reuse existing components and draw on both references for compact tables, readable status, and quiet surfaces. [Actual Budget](https://github.com/actualbudget/actual/blob/master/DESIGN.md) · [Ledger](https://designmd.in/d/ledger)

## Visual rules

| Color | Hex | Use |
| --- | --- | --- |
| Canvas | `#F6F8FA` | Page background |
| Surface | `#FFFFFF` | Tables, charts, and forms |
| Text | `#17212E` | Headings, labels, and amounts |
| Border | `#DCE2EA` | Thin dividers and outlines |
| Action blue | `#2457D6` | Primary actions and selected controls only |

Use Inter or system sans-serif, thin borders, and spacing steps of 8, 16, 24, and 32 px. Use red for errors and over-budget labels, paired with text. Keep ordinary expenses in the default text color.

## Page layouts

- **Hosted landing** offers **Continue with Google** and **Try the demo**. After sign-in, show the account and **Sign out** in the sidebar and open Overview.
- **Overview** starts with the title and month selector (latest month with data by default), then one strip for **Credits**, **Spending**, and **Net cash flow** separated by thin dividers. Follow with category spending and budget progress. Sort bars by descending spending and label each with its dollar value. Stack the two sections on narrow screens and keep controls visible.
- **Transactions** centers on the ledger, Pennybook’s signature component. Use compact **Date**, **Description**, **Account**, **Category**, and **Amount** columns with thin row dividers. Label linked transfers in the ledger. Keep amounts signed and right-aligned, with tabular digits where supported and consistent USD formatting. Show spending as a positive magnitude in summaries. Put **Import CSV** by filters, duplicate review and category edits by the ledger, and IDs in transaction details.
- **Recurring Charges** puts the confirmed monthly estimate first, followed by **Upcoming Bills** with a 30-day total and a compact ledger that identifies each bill as Manual or Estimated. Suggestions have **Confirm** and **Dismiss** actions.
- **Receipts** places the preview beside editable fields on wide screens and stacks them on narrow screens. Confirm the selected match before attaching.

## States and data behavior

- Budget rows read “$250 spent of $300 · $50 left” or “$342 spent of $300 · $42 over budget.” Cap fill at 100% and show the full amount spent. Show “$0 spent” for zero spending.
- Before the first local import, show **Import CSV**. In an empty personal workspace, offer **Import a bank statement** and **Skip setup** while keeping all views available. Keep the selector above “No transactions this month.” Pair “No budget set” with **Set limit**. Show **Demo data** whenever the dedicated demo database is active.
- Block invalid imports with CSV row numbers and reasons. Flag possible duplicates for review and let users choose what to skip. Show import counts and saved messages.
- Explain OCR failures and offer manual entry. When a receipt has no match, ask users to check the date and total.

Keep USD calculations in integer cents. Spending uses expenses, credits include refunds, and net is credits minus spending. Keep confirmed transfers visible in the ledger and exclude both sides from spending, credits, budgets, and recurring suggestions. Limits stay monthly and estimates count only confirmed recurring charges. Preserve import confirmation and deduplicate by transaction ID or file hash and row number within each account. Keep hosted sample data in a separate temporary workspace for each demo session. Local demos use a separate `BUDGET_DB_PATH`.

## Review checklist

Review **Overview first** at **1440 px** and **390 px** with `sample_data/transactions.csv` in the demo database. In December, check Groceries within limit (Market, $100 limit), Dining over limit (Dinner, $16.20 limit), Travel at zero (no expenses, $50 limit), and Shopping without a limit (Book shop).

- [ ] The month and all three totals are easy to find, and amounts align.
- [ ] Status is readable without color, and chart labels are legible.
- [ ] At 390 px, sections stack, controls fit, and amounts stay readable. Any horizontal scrolling stays inside the transaction table.
