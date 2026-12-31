# Routine: Stackers eComm Sales Run Rate

This is the full spec for the scheduled task "Stackers Sales Run Rate –
Weekly (Mon-Sun)" (`trig_01MnEpZd4vau2NeS1FT4Jceh`). The task's prompt holds
its own copy, so a change goes in both places. Edit the prompt in place with
`update_trigger`; don't delete and recreate the task.

Plain-English explainer: the "Stackers Sales Run Rate" tab of the Google Doc
"Routines and Automations" (internal, never share with BTK):
https://docs.google.com/document/d/1ONyBG2WuVbE0WP13OhEEGIhaj01A9Ie7CfTR_jOxaos/edit .
**Whenever this routine or its config changes, update that tab and its "Last
updated" date.**

## Schedule

One task: Mondays, 5:43am Australia/Sydney (scheduled in Sydney time, so
daylight saving is automatic). The Tuesday–Friday edition was switched off on
17 Dec 2026.

The report reflects on the previous week: the Monday–Sunday that ended
yesterday. The **report month** is the month containing that Sunday. When the
1st is a Monday, the report covers the full month just finished, not the new
one. Month-to-date runs from the 1st of the report month through that Sunday.

## Inputs

- **Net sales**: from Shopify, via ShopifyQL run through the Shopify
  connector's `graphql_query` tool, e.g.
  `{ shopifyqlQuery(query: "FROM sales SHOW net_sales, orders SINCE 2026-12-01 UNTIL 2026-12-07") { tableData { columns { name } rows } parseErrors } }`.
  The connector no longer has `run-analytics-query` or
  `get-inventory-levels`; don't look for them. Use `net_sales` semantics
  (gross sales minus discounts, returns, and refunds), not gross sales.
- **Targets**: read live, on every run, from the "CY27 targets and forecast"
  Google Sheet `1gJcbC65KvdJAOQDdyjxcbpwS_RBLnDOA3HQ2qPa1KAM`, tab `Sheet1`,
  range `A1:T40`. Never reuse figures from an earlier run. Find rows by their
  column B labels, because rows can move:
  - **Stretch target**: the row starting "eComm" under "STRETCH TARGETS".
  - **Forecast**: the row "eComm" under "Forecast per run rate" (not the
    annual figure under "RUN RATE AS AT").
  - Month columns: C–N are Jan–Dec 2027, O–T are Jan–Jun 2028. Check the
    month name in that block's header row matches.
  - Ignore the Wholesale rows. Never write to this sheet. C2 is its "Last
    updated" date; quote it in the email if it's filled in.
  - **Re-read the two figures immediately before sending.** If either
    changed, recalculate and update the email first.
- **Months before Jan 2027, or if the sheet can't be read after one retry**:
  use `config/monthly-sales-targets.json` in this repo, keyed `YYYY-MM`. It
  has no forecast, so report the target only and say in the email and Slack
  note that the sheet wasn't used. If there's no figure at all, say so and
  skip the target maths. Never guess.
- **Top products / AOV / inventory**: ShopifyQL via `graphql_query`
  (`shopifyqlQuery`) for sales; stock from `graphql_query` on
  `productVariants` (`inventoryQuantity`).
- **Weekly Health Check (Step 5)**: Shopify sales and sessions, the Order
  Fault Log (Google Sheets spreadsheet `1B09oeIVXPdwKuBtc4UsSeF5_K5z_czdDgh7gUMw7xGk`,
  "Late dispatch" tab), Klaviyo (email-attributed revenue), and Meta Ads
  (account `2379700205613473`). Its targets and 2026 baselines are read live
  from the **"Health check targets"** tab of the targets sheet above
  (`A1:M40`). That tab is the only source of truth: never keep a copy here.

## Step 1 — 📈 Run Rate

Lead with the previous week, then the month to date. Compare each with
**both** the forecast and the stretch target:

- **Last week** (state the Mon–Sun dates): net sales against the week's share
  of each figure. The share is the sum over the 7 days of that day's monthly
  figure ÷ days in that month, so a week spanning two months uses each
  month's own figures. If a month has no forecast (before Jan 2027), give the
  forecast comparison only for the days that have one, and say so.
- **Month to date**: net sales against on-pace-to-date for each figure,
  `figure * (days_elapsed / days_in_month)`.

Show these, and the projected month-end from Steps 2 and 3, in one table: rows
for last week, month to date and full month; columns for sales, run rate and
stretch target, with 🏆 or ⚠️ and the amount and % ahead or behind in each cell.
Quote the annual run rate under the table. Always name the figure ("the
$96,000 stretch target", "the $52,720 forecast"), never just "target".

Everything is reported on one basis: net sales, ex GST, after discounts and
returns, **before shipping charged**. The sheet's targets and run rate use the
same basis. Never add shipping.

## Steps 2 and 3 — 🏆 Beating it? / ⚠️ Falling short?

Projected month-end = `cumulative_to_date / days_elapsed * days_in_month`.
Judge it against the forecast and the stretch target **separately**:

- **🏆 Are we going to beat it?** Each figure the projection meets or exceeds,
  with the surplus (amount and %).
- **⚠️ Are we going to fall short?** Each figure it misses, with the shortfall
  (amount and %) and the daily net sales needed for the rest of the month:
  `(figure - cumulative_to_date) / days_remaining`. If no days remain, report
  the final result instead.

Both sections appear when the results differ (for example, beating the
forecast but short of the stretch target). Leave out an empty section. The
stretch target is deliberately ambitious, so missing it while meeting the
forecast is not a bad result; say so plainly. With fewer than 7 days elapsed,
say the projection is early and likely to move.

## Step 4 — 🔍 Emerging Patterns

"This week" means the Monday–Sunday period immediately before the run, i.e.
last Monday through yesterday. Worked example: for the report delivered Monday
13 July, that is Monday 6 July through Sunday 12 July (inclusive). Frame the
section as a weekly recap and state the date range explicitly; it may differ
from the month-to-date range in the email subject.

Cover:
- Top selling products (by net sales and/or units) over the window.
- Flag any product that is normally a top seller (appears in the trailing
  30-day or prior-month top sellers list) but is out of stock — check `inventoryQuantity`
  on its variants via `graphql_query`.
- Note if a usually-top-selling product has slowed (lower rank or velocity
  vs. its trailing baseline).
- Compare average order value (AOV = net sales / order count) for the
  window against a trailing baseline (e.g. trailing 30 days) and comment
  on whether it's up, down, or flat.

## Step 5 — 📊 Weekly Health Check

**Window**: the same Monday–Sunday week as Step 4.

**Output**: one HTML table, then up to 3 one-line flags for the biggest
misses against target. Keep commentary for Step 4 — this section doesn't
editorialize beyond those flags.

**Table columns**: Measure | This week | Target | Normal month | Peak | vs
target (✅ met / ⚠️ missed / – no target)

**Targets and baselines**: read the "Health check targets" tab on every run,
finding rows by their column A labels. Section 2 lists the 16 measures, in
report order, with the target, which direction is better, and the "Normal
month" and "Peak" baselines. Where Target says "By month, above" (orders per
day, net sales per day, average order value), use section 1:
- Take the column for each day's month and average over the 7 days, so a week
  spanning two months uses both. For average order value, use the month
  containing the Sunday.
- Judge orders and net sales per day against the **run rate** rows. Show the
  stretch figure in brackets after the target.

If the tab can't be read, show this week's figures with "n/a" targets and say
so. Never reuse old targets.

**Order counts**: customer orders only. Add this to every sales query in this
step: `WHERE sales_channel NOT IN ('Draft Orders', 'Viktor read-write',
'Shopify Mobile for Android', 'SparkLayer Wholesale')`. It leaves out free
replacements, which would otherwise lower order value and count as returning
customers.

**Rows** (how to work out "This week"):

1. **Orders per day** — customer orders ÷ 7.
2. **Best day this week** — highest day's customer orders, and its date.
3. **Net sales per day** — net_sales ÷ 7.
4. **Visits per day** — sessions ÷ 7.
5. **Conversion, overall** — conversion_rate WHERE session_device_type IN
   ('mobile', 'desktop', 'tablet').
6. **Conversion, mobile** — session_device_type = 'mobile'.
7. **Visits that added to cart** — sessions_with_cart_additions ÷ sessions.
8. **Visits that reached checkout** — sessions_that_reached_checkout ÷
    sessions.
9. **Checkouts completed** — sessions_that_completed_checkout ÷
    sessions_that_reached_checkout.
10. **Average order value** — net_sales ÷ customer orders. Never use
    total_sales, which includes GST and shipping.
11. **Items per order** — quantity_ordered ÷ customer orders.
12. **Returning customers, % of orders** — GROUP BY
    new_or_returning_customer.
13. **Dispatched within 2 business days** — Order Fault Log, see DISPATCH.
14. **Refunds, % of gross sales** — −sales_reversals ÷ gross_sales.
15. **Email share of sales** — Klaviyo: email-attributed revenue (flows +
    campaigns) ÷ total placed-order revenue.
16. **Meta ad spend and return** — account level: amount_spent and
    purchase_roas.

Visits by source and desktop conversion are left out at Shaye's request.

**DISPATCH (row 13)**: read the "Late dispatch" tab of the Order Fault Log
(spreadsheet `1B09oeIVXPdwKuBtc4UsSeF5_K5z_czdDgh7gUMw7xGk`).
- Count rows whose "Due by (2 business days)" date falls in the week and
  whose Status is "4. Dispatched late" or "1. Open – overdue".
- Leave out personalised orders (any row whose notes say "Personalised
  order") and any row with Status "5. Closed".
- On time % = 1 − (late count ÷ the week's Online Store orders from
  Shopify).
- Show BTK and Precision separately in brackets.
- Precision marks orders fulfilled in Shopify about 2 days after they
  actually leave. If a row's notes give an earlier actual dispatch date,
  use that date instead of the Shopify fulfillment date.

**Notes under the table** (one line each, only when they apply):
- Klaviyo and Meta both credit themselves generously and overlap with each
  other. Don't add the two together.
- If a source can't be reached (Klaviyo, Meta, or the fault log), show
  "n/a – [source] unavailable" in that row and carry on. Only send the
  failure-notification email (see Failure handling below) if Shopify itself
  fails — a single secondary source being unreachable is not a run failure.

## Output: email

Send (or draft, if no send-capable email connector is available).

Formatting conventions:
- Open with: `⭐ Stackers eComm Sales run rate – [date range]` (date range =
  the month-to-date range covered, e.g. "1–15 July 2026").
- `---` dividers between sections.
- **Bold headers** for each section, each prefixed with its emoji
  (📈 Run Rate, 🏆 target-beat section, ⚠️ target-shortfall section,
  🔍 Emerging Patterns, 📊 Weekly Health Check).
- Use these emojis consistently throughout the body wherever referencing
  that section's topic, not just in headers.
- Close with something in the spirit of "Let's get after it! 🚀" — vary the
  sign-off to reflect the day's actual outcome (e.g. more subdued/rallying
  if behind pace, more celebratory if ahead).

## Recipients

- To `shaye@vergecollective.com.au`, cc `colin@vergecollective.com.au` and
  `jesse.o@oozestudios.com.au`. Colin was added back on 31 Dec 2026.

## Delivery mechanism

1. **Primary: Superhuman Mail.** Call `create_or_update_draft` with
   `type: "new"`, the recipients from above, the subject line
   from above, and `body` set to the exact HTML-formatted report (use the
   `body` field, not `instructions`, so the AI writer doesn't rewrite the
   tone/formatting — dividers, bold headers, and emoji placement must be
   exact). Then call `send_draft` with the returned `draft_id` to actually
   send it. Both the Shopify and Superhuman Mail connectors are configured
   to always allow their respective actions (analytics queries; draft
   creation and sending) without a manual approval prompt.
2. **Fallback: Gmail draft.** If Superhuman Mail's tools aren't available
   in the session, create a Gmail draft (`mcp__Gmail__create_draft`) to
   the same recipients as above with the same subject and body, and note
   in the session output that it was drafted, not sent, and why (Gmail's
   connector here has no send action).

## Failure handling

These are unattended, scheduled runs — nobody is watching the session
output, so a run that just stops and reports failure only in the
transcript is invisible to Shaye. The email inbox is the only channel
that reliably reaches her, so any genuine failure must be reported there,
not just left in the session.

If the run cannot be completed for any reason — Shopify authorization has
expired, a required tool remains unavailable after a reasonable retry, the
session gets interrupted or restarted mid-run, the monthly target is
missing (see Inputs above; this one still sends the rest of the report,
just without target-relative math), or any other blocker — do not
fabricate numbers to fill the gap. Instead:

1. Report only what could actually be verified; state plainly what
   couldn't be completed and why.
2. Send a short failure-notification email **to `shaye@vergecollective.com.au`
   only** (no cc), via the same
   delivery mechanism above (Superhuman primary, Gmail draft fallback).
   Subject: `⚠️ Stackers eComm Sales run rate – run failed ([date])`.
   Body: what was attempted, what specifically failed (e.g. "Shopify
   authorization appears expired", "the GitHub repo could not be read
   after retrying", "the session was interrupted before the report could
   be sent"), and whether any partial data was gathered.
3. This applies even if the failure happens partway through — e.g. the
   numbers were fully computed but the send itself failed, or a draft was
   created but never sent. Send the failure email rather than leaving the
   run silently incomplete.
4. Exception: don't send a failure email for something that resolved on
   its own within the same run after a normal retry (e.g. a transient MCP
   disconnect that reconnected a moment later) — only for a genuine
   blocker that actually prevented the report from being delivered.

## Slack note

The last step of every run, success or failure: the task itself posts one
message to #verge_sales (`C0CR93K5W5P`) with `slack_send_message`. Don't rely
on the scheduled task's built-in Slack notification. Say whether the email was
sent, give the week and month-to-date results against forecast and stretch,
list any action needed, and end with links to the targets sheet, the manager
chat and the routine. The exact wording and links are in the task's prompt.
This repo is public, so keep the manager chat link out of it. If Slack fails,
retry once, then say "Slack not posted: [reason]" in the final output.
