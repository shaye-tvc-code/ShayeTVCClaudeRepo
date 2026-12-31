# Stackers eComm Sales Run Rate

Automated recurring report on Stackers' monthly Shopify sales run rate,
emailed to shaye@vergecollective.com.au.

## What it does

Every **Monday at 5:43am (Australia/Sydney)**, a scheduled Claude session
reflects on the week just finished:

1. Reads the stretch target and forecast live from the "CY27 targets and
   forecast" Google Sheet.
2. Pulls sales, sessions and stock from Shopify, and compares last week and
   the month to date with both figures.
3. Emails the summary to Shaye, cc Colin and Jesse, and posts a note in #verge_sales.

The Tuesday–Friday edition was switched off on 17 Dec 2026. The full spec is
[`docs/shopify-sales-runrate-routine.md`](docs/shopify-sales-runrate-routine.md).

## How it's implemented

This repo holds the **spec**, not application code. The actual work runs as
a scheduled Claude Code trigger (a "Routine") that, on each firing, spins up
a fresh Claude session with the full instructions in
[`docs/shopify-sales-runrate-routine.md`](docs/shopify-sales-runrate-routine.md)
and live access to the Shopify, Google Sheets, Slack and email MCP connectors already authorized
on the account. There's no separate server or script to deploy — updating
the behavior means editing that doc and updating the trigger's prompt to
match.

## Prerequisites / setup

- **Shopify connector must stay authorized.** If it expires, the trigger's
  run will fail to pull sales data. Re-authorize via claude.ai connector
  settings.
- **Targets**: change them in the Google Sheet; the next run picks them up.
  [`config/monthly-sales-targets.json`](config/monthly-sales-targets.json) is
  only used for months before Jan 2027, or if the sheet can't be read.
- **Email delivery**: sends via Superhuman Mail (`create_or_update_draft` +
  `send_draft`), which must stay enabled for the session/chat the trigger
  runs in. Falls back to creating a Gmail draft addressed to
  shaye@vergecollective.com.au if Superhuman's tools aren't available.
