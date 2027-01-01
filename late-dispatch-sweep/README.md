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

Orders tagged **Personalisation** have a customer promise of 7–13 business days. The sweep uses **13 business days from the original order date** (Melbourne), not counting weekends, the Victorian public holidays in `vic_public_holidays` in `config.json`, or the yearly close-down (below). Missing official holidays are added to each sheet's holiday column; dates already there are kept, and the close-down is not written there (the column is the public-holiday calendar). A holiday not yet confirmed officially (the 2027 Friday before the AFL Grand Final) sits in `unconfirmed_holidays`: it is flagged every run and not counted until it is confirmed and moved into `vic_public_holidays`.

**Yearly close-down.** The warehouses and AusCraft close every year from 23 Dec until the first working Monday in January (a Monday that's a public holiday doesn't count: in 2028 they reopen Mon 10 Jan because Mon 3 Jan is New Year's Day observed). Those days aren't business days for **any** order, standard or personalised. Set in `shutdown` in `config.json`; it's worked out for every year whose January holidays are in `vic_public_holidays`, so add each new year's holidays there.

- **A handover is not dispatch.** Shopify marks a personalised parcel fulfilled when its label is made, which is when it's handed to AusCraft, often days before it's posted. A parcel that goes through AusCraft (it holds a "Personalised …" item, or has an AusCraft label, tracking starting `39GK`) counts as dispatched only at its **first carrier scan**. Parcels a warehouse sent straight to the customer count on their fulfilment date, as for standard orders. If Shopify cancelled a fulfilment after the parcel was posted and recorded it again without tracking, the cancelled record's scans count.
- **A missing scan isn't proof.** Carrier scans are one kind of evidence. Confirmed customer receipt (in correspondence) and recorded dispatch evidence count too. When the only sign a personalised order is outstanding is a missing scan, the sweep doesn't add or reopen a row: it lists the order under `NEEDS A PERSON` so someone can check column M and the customer conversation. The same applies when column M mentions receipt or delivery.
- **Reviewed decisions stick.** `reviewed_orders` in `config.json` records source-backed decisions: order numbers (original and replacements), `on_time` or `late`, the evidence date and the source reference (e.g. a Gorgias ticket and message id; never a customer name). An order recorded there is judged from that evidence for its whole chain, so a later sweep never adds it back as open. Example: #5796 with replacement #6051. The customer confirmed receipt of both full sets on 13 Dec 2026, before the 16 Dec deadline, though neither parcel has a carrier scan.
- **Every item counts.** A personalised order is dispatched when nothing is left unsent and every AusCraft parcel has been scanned: the date is the last parcel's.
- **Replacements don't restart the clock.** Replacement orders are linked to the original through order notes ("Replacement order for 5655", "Previous order #5318", "got replacement order #5554", "moved to #6575", or a `REPLACEMENT` tag with the original's number). The chain keeps the original's purchase date and is dispatched only when every order in it is. It gets one row, under the original; a replacement's existing row shows the original's deadline as a fixed date.
- **Rows.** A personalised row is **removed** when the order was dispatched within 13 business days or isn't overdue yet, unless people have written on it (Notes that aren't the sweep's own, column M, BTK's comment, or a Status of "Raised with 3PL" / "Customer contacted"): then it's kept and listed for review. Genuinely late rows are kept and corrected: Due by becomes `WORKDAY(A,13,FILTER(N,ISNUMBER(N)))` (A = Order date), the dispatch date and days late follow the rules above, and the Status and the sweep's own note are updated.
- **BTK Service Register.** It measures BTK: for a personalised order, BTK's part is done when BTK sent or handed over its last item, judged against the same 13-business-day deadline. Whether AusCraft has posted it is tracked in the internal Fault Log only. The register never names Precision, New3PL or AusCraft.
- **Switch.** `personalisation.writes_enabled` in `config.json`. While it's `false`, the plan lists every personalised change but writes none of it.
- `python3 late-dispatch-sweep/sweep.py explain <orders>` shows how an order was judged.

## Fault Log layout

Row 1 is metadata (A1 "Last updated", B1 the time with timezone, C1 "Updated by", D1 who), row 2 the headings, data from row 3. Column A is **Order date**, column B **Order number** with its verified Shopify order link; C:N are unchanged (M "Customer context (Viktor)", N "VIC public holidays"). The helper finds the headings row and the A/B order from the sheet and stops if they moved. Existing links are never changed. An order number without a link gets one only from the id Shopify returns for that order (`work/order_ids.json`), and verify checks every link survived. After a verified write, B1/D1 are stamped with the real time and "Claude". The BTK register keeps its own layout.

## BTK stopped dispatching (2 Jan 2027)

From `btk_register.dispatch_ended` in `config.json`, only Precision dispatches. BTK's Service Register is closed out: no new rows are added, but its existing rows keep updating (dispatch dates, status, the "status as at" date) until each is resolved. Any order that still has items assigned to BTK gets a note in the Fault Log ("BTK no longer dispatches …: move to Precision in Shopify", only if the Notes cell is blank) and is listed in the run log; it's still tracked as late in the Fault Log.

## Rules it never breaks

- The BTK Service Register (shared with BTK) never mentions Precision, New3PL or any other 3PL. Precision orders never go in it, it has no 3PL column, and the helper stops the run if a planned write, or the sheet itself, contains a term from `btk_register.never_mention` in `config.json`.
- It never deletes rows, except personalised rows that turned out not to be late (see above). Removal only shifts columns A–M (BTK: A–K) up, so the holiday column never moves, and is undone exactly from a snapshot if a run fails. A cancelled order gets "Cancelled in Shopify [date]" in the Fault Log notes, only if they're blank.
- It never changes Notes / follow-up (Fault Log L), BTK comment (BTK J), or a Status a person set to "2. Raised with 3PL", "3. Customer contacted" or "5. Closed".
- Statuses it writes come from `statuses` in `config.json`. The Fault Log dropdown is numbered ("1. Open – overdue", "4. Dispatched late"); the BTK tab uses "Not yet dispatched" and "Dispatched late". When it checks whether a row is still open it ignores the leading number, so old "Open – overdue" rows are still recognised.
- It works by column position, and checks the headings first. The Fault Log has a last-updated/by row (row 1) above its headings (row 2); the sweep finds the headings row itself and stops if the headings of the columns it uses have moved. Its holiday reference is `FILTER($N$3:$N,ISNUMBER($N$3:$N))`, so a text cell in N can't break the formulas, and any holiday cell holding text (even "") is cleared to a truly blank cell. After a verified write it sets B1 to the update time with timezone and D1 to "Claude" (the BTK register has no such row and isn't stamped). Verify also checks that rows 1–2 and column M are unchanged. New rows don't inherit the row above's Shopify order link. Fault Log: writes A–L only, reads holidays from N; column M ("Customer context (Viktor)") is never read for logic or written. BTK: writes A–J only, reads holidays from L. Never insert or move columns in either "Late dispatch" tab.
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
