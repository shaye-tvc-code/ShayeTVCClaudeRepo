# Late dispatch sweep (Stackers Australia)

A Claude Code **routine** that finds online orders that missed the Shipping policy promise (dispatch within 2 business days, Melbourne time, holidays from the sheets) and records them in:

| Sheet | Tab | What goes in |
|---|---|---|
| Order Fault Log | Late dispatch | Late orders from every 3PL |
| BTK Service Register | Late dispatch | BTK orders only (shared with BTK). The Register tab is never touched |

It uses your **Shopify** and **Google Sheets** connectors. No service account, API token or secret is needed.

## How it works

- `ROUTINE_PROMPT.md`: the routine's instructions, plus the setup section (schedule, connectors, rollout).
- `sweep.py`: an offline helper (Python standard library only). The routine saves what it reads from Shopify and the sheets into `work/`, and the helper:
  - does the business-day maths (`WORKDAY`/`NETWORKDAYS`, 3PL cut-offs)
  - applies the upsert rules
  - writes the exact sheet edits, each sheet's edits as one all-or-nothing batch, plus an undo batch
  - checks the read-back for formula errors and the BTK B4:B6 counts
  - writes the run log
- `config.json`:
  - `mode`: `dry_run` or `live`
  - the location → 3PL map, cut-offs, sheet IDs, schedule anchor
- `tests/test_sweep.py`: rule tests (`python3 -m pytest late-dispatch-sweep/tests`).
- Logs: `logs/YYYY-MM-DD.txt`, pushed to the `claude/late-dispatch-logs` branch after each run.

## Part-dispatched orders

An order that has had one parcel sent but still has items to come counts as **not yet dispatched** (the customer is still waiting). A late split order's 3PL is the warehouse that still has unsent items (not the one that sent first or is listed first in Shopify); if both still have unsent items, it's recorded under both ("BTK + Precision" in the Fault Log, and it goes in BTK's Service Register). While the row is open, the sweep keeps the Fault Log 3PL (column H) up to date as parcels go out, so an order moves to BTK's register as soon as BTK is the one holding items. When the last parcel goes, an open row gets the last parcel's date. Orders with nothing left to ship keep the original rule: the first parcel's date counts.

## Personalised (monogrammed) orders

Orders tagged **Personalisation** don't use the 2-business-day promise. Precision sends personalised items to the monogrammer once a week, on Wednesday (orders placed before 6:00am Wednesday make that week's batch), and they ship to the customer on the Friday of the same week. So a personalised order is due on that Friday (or the next business day if it's a public holiday), and it's only logged as late if Shopify shows no fulfilment by then. In the Fault Log such a row has the batch Friday as a date in Due by (D), Business days over promise (G) counted from that Friday, and a note in L. Settings: `personalisation` in `config.json`. A split order (some items from BTK) gets the batch date for the whole order.

## Rules it never breaks

- The BTK Service Register (shared with BTK) never mentions Precision, New3PL or any other 3PL. Precision orders never go in it, it has no 3PL column, and the helper stops the run if a planned write, or the sheet itself, contains a term from `btk_register.never_mention` in `config.json`.
- It never deletes rows. A cancelled order gets "Cancelled in Shopify [date]" in the Fault Log notes, only if they're blank.
- It never changes Notes / follow-up (Fault Log L), BTK comment (BTK J), or a Status a person set to "2. Raised with 3PL", "3. Customer contacted" or "5. Closed".
- Statuses it writes come from `statuses` in `config.json`. The Fault Log dropdown is numbered ("1. Open – overdue", "4. Dispatched late"); the BTK tab uses "Not yet dispatched" and "Dispatched late". When it checks whether a row is still open it ignores the leading number, so old "Open – overdue" rows are still recognised.
- It works by column position, not header name. Fault Log: writes A–L only, reads holidays from N; column M ("Customer context (Viktor)") is never read for logic or written. BTK: writes A–J only, reads holidays from L. Never insert or move columns in either "Late dispatch" tab.
- It writes dates as real dates and the order time as a real time, copying the format and dropdown of the row above.

## Try the helper by hand

With `work/` filled by a routine run (or by you):
```bash
python3 late-dispatch-sweep/sweep.py should-run
python3 late-dispatch-sweep/sweep.py plan                    # prints the plan; never writes to Google
python3 late-dispatch-sweep/sweep.py plan --today 2026-11-10 # "what would that day's run do"
```

## Not in scope yet

Precision's own SLA as a separate late test. There's a `TODO(precision-sla)` in `evaluate()`. The cut-off columns already show how much of each delay sits with the 3PL.
