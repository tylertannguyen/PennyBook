# Pennybook design

## Direction

Pennybook puts monthly numbers first. Use a quiet sidebar, a consistent page header, and one primary action per view. Keep the layout in Streamlit and navigate to sections on the same page so filters and demo sessions carry through. [Actual Budget](https://github.com/actualbudget/actual/blob/master/DESIGN.md) · [Ledger](https://designmd.in/d/ledger)

## Visual rules

Set the palette, system sans-serif font, and thin widget, sidebar, and table borders in `.streamlit/config.toml`. Use regular-weight 24 px page titles and a 32 px landing headline. Set body text at 16 px, labels at 15 px, and captions at 14 px. Keep tabular digits for amounts.

Use keyed containers and a 3, 8, 16, and 23 px spacing scale. Use 8 px for related controls, 16 px inside cards, and 23 px between major groups. Primary buttons use the blue fill, 16 px medium-weight text, 8 px corners, and a 48 px minimum height. Secondary buttons use a light outline, 4 px corners, and a 47 px minimum height. Use compact ghost buttons for low-emphasis actions.

| Color | Hex | Use |
| --- | --- | --- |
| Canvas | `#F6F8FA` | Page background |
| Surface | `#FFFFFF` | Sidebar, cards, and forms |
| Text | `#17212E` | Headings, labels, and amounts |
| Border | `#DCE2EA` | Dividers and outlines |
| Blue | `#2457D6` | Primary actions, links, and selected controls |

Use red with explicit text for errors and shortfalls, such as “$42 over budget.” Keep ordinary expenses in the text color.

Show keyboard focus immediately with a 2 px blue outline and a 2 px offset. Put the ring around the visible control for inputs, checkboxes, and the ledger.

## Page layouts

- **Overview** pairs the heading with the month selector and **Needs Review**. Use **Import CSV** as the first-run action. Show credits, spending, and net cash flow in one strip, followed by budget progress and a spending chart sorted by amount with USD labels. Stack the panels in that order on narrow screens.
- **Transactions** puts search, category and account filters, and **Import CSV** above the ledger. Keep **Review uncategorized**, its bulk action, and category edits by the table. Use Date, Description, Account, Category, and Amount. Right-align signed USD amounts, label confirmed transfers, and keep transaction IDs in details.
- **Goals**, **Recurring Charges**, and **Receipts** stay in the sidebar. Goals show planned amounts and recorded progress. Recurring Charges shows confirmed charges before forecasts and suggestions. Receipts pair the preview with editable details and require match confirmation.
- Use `cubic-bezier(0.4, 0, 0.2, 1)` for motion. Give control color changes 150 ms, dropdowns and section entrances 240 ms, and the sidebar 320 ms. Fade and raise the incoming Overview or Transactions body 6 px on a view change. Keep the sidebar and header still during navigation. Scrolling, revisiting the active view, filtering, and saving leave the entrance idle.
- With reduced motion, use a 100 ms opacity-only fade for section entrances and dropdowns. Sidebar movement and control color changes become instant.

## States and data behavior

- Keep the selected month and account when opening Transactions from a spending breakdown. Apply its category and show the matching ledger rows. Move keyboard focus to the destination heading.
- Keep amounts in integer cents. Show spending as a positive magnitude in summaries and exclude confirmed transfers. Keep planned amounts and goal contributions separate from actual totals. Give each demo its own workspace.
- Budget rows say “$250 spent of $300 · $50 left” or “$342 spent of $300 · $42 over budget.” Cap the fill at 100%. Distinguish zero spending, an empty month, and “No budget set.” Offer **Set limit** and keep **Demo data** visible in demos.
- Keep CSV preview, row errors, duplicate review, and import confirmation. Keep manual receipt entry available when OCR fails and explain a missing match.

## Review checklist

- [ ] At 1440 px and 390 px, check the totals, amount alignment, chart labels, and the ledger’s internal horizontal scroll with synthetic data.
- [ ] Check budgets within limit, over limit, at zero spending, and without a limit.
- [ ] Use Tab and Enter to navigate. Check visible focus, month and account carryover, and the category review actions.
- [ ] Check one 240 ms entrance on a view change, zero entrances on data reruns, and a 100 ms opacity-only fade with reduced motion.
