# Routine: late dispatch sweep (Stackers Australia)

## Setup (for the human creating the routine; the routine ignores this section)

- Repo: https://github.com/shaye-tvc-code/ShayeTVCClaudeRepo, files in `late-dispatch-sweep/`. They must be on the default branch, because scheduled runs check that out.
- Connectors on the routine: **Shopify** and **Google Sheets**. Remove all others. No service account, API token or secret is needed: the routine reads and writes as you, through the connectors.
- Schedule: `CRON_TZ=Australia/Melbourne 0 7 * * *` (every day at 7:00am Melbourne; daylight saving is handled). The routine skips every other day by itself (see step 1), so it does the work every second day.
- Prompt: `Read late-dispatch-sweep/ROUTINE_PROMPT.md and follow the Routine section.`
- Mode: `mode` in `late-dispatch-sweep/config.json` is `live` (writes to the sheets). Set it to `dry_run` to read and log without writing.
- Plain-English explainer for the team: the "Late Dispatch Sweep" tab of the Google Doc "Routines and Automations" (internal, never share with BTK): https://docs.google.com/document/d/1ONyBG2WuVbE0WP13OhEEGIhaj01A9Ie7CfTR_jOxaos/edit . **Whenever this routine or its config changes, update that tab in place (same link) and its "Last updated" date.**
- Pause: open the routine and turn it off (or set `mode` to `dry_run` to keep the logs without writing).
- BTK stopped dispatching on `btk_register.dispatch_ended` (2 Jan 2027): from then the BTK Service Register takes no new rows (its open rows still update), and orders with items still assigned to BTK are flagged in the Fault Log for moving to Precision.
- Holidays and close-down: each year, add the next year's Victorian public holidays to `vic_public_holidays` in `config.json`. The yearly close-down (23 Dec to the first working Monday in January, `shutdown`) is worked out from that list and written into both sheets' holiday columns with the public holidays.
- Personalised orders: `personalisation.writes_enabled` in `config.json`. While it is `false`, the plan shows every personalised-order change (removals, corrections, new rows, public holidays to add) but none of it is written; standard orders are written as normal. Set it to `true` once the dry run has been checked.

---

# Routine

Work from the repository root. `H` below means `python3 late-dispatch-sweep/sweep.py`. It is an offline helper: it never contacts Shopify or Google, so all reading and writing is done by you through the connectors, exactly as described here.

## Hard rules

- Shopify is **read only**: use only `graphql_query`. Never call a mutation.
- In Google Sheets, write only with `update_spreadsheet`, and only with the request files `H plan` produces, copied exactly. Never edit those files, never write any other cell, never touch the "Register" tab or any tab other than "Late dispatch".
- Don't print anything that looks like a token or credential.
- The BTK Service Register is shared with BTK. Never write any mention of Precision, New3PL, AusCraft or any other provider to it (the helper also refuses to plan or verify one; see `never_mention` in `config.json`). If `H plan` or `H verify` reports such a mention, stop as the step says and don't try to work around it.
- Rows are only ever removed by the request files `H plan` writes, and only personalised rows that were dispatched within the customer promise or aren't overdue yet. Never remove or clear a row yourself. Column M of the Fault Log ("Customer context (Viktor)"), the Notes column and BTK's comment column are never written by you.
- If a step fails and these instructions don't say what to do, stop, run `H finish --status failed --note "<what failed>" --push`, and end with that log.

## 1. Is today a run day?

Run `H should-run`. If it prints `SKIP`, reply "Not a run day (every second day)." and stop. Write nothing.

Read `late-dispatch-sweep/config.json` and note `mode` (`dry_run` or `live`).

Create `late-dispatch-sweep/work/` if it doesn't exist and empty it.

## 2. Read Shopify orders (last 30 days)

1. Get the start of the window: `date -u -d '30 days ago' +%Y-%m-%dT%H:%M:%SZ`.
2. Call `graphql_query` with `first: 100`, variables `{"first": 100, "q": "created_at:>='<start>'"}` and this query, and page with `after` = `endCursor` until `hasNextPage` is false:

   ```graphql
   query($first:Int!,$after:String,$q:String){ orders(first:$first, after:$after, query:$q, sortKey:CREATED_AT){ pageInfo{hasNextPage endCursor} nodes{ name createdAt cancelledAt tags note displayFulfillmentStatus purchasingEntity{ __typename } fulfillments(first:5){ createdAt status location{ name } } fulfillmentOrders(first:5){ nodes{ status assignedLocation{ name } lineItems(first:30){ nodes{ remainingQuantity } } } } lineItems(first:50){ nodes{ requiresShipping } } } } }
   ```

   If Shopify rejects the query as too costly, use `first: 50` (then 25) instead of 100 and page the same way.

3. Write **every** order to `late-dispatch-sweep/work/orders.txt`, one line each, fields separated by ` | `:

   ```
   name | createdAt | cancelledAt | tags | purchasingEntity | shippable | fulfilments | assigned | outstanding | note
   ```

   - `name`, `createdAt`, `cancelledAt`: exactly as Shopify returns them (`cancelledAt` null → `-`).
   - `tags`: comma-separated, or `-` if none.
   - `purchasingEntity`: its `__typename` (`Customer` or `PurchasingCompany`), or `-` if null.
   - `shippable`: `Y` if any line item has `requiresShipping: true`, otherwise `N`.
   - `fulfilments`: every fulfilment as `createdAt@status@location name`, joined with `;`, or `-` if none. (Personalised orders add a fourth part, `@firstScan`: see step 2b.)
   - `assigned`: the first non-empty `fulfillmentOrders.nodes[].assignedLocation.name`, or `-`.
   - `outstanding`: items the customer is still waiting for. Add up `remainingQuantity` over every fulfillment order whose `status` is `OPEN`, `IN_PROGRESS`, `SCHEDULED` or `ON_HOLD`. If the total is above 0, write one `<units>@<location>` for **each** warehouse that still has unsent items (its `remainingQuantity` added up over its open fulfillment orders, location = `assignedLocation.name`), joined with `;`, e.g. `1@BTK` or `2@BTK;1@New3PL`. Otherwise write `-`. Never leave out a warehouse: the helper records a split order under every warehouse that still holds items for it. This is how part-dispatched orders (one parcel sent, items still to come) are caught: the helper treats them as not yet dispatched.
   - `note`: only if the order is tagged `REPLACEMENT` or its `note` mentions a replacement (contains "replac", "previous order" or "moved to", any case): the whole note as a JSON string, e.g. `"Replacement order for 5655"` (escape quotes and write line breaks as `\n`). Otherwise `-`. The helper uses it to link replacement orders to the original, which keeps the original purchase date.

   Examples:
   ```
   #5034 | 2026-10-31T22:38:36Z | - | - | Customer | Y | 2026-11-05T23:45:50Z@SUCCESS@BTK | BTK | -
   #5087 | 2026-11-04T08:17:07Z | - | - | Customer | Y | - | New3PL | 3@New3PL
   #5092 | 2026-11-05T07:28:49Z | 2026-11-05T07:30:55Z | - | Customer | Y | - | BTK | -
   #5079 | 2026-11-04T00:46:47Z | - | - | Customer | Y | 2026-11-06T03:19:39Z@SUCCESS@BTK | BTK | 1@BTK
   ```

   Copy values character for character; don't round or reformat timestamps. Keep a count of the orders Shopify returned; you will check it in step 5.

## 2b. Personalised orders: carrier scans

Shopify marks a personalised order "fulfilled" when its label is made, which is the handover to AusCraft, days before the parcel is posted. A handover is **not** dispatch to the customer. So for personalised orders the helper needs each parcel's first carrier scan.

1. Get the start: `date -u -d '<personalisation.lookback_days from config.json> days ago' +%Y-%m-%dT%H:%M:%SZ`.
2. Call `graphql_query` with `first: 25`, `q` = `tag:Personalisation AND created_at:>='<start>'`, and this query, paging until `hasNextPage` is false:

   ```graphql
   query($first:Int!,$after:String,$q:String){ orders(first:$first, after:$after, query:$q, sortKey:CREATED_AT){ pageInfo{hasNextPage endCursor} nodes{ name createdAt cancelledAt tags note purchasingEntity{ __typename } fulfillments(first:5){ createdAt status location{ name } trackingInfo(first:3){ number } fulfillmentLineItems(first:20){ nodes{ lineItem{ title } } } events(first:10){ nodes{ status happenedAt } } } fulfillmentOrders(first:5){ nodes{ status assignedLocation{ name } lineItems(first:30){ nodes{ remainingQuantity } } } } lineItems(first:50){ nodes{ requiresShipping } } } } }
   ```

3. Write each of these orders to `orders.txt` in the step 2 format, **replacing** any line step 2 wrote for the same order, with one change: every fulfilment, **including cancelled ones**, is `createdAt@status@location@firstScan@kind` (a cancelled fulfilment's scans show when a re-recorded parcel really went out).

   `kind` is `P` if the parcel goes through AusCraft: any of its `fulfillmentLineItems` has a title starting with `Personalised`, **or** any of its tracking numbers starts with a prefix in `personalisation.auscraft_tracking_prefixes` (`39GK`). Otherwise `-` (a warehouse sent it straight to the customer; it counts on its fulfilment date, like a standard order). `firstScan` is `firstScan` is the earliest `happenedAt` among that fulfilment's events whose `status` is `IN_TRANSIT`, `OUT_FOR_DELIVERY`, `READY_FOR_PICKUP`, `ATTEMPTED_DELIVERY`, `DELIVERED` or `DELAYED` **and** that is not earlier than the **order's** `createdAt` (events from before the order existed belong to an old label and are ignored; a fulfilment that Shopify re-recorded later keeps its real scans). Ignore `CONFIRMED`, `LABEL_PRINTED`, `LABEL_PURCHASED` and any other status. If no event qualifies (the label exists but the carrier hasn't scanned the parcel), write `-`. Copy the timestamp exactly.

   Examples:
   ```
   #5190 | 2026-11-13T10:52:03Z | - | Personalisation | Customer | Y | 2026-11-19T05:48:27Z@SUCCESS@New3PL@2026-11-29T21:14:19Z@P | New3PL | - | -
   #5895 | 2026-11-29T15:45:59Z | - | Personalisation,Split-Fulfilment | Customer | Y | 2026-12-04T10:09:58Z@SUCCESS@New3PL@2026-12-04T01:45:33Z@P;2026-11-30T00:33:40Z@SUCCESS@BTK@-@- | BTK | - | -
   ```

   The helper stops with an error if a personalised order's fulfilments lack the `@firstScan` part. A parcel without `@kind` is treated as going through AusCraft.

## 3. Read both sheets

For each sheet:

| Key | Spreadsheet ID | Range |
|---|---|---|
| `fault_log` | `1B09oeIVXPdwKuBtc4UsSeF5_K5z_czdDgh7gUMw7xGk` | `'Late dispatch'!A1:N` |
| `btk` | `1Ft40Pz5aW5yVD5gsz3lUeRtDvdXiYcDKMS3zhOIXQOg` | `'Late dispatch'!A1:L` |

1. `get_spreadsheet` with `fields: ["revisionId", "sheets.properties.sheetId", "sheets.properties.title", "sheets.properties.gridProperties.rowCount"]`. Find the "Late dispatch" tab. If its `sheetId` isn't the one in `config.json`, stop (failed: "Late dispatch tab id changed").
2. `get_values` for the range above. Save the result as JSON `{"values": [...]}` to `late-dispatch-sweep/work/fault_log.json` or `btk.json`, copying every row and cell exactly (keep empty strings and short rows as returned).

Then write `late-dispatch-sweep/work/meta.json`:
```json
{"fault_log": {"row_count": <rowCount>, "revision_id": "<revisionId>"},
 "btk": {"row_count": <rowCount>, "revision_id": "<revisionId>"}}
```

## 4. Older open orders

Run `H stale`. If it prints `NONE`, go on. Otherwise it prints a search string such as `name:#4801 OR name:#4802`: these are older open orders and originals or replacements named in order notes. Run the step 2b query with `q` set to that string and append those orders to `orders.txt` in the step 2b format (with `@firstScan`). Run `H stale` again until it prints `NONE` (at most 3 times).

## 5. Plan

Run `H plan`. It checks the sheets for existing errors, works out every addition and change, prints the plan, and writes `work/fault_log_requests.json`, `work/btk_requests.json` and matching `*_rollback.json` files.

- If it prints `ERROR:`, stop: `H finish --status failed --note "<the error>" --push`.
- If a sheet already shows `#VALUE!` only in the formula columns that use its holiday column (Fault Log D, F, G, I, J; BTK D, E, G, H) and the plan rewrites that holiday column, the plan continues with a WARNING: the rewrite should clear them, and step 7 checks it (and rolls back if not). Any other existing error still stops the run.
- Check that "Orders checked" plus any "older" count equals the number of orders you wrote. If not, fix `orders.txt` and run `H plan` again.
- If it prints `SNAPSHOT NEEDED` (exit code 3), it will correct or remove personalised rows and needs their current contents so the change can be undone exactly. For each sheet key in `work/snapshot_ranges.json`, call `get_spreadsheet` with `includeGridData: true`, `ranges` = that key's list, and `fields: ["sheets.data.startRow", "sheets.data.startColumn", "sheets.data.rowData.values.userEnteredValue", "sheets.data.rowData.values.userEnteredFormat", "sheets.data.rowData.values.dataValidation"]`. Save each result exactly as returned to `work/fault_log_snapshot.json` or `work/btk_snapshot.json`, then run `H plan` again. If it asks a second time, stop (failed: "snapshot incomplete").
- To check how an order was judged, run `H explain <order numbers>`: it shows the original purchase date, due date, each parcel's handover and carrier scan, and any replacement chain.

If `mode` is `dry_run`: run `H plan --dry-run` (it shows everything even if a sheet has errors and writes no request files), then `H finish --status dry-run --push`, reply with its output, and stop. **Write nothing to the sheets.**

If the plan ends with `Writes needed: none`, skip to step 7.

## 6. Write (mode `live` only)

For each of `fault_log` then `btk` that is listed after "Writes needed":

- Read `work/<key>_requests.json` and call `update_spreadsheet` with its `spreadsheetId`, `requests` and `writeControl` exactly as in the file. Each call is all-or-nothing.
- If the Fault Log call fails, nothing has changed: stop (failed, with the error).
- If the BTK call fails after the Fault Log call succeeded: call `update_spreadsheet` with `work/fault_log_rollback.json` (its `spreadsheetId` and `requests`) to undo the Fault Log, then stop (failed, with the error and "Fault Log rolled back").
- If the error says the revision doesn't match (someone edited the sheet while the run was working): undo anything already written as above, then go back to step 3 **once** and redo steps 3 to 6. If it happens again, stop (failed: "sheet kept changing during the run").

## 7. Verify

If you wrote anything in step 6:

1. `get_values` both ranges again and save them to `work/fault_log_after.json` and `work/btk_after.json` (same format as step 3).
2. Run `H verify`. If it reports `FAILED`: call `update_spreadsheet` with `work/btk_rollback.json`, then with `work/fault_log_rollback.json` (each only if that sheet was written), then stop (failed, with the verify output and "rolled back").

## 8. Log

Run `H finish --status ok --push`. It writes `late-dispatch-sweep/logs/YYYY-MM-DD.txt` (plan, verification, errors) and pushes it to the `claude/late-dispatch-logs` branch. Reply with its output. If the push fails, say so in your reply; the sheets are still done.
