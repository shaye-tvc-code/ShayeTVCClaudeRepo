"""Dry run of the Fault Log's live layout, end to end, on a simulated sheet.

The simulated "Late dispatch" tab is laid out as the live one since 2 Jan 2027:
row 1 last updated/by, row 2 headings, A = Order date, B = Order number (with its
Shopify link), C:N unchanged (M customer context, N holidays). It has an
empty-text holiday cell, an unrelated row and a row whose link is missing. The
sweep plans against it, its requests are applied to the simulated grid, and the
result is checked; then the rollback is applied and the grid must match again.

Cases: on time (row removed), not due yet (row removed), overdue with items not
sent (row added, own verified link), a replacement (original's date kept, row
corrected, column M untouched), confirmed customer receipt without carrier scans
(row removed from the reviewed evidence), the #5796/#6051 regression (receipt of
both sets confirmed 13 Dec, due 16 Dec: never re-added), a label with no scan and
no evidence (flagged, not opened), column M mentioning receipt (flagged, left),
and Christmas, the close-down and New Year in the deadline.
"""
import copy
import datetime as dt
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import sweep as s

D = dt.date
TZ = ZoneInfo("Australia/Melbourne")
CFG = json.loads((Path(s.__file__).parent / "config.json").read_text())
FL, _ = s.layouts(CFG)
TODAY = D(2027, 1, 15)
IDS = {n: f"9000{n}" for n in (5008, 5009, 7001, 7010, 7020, 7030, 7040, 7050, 7060, 5796)}
LINK = "https://admin.shopify.com/store/pivotpointau/orders/{}"
HEADINGS = ["Order date", "Order number", "Order time (Melbourne)", "Due by (2 standard / 13 personalised business days)",
            "Dispatched (fulfilled in Shopify)", "Business days to dispatch", "Business days over promise", "3PL",
            "Received by 3PL (after cut-off)", "Business days after 3PL cut-off", "Status", "Notes / follow-up",
            "Customer context (Viktor)", "VIC public holidays"]
OFFICIAL = [D(2026, 11, 3), D(2026, 12, 25), D(2026, 12, 26), D(2026, 12, 28), D(2027, 1, 1), D(2027, 1, 26)]
# Test-only reviewed evidence for #7040; the #5796/#6051 entry comes from config.json itself.
REVIEWED = CFG["reviewed_orders"] + [{
    "orders": [7040], "decision": "on_time", "evidence_date": "2026-12-17",
    "evidence": "test: customer confirmed receipt 17 Dec", "reviewed": "2027-01-02"}]


def pline(name, created, fuls="-", tags="Personalisation", assigned="Precision", outs="-", note="-"):
    return f"{name} | {created} | - | {tags} | Customer | Y | {fuls} | {assigned} | {outs} | {note}"


LABEL = "@SUCCESS@Precision@-@P"          # AusCraft label made, never scanned by the carrier
ORDERS = [
    # On time: placed Tue 1 Dec, AusCraft parcel first scanned Tue 15 Dec (due Fri 18 Dec).
    pline("#7010", "2026-11-30T23:00:00Z", "2026-12-10T01:00:00Z@SUCCESS@Precision@2026-12-15T02:00:00Z@P"),
    # Original #7001 (Fri 20 Nov, due Wed 9 Dec) and its replacement #7002, scanned 18 Dec: late,
    # judged from #7001's date (the clock is not restarted).
    pline("#7001", "2026-11-19T23:00:00Z", note='"Replacement sent as #7002"'),
    pline("#7002", "2026-12-04T23:00:00Z", "2026-12-16T01:00:00Z@SUCCESS@Precision@2026-12-18T02:00:00Z@P",
          tags="Personalisation, REPLACEMENT", note='"Replaces #7001"'),
    # Overdue: placed Thu 10 Dec, items not sent. 13 business days skip Christmas, Boxing Day (28 Dec),
    # the close-down (23 Dec to Fri 1 Jan, reopening Mon 4 Jan) and New Year: due Fri 8 Jan.
    pline("#7020", "2026-12-09T23:00:00Z", outs="3@Precision"),
    # Not overdue yet: placed Tue 5 Jan 2027.
    pline("#7030", "2027-01-04T23:00:00Z", outs="1@Precision"),
    # Label only, no scan, but the customer confirmed receipt 17 Dec (reviewed evidence): on time.
    pline("#7040", "2026-12-01T23:00:00Z", "2026-12-14T01:00:00Z" + LABEL),
    # Regression: #5796 (Sat 28 Nov, due Wed 16 Dec) and replacement #6051, labels never scanned;
    # customer confirmed receipt of both full sets 13 Dec (config.json reviewed_orders).
    pline("#5796", "2026-11-28T03:30:00Z", "2026-12-08T01:00:00Z" + LABEL, note='"Replacement sent as #6051"'),
    pline("#6051", "2026-12-03T23:00:00Z", "2026-12-09T01:00:00Z" + LABEL,
          tags="Personalisation, REPLACEMENT", note='"Replaces #5796"'),
    # Label only, no scan, no evidence: not proof it is outstanding -> flagged, not opened.
    pline("#7050", "2026-12-01T23:00:00Z", "2026-12-14T01:00:00Z" + LABEL),
    # Items not sent, but column M says the customer received it: flagged, row left alone.
    pline("#7060", "2026-11-19T23:00:00Z", outs="1@Precision"),
]


# ---- a small Google Sheets grid ------------------------------------------------

def cell(v=None, link=None):
    c = {}
    if v is not None:
        c["userEnteredValue"] = ({"numberValue": v} if isinstance(v, (int, float)) else
                                 {"formulaValue": v} if str(v).startswith("=") else {"stringValue": v})
    f = {"textFormat": {"fontFamily": "Arial", "fontSize": 11}}
    if link:
        f["textFormat"]["link"] = {"uri": link}
    c["userEnteredFormat"] = f
    return c


def ser(d):
    return s.date_to_serial(d)


def data_row(n, num, placed, status, notes="", ctx="", disp=None, link=True):
    h = "FILTER($N$3:$N,ISNUMBER($N$3:$N))"
    return [cell(ser(placed)), cell(num, LINK.format(IDS[num]) if link else None), cell(0.5),
            cell(f"=WORKDAY(A{n},13,{h})"), cell(ser(disp) if disp else None),
            cell(f'=IF(E{n}="","",NETWORKDAYS(A{n}+1,E{n},{h}))'), cell(f'=IF(E{n}="","",F{n}-2)'),
            cell("Precision"), cell(f"=WORKDAY(A{n},1,{h})"), cell(f'=IF(E{n}="","",NETWORKDAYS(I{n},E{n},{h})-1)'),
            cell(status), cell(notes or None), cell(ctx or None)]


def make_grid():
    g = [[cell("Last updated"), cell("02 Jan 2027 10:04:07 ACDT +1030"), cell("Updated by"), cell("Viktor")],
         [cell(h) for h in HEADINGS]]
    g.append(data_row(3, 5008, D(2026, 10, 29), "4. Dispatched late", notes="Carrier delay",
                      ctx="Customer rang 3 Nov; gift for 7 Nov", disp=D(2026, 11, 5)))          # unrelated row
    g.append(data_row(4, 7010, D(2026, 12, 1), "1. Open – overdue"))                           # on time: removed
    g.append(data_row(5, 7001, D(2026, 11, 20), "1. Open – overdue", ctx="Asked for an update 14 Dec"))
    g.append(data_row(6, 7030, D(2027, 1, 5), "1. Open – overdue"))                            # not due: removed
    g.append(data_row(7, 7040, D(2026, 12, 2), "1. Open – overdue"))                           # receipt: removed
    g.append(data_row(8, 7060, D(2026, 11, 20), "1. Open – overdue", ctx="Customer says received 10 Dec"))
    g.append(data_row(9, 5009, D(2026, 10, 30), "4. Dispatched late", disp=D(2026, 11, 6), link=False))
    while len(g) < 24:
        g.append([])
    for r in g:
        r.extend({} for _ in range(14 - len(r)))
    # Holiday calendar N3:N: real dates, then an empty-text cell in N10 (breaks WORKDAY without FILTER).
    for i, h in enumerate(OFFICIAL[:4]):
        g[2 + i][13] = cell(ser(h))
    g[9][13] = cell("")
    return g


def shown(c, col):
    uv = c.get("userEnteredValue") or {}
    if "numberValue" in uv:
        if col in (0, 4, 13):
            return (dt.date(1899, 12, 30) + dt.timedelta(days=int(uv["numberValue"]))).strftime("%a %-d %b %Y")
        return str(int(uv["numberValue"])) if float(uv["numberValue"]).is_integer() else str(uv["numberValue"])
    if "formulaValue" in uv:
        return "x"
    return uv.get("stringValue", "")


def values(g):
    return [[shown(c, j) for j, c in enumerate(r)] for r in g]


def link(c):
    return ((c.get("userEnteredFormat") or {}).get("textFormat") or {}).get("link", {}).get("uri")


def link_grid(g):
    return {"sheets": [{"data": [{"startRow": 0, "rowData": [{"values": [r[1]]} for r in g]}]}]}


def apply(g, reqs):
    for req in reqs:
        (k, b), = req.items()
        if k in ("updateCells", "repeatCell"):
            rng = b["range"]
            for i in range(rng["startRowIndex"], rng["endRowIndex"]):
                for j in range(rng.get("startColumnIndex", 0), rng["endColumnIndex"]):
                    if k == "updateCells":
                        rows = b["rows"]
                        ri, ci = i - rng["startRowIndex"], j - rng.get("startColumnIndex", 0)
                        src = rows[ri]["values"] if ri < len(rows) else []
                        new = src[ci] if ci < len(src) else {}
                    else:
                        new = b["cell"]
                    for fld in b["fields"].split(","):
                        path = fld.split(".")
                        tgt, srcv = g[i][j], new
                        for p in path[:-1]:
                            tgt = tgt.setdefault(p, {})
                            srcv = (srcv or {}).get(p, {})
                        if path[-1] in (srcv or {}):
                            tgt[path[-1]] = copy.deepcopy(srcv[path[-1]])
                        else:
                            tgt.pop(path[-1], None)
        elif k == "copyPaste":
            src, dst = b["source"], b["destination"]
            key = {"PASTE_FORMAT": "userEnteredFormat", "PASTE_DATA_VALIDATION": "dataValidation"}[b["pasteType"]]
            for i in range(dst["startRowIndex"], dst["endRowIndex"]):
                for j in range(dst["startColumnIndex"], dst["endColumnIndex"]):
                    sc = g[src["startRowIndex"]][j]
                    if key in sc:
                        g[i][j][key] = copy.deepcopy(sc[key])
                    else:
                        g[i][j].pop(key, None)
        elif k in ("deleteRange", "insertRange"):
            rng = b["range"]
            r0, r1 = rng["startRowIndex"], rng["endRowIndex"]
            n = r1 - r0
            for j in range(rng["startColumnIndex"], rng["endColumnIndex"]):
                col = [g[i][j] for i in range(len(g))]
                if k == "deleteRange":
                    col = col[:r0] + col[r1:] + [{} for _ in range(n)]
                else:
                    col = col[:r0] + [{} for _ in range(n)] + col[r0:len(g) - n]
                for i in range(len(g)):
                    g[i][j] = col[i]
        elif k == "appendDimension":
            for _ in range(b["length"]):
                g.append([{} for _ in range(14)])
        else:
            raise AssertionError(f"unexpected request {k}")
    return g


def run():
    g = make_grid()
    s._ORDER_IDS = dict(IDS)
    s._PROMISE = (13, "7-13 business days")
    raw = {s.order_number(ln.split(" | ")[0]): s.parse_order_line(ln) for ln in ORDERS}
    st = s.build_state(FL, values(g), len(g))
    st.layout = s.replace(st.layout, bad_holiday_cells=s.holiday_cell_problems(
        st.layout, {"sheets": [{"data": [{"startRow": 2, "rowData": [{"values": [r[13]]} for r in g[2:]]}]}]}))
    st.links = s.load_links(link_grid(g))
    pers = s.personal_cfg(CFG)
    c = dict(CFG, personalisation=pers, reviewed_orders=REVIEWED)
    ev = s.evaluate_all(raw, st.holidays, TODAY, TZ, c)
    plan = s.plan_sheet(st, ev, TODAY, pers, s.personal_holidays(st.holidays, pers))
    snap = {r: copy.deepcopy(g[r - 1]) for r in s.snapshot_rows_needed(plan)}
    fwd, back = s.build_requests(st, plan, snap)
    before = copy.deepcopy(g)
    after = apply(copy.deepcopy(g), fwd)
    undone = apply(copy.deepcopy(after), back)
    return st, ev, plan, before, after, undone


def find(g, num):
    return next(i for i, r in enumerate(g) if shown(r[1], 1) == str(num))


def test_headings_found_below_the_metadata_row_with_date_in_a():
    st, *_ = run()
    L = st.layout
    assert (L.first_data_row, L.order_col, L.date_col) == (3, 1, 0)
    assert L.hol_range == "FILTER($N$3:$N,ISNUMBER($N$3:$N))"
    assert L.bad_holiday_cells == (10,)


def test_deadlines_skip_christmas_close_down_and_new_year():
    _, ev, *_ = run()
    assert ev[7010].due == D(2026, 12, 18) and not ev[7010].late
    assert ev[7001].due == D(2026, 12, 9) and ev[7001].late and ev[7001].dispatched == D(2026, 12, 18)
    assert ev[7020].due == D(2027, 1, 8) and ev[7020].late and ev[7020].dispatched is None
    assert not ev[7030].late


def test_confirmed_receipt_and_regression_are_on_time_despite_no_scans():
    _, ev, plan, *_ = run()
    assert not ev[7040].late and ev[7040].reviewed
    for n in (5796, 6051):                                  # due Wed 16 Dec, receipt confirmed 13 Dec
        assert ev[n].due == D(2026, 12, 16) and not ev[n].late and not ev[n].unconfirmed
        assert "218515642" in ev[n].reviewed
    assert 5796 not in [o.number for o in plan.appends] and not any("#5796" in f for f in plan.flags)
    assert ev[7050].unconfirmed and ev[7050].late           # scan-based verdict alone...
    assert 7050 not in [o.number for o in plan.appends]     # ...is not enough to open a row
    assert any(f.startswith("#7050") for f in plan.flags)


def test_plan_removes_adds_corrects_and_flags():
    _, _, plan, *_ = run()
    assert sorted(n for _, n, _ in plan.removes) == [7010, 7030, 7040]
    assert [o.number for o in plan.appends] == [7020]
    fixed = {(c.row, c.col): c.new for c in plan.changes}
    assert fixed[(5, 4)] == D(2026, 12, 18) and fixed[(5, 10)] == "4. Dispatched late"
    assert fixed[(5, 3)] == "=WORKDAY(A5,13,FILTER($N$3:$N,ISNUMBER($N$3:$N)))"
    assert not any(r == 8 for r, _ in fixed)                # #7060: column M mentions receipt
    assert any(f.startswith("row 8 #7060") for f in plan.flags)
    assert [(r, n) for r, n, _ in plan.link_adds] == [(9, 5009)]


def test_metadata_links_formulas_column_m_and_unrelated_rows_survive():
    st, _, _, before, after, _ = run()
    assert after[0][:4] == before[0][:4] and after[1] == before[1]          # metadata and headings
    i, j = find(before, 5008), find(after, 5008)
    assert after[j][:13] == before[i][:13]                                  # values, formulas, link, M
    for num in (5008, 7001, 7060):                                          # every existing link kept
        assert link(after[find(after, num)][1]) == link(before[find(before, num)][1]) == LINK.format(IDS[num])
    j = find(after, 7001)
    assert shown(after[j][12], 12) == "Asked for an update 14 Dec"           # column M kept
    j = find(after, 7060)
    assert after[j] [:13] == before[find(before, 7060)][:13]                 # flagged row untouched
    assert link(after[find(after, 5009)][1]) == LINK.format(IDS[5009])       # missing link added, verified
    new = find(after, 7020)
    assert link(after[new][1]) == LINK.format(IDS[7020])                    # own link, not the copied one
    assert shown(after[new][0], 0) == "Thu 10 Dec 2026"                     # A = order date
    # Written at the row after the last data row (10), before 3 rows above it are removed;
    # Sheets shifts the reference with the row (the simulator doesn't).
    f = after[new][3]["userEnteredValue"]["formulaValue"]
    assert f == "=WORKDAY(A10,13,FILTER($N$3:$N,ISNUMBER($N$3:$N)))"
    assert not any(shown(r[1], 1) in ("7010", "7030", "7040") for r in after)


def test_holiday_column_real_dates_or_truly_blank():
    *_, after, _ = run()
    col = [r[13] for r in after[2:]]
    assert all("stringValue" not in (c.get("userEnteredValue") or {}) for c in col)
    dates = {shown(c, 13) for c in col if c.get("userEnteredValue")}
    for d in (D(2026, 12, 25), D(2026, 12, 28), D(2027, 1, 1), D(2027, 1, 26)):
        assert d.strftime("%a %-d %b %Y") in dates
    assert D(2026, 12, 23).strftime("%a %-d %b %Y") not in dates              # close-down not in the calendar


def test_verify_link_check_on_the_result():
    st, _, _, before, after, _ = run()
    L = st.layout
    bl, al = s.load_links(link_grid(before)), s.load_links(link_grid(after))
    assert s.link_problems(FL, values(before), bl, values(after), al) == []
    al[find(after, 5008) + 1] = "https://example.com/wrong"
    assert s.link_problems(FL, values(before), bl, values(after), al) == ["Order Fault Log: order 5008 link changed or lost"]


def test_rollback_restores_every_value_and_link():
    *_, before, _, undone = run()
    key = lambda g: [[((c.get("userEnteredValue") or None), link(c)) for c in r] for r in g]  # noqa: E731
    want = key(before)
    want[9][13] = (None, None)     # N10 held empty text; rollback leaves it truly blank, not "" again
    assert key(undone) == want


def test_stamp_format():
    now = dt.datetime(2027, 1, 2, 10, 41, 7, tzinfo=TZ)
    assert s.stamp_text(now) == "02 Jan 2027 10:41:07 AEDT +1100"


def test_btk_title_rows_may_change_but_comments_may_not():
    cfg_bt = s.layouts(CFG)[1]
    before = [["title"], ["status as at 1 January 2027"], [], ["Orders dispatched late", "1"], [], [], [], ["Order"],
              ["#5001", "", "", "", "", "", "", "", "Dispatched late", "BTK note"]]
    after = [list(r) for r in before]
    after[1] = ["status as at 2 January 2027"]
    after[3] = ["Orders dispatched late", "2"]
    assert s.protected_column_changes(cfg_bt, before, after) == []
    after[8][9] = "changed"
    assert s.protected_column_changes(cfg_bt, before, after) == ["BTK Service Register: J changed for order 5001"]
    fl_before = [["Last updated", "x", "Updated by", "Viktor"], HEADINGS]
    fl_after = [["Last updated", "y", "Updated by", "Viktor"], HEADINGS]
    assert s.protected_column_changes(FL, fl_before, fl_after) == ["Order Fault Log: row 1 (metadata/headings) changed"]
