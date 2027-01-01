"""Dry run of the Fault Log's live layout, end to end, on a simulated sheet.

The simulated "Late dispatch" tab has the last-updated/by row above the headings,
Shopify order links in column A, customer context in column M, an empty-text
holiday cell and a row nobody should touch. The sweep plans against it, its
requests are applied to the simulated grid, and the result is checked; then the
rollback is applied and the grid must match the original again.

Cases: an on-time personalised order (row removed), a personalised order that
is not overdue yet (row removed), an overdue one (row added), a replacement
order (original's date kept, row corrected, column M untouched), Christmas, the
close-down and New Year in the deadline.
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
PERS = s.personal_cfg(CFG)
TODAY = D(2027, 1, 15)
LINK = "https://admin.shopify.com/store/example/orders/{}"
HEADINGS = ["Order number", "Order date", "Order time (Melbourne)", "Due by (2 standard / 13 personalised business days)",
            "Dispatched (fulfilled in Shopify)", "Business days to dispatch", "Business days over promise", "3PL",
            "Received by 3PL (after cut-off)", "Business days after 3PL cut-off", "Status", "Notes / follow-up",
            "Customer context (Viktor)", "VIC public holidays"]
OFFICIAL = [D(2026, 11, 3), D(2026, 12, 25), D(2026, 12, 26), D(2026, 12, 28), D(2027, 1, 1), D(2027, 1, 26)]


def pline(name, created, fuls="-", tags="Personalisation", assigned="Precision", outs="-", note="-"):
    return f"{name} | {created} | - | {tags} | Customer | Y | {fuls} | {assigned} | {outs} | {note}"


ORDERS = [
    # On time: placed Tue 1 Dec, AusCraft parcel first scanned Tue 15 Dec (due Fri 18 Dec).
    pline("#7010", "2026-11-30T23:00:00Z", "2026-12-10T01:00:00Z@SUCCESS@Precision@2026-12-15T02:00:00Z@P"),
    # Original #7001 (Fri 20 Nov, due Wed 9 Dec) and its replacement #7002, scanned 18 Dec: late,
    # judged from #7001's date (the clock is not restarted).
    pline("#7001", "2026-11-19T23:00:00Z", note='"Replacement sent as #7002"'),
    pline("#7002", "2026-12-04T23:00:00Z", "2026-12-16T01:00:00Z@SUCCESS@Precision@2026-12-18T02:00:00Z@P",
          tags="Personalisation, REPLACEMENT", note='"Replaces #7001"'),
    # Overdue: placed Thu 10 Dec, nothing sent. 13 business days skip Christmas, Boxing Day (28 Dec),
    # the close-down (23 Dec to Fri 1 Jan, reopening Mon 4 Jan) and New Year: due Fri 8 Jan.
    pline("#7020", "2026-12-09T23:00:00Z", outs="3@Precision"),
    # Not overdue yet: placed Tue 5 Jan 2027.
    pline("#7030", "2027-01-04T23:00:00Z", outs="1@Precision"),
]


# ---- a small Google Sheets grid ------------------------------------------------

def cell(v=None, link=None, fmt=None):
    c = {}
    if v is not None:
        c["userEnteredValue"] = ({"numberValue": v} if isinstance(v, (int, float)) else
                                 {"formulaValue": v} if str(v).startswith("=") else {"stringValue": v})
    f = dict(fmt or {"textFormat": {"fontFamily": "Arial", "fontSize": 11}})
    if link:
        f = copy.deepcopy(f)
        f["textFormat"]["link"] = {"uri": link}
    c["userEnteredFormat"] = f
    return c


def ser(d):
    return s.date_to_serial(d)


def data_row(num, placed, status, notes="", ctx="", disp=None):
    r = [cell(str(num), LINK.format(num)), cell(ser(placed)), cell(0.5), cell("=WORKDAY(B,13,x)"),
         cell(ser(disp) if disp else None), cell(None), cell(None), cell("Precision"), cell(None), cell(None),
         cell(status), cell(notes or None), cell(ctx or None)]
    return r


def make_grid():
    g = [[cell("Last updated"), cell("02 Jan 2027 09:24:03 ACDT +1030"), cell("Updated by"), cell("Viktor")],
         [cell(h) for h in HEADINGS]]
    g.append(data_row(5008, D(2026, 10, 29), "4. Dispatched late", notes="Carrier delay",
                      ctx="Customer rang 3 Nov; gift for 7 Nov", disp=D(2026, 11, 5)))         # unrelated row
    g.append(data_row(7010, D(2026, 12, 1), "1. Open – overdue"))                              # on time: removed
    g.append(data_row(7001, D(2026, 11, 20), "1. Open – overdue", ctx="Asked for an update 14 Dec"))  # kept
    g.append(data_row(7030, D(2027, 1, 5), "1. Open – overdue"))                               # not due: removed
    while len(g) < 20:
        g.append([])
    for r in g:
        r.extend({} for _ in range(14 - len(r)))
    # Holiday calendar N3:N: real dates, then an empty-text cell in N9 (breaks WORKDAY without FILTER).
    for i, h in enumerate(OFFICIAL[:4]):
        g[2 + i][13] = cell(ser(h))
    g[8][13] = cell("")
    return g


def shown(c, col):
    uv = c.get("userEnteredValue") or {}
    if "numberValue" in uv:
        if col in (1, 4, 13):
            return (dt.date(1899, 12, 30) + dt.timedelta(days=int(uv["numberValue"]))).strftime("%a %-d %b %Y")
        return str(uv["numberValue"])
    if "formulaValue" in uv:
        return "x"
    return uv.get("stringValue", "")


def values(g):
    return [[shown(c, j) for j, c in enumerate(r)] for r in g]


def apply(g, reqs):
    for req in reqs:
        (k, b), = req.items()
        if k in ("updateCells", "repeatCell"):
            rng = b["range"]
            for i in range(rng["startRowIndex"], rng["endRowIndex"]):
                for j in range(rng.get("startColumnIndex", 0), rng["endColumnIndex"]):
                    if k == "updateCells":
                        rows = b["rows"]
                        src = rows[i - rng["startRowIndex"]]["values"] if i - rng["startRowIndex"] < len(rows) else []
                        new = src[j - rng.get("startColumnIndex", 0)] if j - rng.get("startColumnIndex", 0) < len(src) else {}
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
            c0, c1 = rng["startColumnIndex"], rng["endColumnIndex"]
            r0, r1 = rng["startRowIndex"], rng["endRowIndex"]
            n = r1 - r0
            for j in range(c0, c1):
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
    raw = {s.order_number(ln.split(" | ")[0]): s.parse_order_line(ln) for ln in ORDERS}
    fl = s.replace(FL, bad_holiday_cells=s.holiday_cell_problems(
        FL, {"sheets": [{"data": [{"startRow": 2, "rowData": [{"values": [r[13]]} for r in g[2:]]}]}]}))
    st = s.build_state(fl, values(g), len(g))
    st.layout = s.replace(st.layout, bad_holiday_cells=fl.bad_holiday_cells)
    c = dict(CFG, personalisation=PERS)
    ev = s.evaluate_all(raw, st.holidays, TODAY, TZ, c)
    s._PROMISE = (13, "7-13 business days")
    plan = s.plan_sheet(st, ev, TODAY, PERS, s.personal_holidays(st.holidays, PERS))
    snap = {r: copy.deepcopy(g[r - 1]) for r in s.snapshot_rows_needed(plan)}
    fwd, back = s.build_requests(st, plan, snap)
    before = copy.deepcopy(g)
    after = apply(copy.deepcopy(g), fwd)
    undone = apply(copy.deepcopy(after), back)
    return st, ev, plan, before, after, undone


def find(g, num):
    return next(i for i, r in enumerate(g) if shown(r[0], 0) == str(num))


def link(c):
    return ((c.get("userEnteredFormat") or {}).get("textFormat") or {}).get("link", {}).get("uri")


def test_headings_found_below_the_metadata_row():
    st, *_ = run()
    assert st.layout.first_data_row == 3
    assert st.layout.hol_range == "FILTER($N$3:$N,ISNUMBER($N$3:$N))"
    assert st.layout.bad_holiday_cells == (9,)


def test_deadlines_skip_christmas_close_down_and_new_year():
    _, ev, *_ = run()
    assert ev[7010].due == D(2026, 12, 18) and not ev[7010].late
    assert ev[7001].due == D(2026, 12, 9) and ev[7001].late and ev[7001].dispatched == D(2026, 12, 18)
    assert ev[7020].due == D(2027, 1, 8) and ev[7020].late and ev[7020].dispatched is None
    assert not ev[7030].late


def test_plan_removes_on_time_and_not_due_keeps_replacement_and_adds_overdue():
    _, _, plan, *_ = run()
    assert sorted(n for _, n, _ in plan.removes) == [7010, 7030]
    assert [o.number for o in plan.appends] == [7020]
    fixed = {(c.row, c.col): c.new for c in plan.changes}
    assert fixed[(5, 4)] == D(2026, 12, 18) and fixed[(5, 10)] == "4. Dispatched late"


def test_metadata_links_column_m_and_unrelated_rows_survive():
    st, _, _, before, after, _ = run()
    assert [shown(c, j) for j, c in enumerate(after[0][:4])] == [shown(c, j) for j, c in enumerate(before[0][:4])]
    assert after[1] == before[1]                                              # headings untouched
    i, j = find(before, 5008), find(after, 5008)
    assert after[j][:13] == before[i][:13]                                    # unrelated row, link and M intact
    i, j = find(before, 7001), find(after, 7001)
    assert shown(after[j][12], 12) == "Asked for an update 14 Dec"            # column M kept
    assert link(after[j][0]) == LINK.format(7001)                             # its own link kept
    new = find(after, 7020)
    assert link(after[new][0]) is None                                        # no copied (wrong) link
    assert "FILTER($N$3:$N,ISNUMBER($N$3:$N))" in after[new][3]["userEnteredValue"]["formulaValue"]
    assert not any(shown(r[0], 0) in ("7010", "7030") for r in after)


def test_holiday_column_real_dates_or_truly_blank():
    *_, after, _ = run()
    col = [r[13] for r in after[2:]]
    assert all("stringValue" not in (c.get("userEnteredValue") or {}) for c in col)
    dates = {shown(c, 13) for c in col if c.get("userEnteredValue")}
    for d in (D(2026, 12, 25), D(2026, 12, 28), D(2027, 1, 1), D(2027, 1, 26)):
        assert d.strftime("%a %-d %b %Y") in dates
    assert D(2026, 12, 23).strftime("%a %-d %b %Y") not in dates              # close-down not in the calendar


def test_rollback_restores_every_value_and_link():
    *_, before, _, undone = run()
    key = lambda g: [[((c.get("userEnteredValue") or None), link(c)) for c in r] for r in g]  # noqa: E731
    want = key(before)
    want[8][13] = (None, None)     # N9 held empty text; rollback leaves it truly blank, not "" again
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
