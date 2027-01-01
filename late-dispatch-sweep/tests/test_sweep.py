import datetime as dt
import json
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sweep as s  # noqa: E402

TZ = ZoneInfo("Australia/Melbourne")
HOL = {dt.date(2026, 11, 3)}           # Melbourne Cup, as in both sheets
MAP = {"BTK": "BTK", "Precision": "Precision", "New3PL": "Precision"}
D = dt.date
CFG = json.loads((Path(s.__file__).parent / "config.json").read_text())
LIVE_FL, BT = s.layouts(CFG)
# The sample sheets below use the original layout (header row 1, data from row 2).
FL = s.layouts(dict(CFG, fault_log=dict(CFG["fault_log"], first_data_row=2, holiday_ref="$N$2:$N",
                                       date_pattern="ddd d mmm yyyy", order_col=0, date_col=1)))[0]


def line(name, created, fulfilled="-", loc="BTK", assigned="BTK", cancelled="-", tags="-", pe="Customer", ship="Y"):
    ful = "-" if fulfilled == "-" else f"{fulfilled}@SUCCESS@{loc}"
    return f"{name} | {created} | {cancelled} | {tags} | {pe} | {ship} | {ful} | {assigned}"


def ev(ln, today=D(2026, 11, 8)):
    return s.evaluate(s.parse_order_line(ln), HOL, today, TZ, MAP, 2)


def orders(*lines, today=D(2026, 11, 8)):
    return {s.order_number(l.split(" | ")[0]): ev(l, today) for l in lines}


# ---- dates ---------------------------------------------------------------

def test_workday_matches_live_sheet():
    assert s.workday(D(2026, 10, 22), 2, HOL) == D(2026, 10, 26)
    assert s.workday(D(2026, 11, 1), 2, HOL) == D(2026, 11, 4)     # Sunday, skips Cup day
    assert s.workday(D(2026, 11, 3), 2, HOL) == D(2026, 11, 5)     # ordered on the holiday


def test_received_by_3pl_matches_live_sheet():
    noon, six = dt.time(12), dt.time(6)
    # #4935 Thu 22 Oct 3:39pm -> Fri 23 Oct; #4943 Fri 23 Oct 11:59am -> same day
    assert s.received_by_3pl(dt.datetime(2026, 10, 22, 15, 39), noon, HOL) == D(2026, 10, 23)
    assert s.received_by_3pl(dt.datetime(2026, 10, 23, 11, 59), noon, HOL) == D(2026, 10, 23)
    assert s.received_by_3pl(dt.datetime(2026, 10, 26, 12, 0), noon, HOL) == D(2026, 10, 27)   # at cut-off = next day
    assert s.received_by_3pl(dt.datetime(2026, 11, 1, 9, 0), noon, HOL) == D(2026, 11, 2)      # Sunday
    assert s.received_by_3pl(dt.datetime(2026, 11, 3, 9, 0), noon, HOL) == D(2026, 11, 4)      # holiday
    assert s.received_by_3pl(dt.datetime(2026, 11, 4, 5, 59), six, HOL) == D(2026, 11, 4)
    assert s.received_by_3pl(dt.datetime(2026, 11, 4, 6, 0), six, HOL) == D(2026, 11, 5)


def test_serials_and_time_fraction_match_sheet():
    assert s.date_to_serial(D(2026, 11, 4)) == 46330
    assert s.time_to_fraction(dt.time(12, 37)) == pytest.approx(0.5256944444444445)
    assert s.time_to_fraction(dt.time(18, 27)) == pytest.approx(0.76875)


def test_parse_sheet_dates():
    assert s.parse_sheet_date("Tue 3 Nov 2026") == D(2026, 11, 3)
    assert s.parse_sheet_date("3 Nov 2026") == D(2026, 11, 3)
    assert s.parse_sheet_date("") is None


# ---- orders --------------------------------------------------------------

def test_order_line_parsing_and_errors():
    o = s.parse_order_line("#5 | 2026-11-01T00:00:00Z | - | Loyalty,b2b | PurchasingCompany | N | "
                           "2026-11-02T00:00:00Z@SUCCESS@BTK Ravenhall;2026-11-03T00:00:00Z@CANCELLED@X | -")
    assert o["tags"] == ["Loyalty", "b2b"] and not o["shippable"]
    assert o["fulfillments"][0]["location"] == "BTK Ravenhall" and o["assigned"] is None
    with pytest.raises(s.SweepError):
        s.parse_order_line("#5 | 2026-11-01T00:00:00Z | -")


def test_late_rules():
    o = ev(line("#1", "2026-11-01T22:00:00Z", "2026-11-05T00:00:00Z"))   # Mon 2 -> Thu 5 on time
    assert o.due == D(2026, 11, 5) and not o.late
    assert ev(line("#2", "2026-11-01T22:00:00Z", "2026-11-05T22:00:00Z")).late   # Fri 6
    r = line("#3", "2026-11-03T22:00:00Z")    # Wed 4, due Fri 6
    assert not ev(r, D(2026, 11, 6)).late and ev(r, D(2026, 11, 7)).late


def test_location_and_mapping():
    o = ev(line("#1", "2026-11-03T22:00:00Z", assigned="New3PL"))
    assert o.location == "New3PL" and o.tpl == "Precision"
    assert ev(line("#2", "2026-11-03T22:00:00Z", assigned="Warehouse")).tpl == "Warehouse"
    raw = s.parse_order_line("#3 | 2026-11-01T22:00:00Z | - | - | Customer | Y | "
                             "2026-11-07T00:00:00Z@SUCCESS@BTK;2026-11-06T00:00:00Z@SUCCESS@New3PL;"
                             "2026-11-02T00:00:00Z@CANCELLED@BTK | BTK")
    o = s.evaluate(raw, HOL, D(2026, 11, 8), TZ, MAP, 2)
    assert o.dispatched == D(2026, 11, 6) and o.tpl == "Precision"


def test_exclusions():
    assert ev(line("#1", "2026-11-01T00:00:00Z", cancelled="2026-11-02T00:00:00Z")).excluded == "cancelled"
    assert ev(line("#2", "2026-11-01T00:00:00Z", ship="N")).excluded == "no shippable items"
    assert ev(line("#3", "2026-11-01T00:00:00Z", tags="Test")).excluded == "test tag"
    assert ev(line("#4", "2026-11-01T00:00:00Z", tags="B2B")).excluded == "B2B"
    assert ev(line("#5", "2026-11-01T00:00:00Z", pe="PurchasingCompany")).excluded == "B2B"
    assert ev(line("#6", "2026-11-01T00:00:00Z", tags="testimonial")).excluded is None


# ---- sheets ----------------------------------------------------------------

def fl_values(rows):
    head = [["Order number", "Order date", "Order time", "Due by", "Dispatched", "F", "G", "3PL",
             "Received", "J", "Status", "Notes", "Customer context (Viktor)", "VIC public holidays"]]
    rows = [list(r) for r in rows]
    rows[0] = rows[0] + [""] * (13 - len(rows[0])) + ["Tue 3 Nov 2026"]
    return head + rows


FL_HEAD = fl_values([["1"]])[:1]

A2 = ("Online orders placed 11 October to 7 November 2026, status as at 8 November 2026. "
      "BTK's scope assumptions set a 12:00pm cut-off.")


def btk_values(rows, a2=A2, counts=None):
    data = [list(r) for r in rows]
    data[0] = data[0] + [""] * (11 - len(data[0])) + ["3 Nov 2026"]
    late = sum(r[8] == "Dispatched late" for r in data)
    opn = sum(r[8] == "Not yet dispatched" for r in data)
    counts = counts or (late, opn, len(data))
    return ([["title"], [a2], [], ["Orders dispatched late", str(counts[0])],
             ["Not yet dispatched", str(counts[1])], ["Total", str(counts[2])], [], ["Order"]] + data)


def fl_row(num, disp="", status="Dispatched late", notes=""):
    return [str(num), "Thu 29 Oct 2026", "2:36 pm", "x", disp, "", "", "BTK", "x", "", status, notes]


def btk_row(num, disp="", status="Dispatched late", comment=""):
    return [f"#{num}", "29 Oct 2026", "2:36 pm", "x", "x", disp, "", "", status, comment]


def test_build_state():
    st = s.build_state(FL, fl_values([fl_row(5008, status="Open – overdue")]), 498)
    assert st.holidays == HOL and st.by_order == {5008: 2} and st.last_data_row == 2
    bt = s.build_state(BT, btk_values([btk_row(5008, status="Not yet dispatched")]), 500)
    assert bt.by_order == {5008: 9} and bt.a2 == A2 and bt.holidays == HOL


def test_duplicate_rows_stop_the_run():
    with pytest.raises(s.SweepError):
        s.build_state(FL, fl_values([fl_row(5008), fl_row(5008)]), 498)


def test_fault_log_fill_dispatched_and_protected_status():
    st = s.build_state(FL, fl_values([fl_row(5008, status="Open – overdue"),
                                      fl_row(5033, status="Raised with 3PL"),
                                      fl_row(5034, disp="Fri 6 Nov 2026", notes="keep")]), 498)
    o = orders(line("#5008", "2026-10-29T01:00:00Z", "2026-11-06T01:00:00Z"),
               line("#5033", "2026-10-31T23:00:00Z", "2026-11-06T01:00:00Z"),
               line("#5034", "2026-10-31T23:00:00Z", "2026-11-06T01:00:00Z"))
    p = s.plan_sheet(st, o, D(2026, 11, 8))
    assert {(c.row, c.col): c.new for c in p.changes} == {
        (2, 4): D(2026, 11, 6), (2, 10): "4. Dispatched late", (3, 4): D(2026, 11, 6)}
    assert p.appends == []


def test_cancelled_notes():
    st = s.build_state(FL, fl_values([fl_row(5008, status="Open – overdue"),
                                      fl_row(5009, status="Open – overdue", notes="keep me")]), 498)
    o = orders(line("#5008", "2026-10-29T01:00:00Z", cancelled="2026-11-05T01:00:00Z"),
               line("#5009", "2026-10-29T01:00:00Z", cancelled="2026-11-05T01:00:00Z"))
    p = s.plan_sheet(st, o, D(2026, 11, 8))
    assert [(c.row, c.col, c.new) for c in p.changes] == [(2, 11, "Cancelled in Shopify 5 Nov 2026")]
    bt = s.build_state(BT, btk_values([btk_row(5008, status="Not yet dispatched")]), 500)
    pb = s.plan_sheet(bt, o, D(2026, 11, 8))
    assert all(c.col != 9 for c in pb.changes) and any("cancelled" in n for n in pb.notes)


def test_appends_all_3pls_vs_btk_only():
    o = orders(line("#5200", "2026-11-01T22:00:00Z", "2026-11-06T01:00:00Z"),
               line("#5201", "2026-11-01T22:00:00Z", "2026-11-06T01:00:00Z", loc="New3PL"),
               line("#5202", "2026-11-01T22:00:00Z", "2026-11-03T01:00:00Z"),            # on time
               line("#5203", "2026-11-01T22:00:00Z", "2026-11-06T01:00:00Z", tags="test"))
    fl = s.plan_sheet(s.build_state(FL, fl_values([fl_row(5008, disp="x")]), 498), o, D(2026, 11, 8))
    assert [a.number for a in fl.appends] == [5200, 5201]
    bt = s.plan_sheet(s.build_state(BT, btk_values([btk_row(5008, disp="x")]), 500), o, D(2026, 11, 8))
    assert [a.number for a in bt.appends] == [5200]


def test_btk_status_a2_and_comment():
    st = s.build_state(BT, btk_values([btk_row(5080, status="Not yet dispatched", comment="BTK: Monday")]), 500)
    o = orders(line("#5080", "2026-11-03T23:00:00Z", "2026-11-08T23:00:00Z"), today=D(2026, 11, 10))
    p = s.plan_sheet(st, o, D(2026, 11, 10))
    got = {(c.row, c.col): c.new for c in p.changes}
    assert got[(9, 5)] == D(2026, 11, 9) and got[(9, 8)] == "Dispatched late"
    assert "status as at 10 November 2026. BTK's" in got[(2, 0)]
    assert got[(2, 0)].startswith("Online orders placed 11 October to 7 November 2026, ")
    assert all(c.col != 9 for c in p.changes)


def test_new_row_formulas_match_live_sheets():
    o = orders(line("#5087", "2026-11-04T08:17:07Z", assigned="New3PL"))[5087]
    f = s.new_row_cells(FL, 55, o)
    assert f[0] == {"numberValue": 5087} and f[1] == {"numberValue": 46330}
    assert f[2]["numberValue"] == pytest.approx(s.time_to_fraction(dt.time(19, 17)))
    assert f[3] == {"formulaValue": "=WORKDAY(B55,2,$N$2:$N)"}
    assert f[4] is None and f[11] is None
    assert f[5] == {"formulaValue": '=IF(E55="","",NETWORKDAYS(B55+1,E55,$N$2:$N))'}
    assert f[6] == {"formulaValue": '=IF(E55="","",F55-2)'}
    assert f[7] == {"stringValue": "Precision"}
    assert f[8] == {"formulaValue": '=IF(AND(WORKDAY(B55-1,1,$N$2:$N)=B55,C55<IF(H55="Precision",'
                                    'TIME(6,0,0),TIME(12,0,0))),B55,WORKDAY(B55,1,$N$2:$N))'}
    assert f[9] == {"formulaValue": '=IF(E55="","",NETWORKDAYS(I55,E55,$N$2:$N)-1)'}
    assert f[10] == {"stringValue": "1. Open – overdue"}
    b = s.new_row_cells(BT, 61, o)
    assert b[0] == {"stringValue": "#5087"}
    assert b[3] == {"formulaValue": "=IF(AND(WORKDAY(B61-1,1,$L$9:$L)=B61,C61<TIME(12,0,0)),B61,WORKDAY(B61,1,$L$9:$L))"}
    assert b[4] == {"formulaValue": "=WORKDAY(B61,2,$L$9:$L)"}
    assert b[6] == {"formulaValue": '=IF(F61="","",NETWORKDAYS(D61,F61,$L$9:$L)-1)'}
    assert b[7] == {"formulaValue": '=IF(F61="","",NETWORKDAYS(B61+1,F61,$L$9:$L)-2)'}
    assert b[8] == {"stringValue": "Not yet dispatched"} and b[5] is None and b[9] is None


def test_requests_and_rollback():
    st = s.build_state(FL, fl_values([fl_row(5008, status="Open – overdue")]), 498)
    o = orders(line("#5200", "2026-11-01T22:00:00Z", "2026-11-06T01:00:00Z"),
               line("#5008", "2026-10-29T01:00:00Z", "2026-11-06T01:00:00Z"))
    fwd, back = s.build_requests(st, s.plan_sheet(st, o, D(2026, 11, 8)))
    cps = [r["copyPaste"] for r in fwd if "copyPaste" in r]
    assert {c["pasteType"] for c in cps} == {"PASTE_FORMAT", "PASTE_DATA_VALIDATION"}
    assert cps[0]["source"]["startRowIndex"] == 1 and cps[0]["destination"]["endColumnIndex"] == 12
    assert len(back) == 4   # cell restore, new-row values, new-row link, holiday
    assert back[0]["updateCells"]["rows"][0]["values"][0] == {"userEnteredValue": {"stringValue": "Open – overdue"}}


def test_append_grows_grid_when_full():
    st = s.build_state(FL, fl_values([fl_row(5008, disp="x")]), 2)
    o = orders(line("#5200", "2026-11-01T22:00:00Z", "2026-11-06T01:00:00Z"))
    fwd, back = s.build_requests(st, s.plan_sheet(st, o, D(2026, 11, 8)))
    assert fwd[0]["appendDimension"]["length"] == 1 and "deleteDimension" in back[-1]


def test_checks():
    good = btk_values([btk_row(1), btk_row(2, status="Not yet dispatched")])
    assert s.sheet_problems(BT, good) == []
    bad = btk_values([btk_row(1), btk_row(2, status="Not yet dispatched")], counts=(1, 1, 3))
    assert len(s.sheet_problems(BT, bad)) == 1
    err = fl_values([fl_row(1)])
    err[1][3] = "#REF!"
    assert s.sheet_problems(FL, err) == ["Order Fault Log: D2 shows #REF!"]


def test_should_run(capsys):
    s.cmd_should_run(CFG, type("A", (), {"today": "2026-11-10"}))
    s.cmd_should_run(CFG, type("A", (), {"today": "2026-11-11"}))
    s.cmd_should_run(CFG, type("A", (), {"today": "2026-12-01"}))   # 21 days after anchor
    out = capsys.readouterr().out.split("\n")
    assert out[0].startswith("RUN") and out[1].startswith("SKIP") and out[2].startswith("SKIP")


# ---- part-dispatched orders ------------------------------------------------

def test_outstanding_field_parsing():
    o = s.parse_order_line("#7 | 2026-11-01T00:00:00Z | - | - | Customer | Y | - | BTK | 2@New3PL")
    assert o["outstanding"] == 2 and o["outstanding_location"] == "New3PL"
    o = s.parse_order_line("#7 | 2026-11-01T00:00:00Z | - | - | Customer | Y | - | BTK")   # old 8-field line
    assert o["outstanding"] == 0 and o["outstanding_location"] is None
    with pytest.raises(s.SweepError):
        s.parse_order_line("#7 | 2026-11-01T00:00:00Z | - | - | Customer | Y | - | BTK | two@BTK")


def test_part_dispatched_order_counts_as_not_dispatched():
    # Like #5001: placed Wed 28 Oct, one parcel from BTK on Fri 30 Oct (on time),
    # one item moved to New3PL and still waiting on Sun 8 Nov.
    raw = s.parse_order_line("#5001 | 2026-10-27T14:03:48Z | - | - | Customer | Y | "
                             "2026-10-30T01:26:44Z@SUCCESS@BTK | BTK | 1@New3PL")
    o = s.evaluate(raw, HOL, D(2026, 11, 8), TZ, MAP, 2)
    assert o.dispatched is None and o.late and o.outstanding == 1
    assert o.location == "New3PL" and o.tpl == "Precision"
    p = s.plan_sheet(s.build_state(FL, FL_HEAD, 100), {5001: o}, D(2026, 11, 8))
    assert [a.number for a in p.appends] == [5001]
    assert "part dispatched, 1 unit(s) still to ship" in "\n".join(s.describe(p, s.build_state(FL, FL_HEAD, 100),
                                                                              {"BTK": dt.time(12), "Precision": dt.time(6)}))


def test_part_dispatched_not_late_yet_is_left_alone():
    raw = s.parse_order_line("#9 | 2026-11-03T22:00:00Z | - | - | Customer | Y | "
                             "2026-11-04T01:00:00Z@SUCCESS@BTK | BTK | 1@BTK")
    o = s.evaluate(raw, HOL, D(2026, 11, 5), TZ, MAP, 2)     # due Fri 6
    assert o.dispatched is None and not o.late


def test_open_row_filled_with_last_parcel_date_when_complete():
    # Row added while part dispatched; now both parcels are out (30 Oct and 10 Nov).
    raw = s.parse_order_line("#5001 | 2026-10-27T14:03:48Z | - | - | Customer | Y | "
                             "2026-10-30T01:26:44Z@SUCCESS@BTK;2026-11-10T01:00:00Z@SUCCESS@New3PL | BTK | -")
    o = s.evaluate(raw, HOL, D(2026, 11, 12), TZ, MAP, 2)
    assert o.dispatched == D(2026, 10, 30) and o.completed == D(2026, 11, 10)
    values = FL_HEAD + [["5001", "", "", "", "", "", "", "Precision", "", "", s.FL_OPEN]]
    st = s.build_state(FL, values, 100)
    p = s.plan_sheet(st, {5001: o}, D(2026, 11, 12))
    filled = [c for c in p.changes if c.col == FL.dispatched_col]
    assert filled and filled[0].new == D(2026, 11, 10)
    assert any(c.col == FL.status_col and c.new == s.FL_LATE for c in p.changes)


def test_fully_dispatched_split_order_unchanged():
    # Existing rule kept for orders with nothing left: first parcel counts.
    raw = s.parse_order_line("#3 | 2026-11-01T22:00:00Z | - | - | Customer | Y | "
                             "2026-11-07T00:00:00Z@SUCCESS@BTK;2026-11-06T00:00:00Z@SUCCESS@New3PL | BTK | -")
    o = s.evaluate(raw, HOL, D(2026, 11, 8), TZ, MAP, 2)
    assert o.dispatched == D(2026, 11, 6) and o.tpl == "Precision" and o.outstanding == 0


# ---- the BTK sheet never names another 3PL --------------------------------

def test_btk_never_mention_guard():
    never = CFG["btk_register"]["never_mention"]
    assert "Precision" in never and "New3PL" in never
    assert s.check_never_mention("BTK", [["#5001", "moved to precision"]], never)
    assert s.check_never_mention("BTK", {"requests": [{"x": "NEW3PL"}]}, never)
    assert not s.check_never_mention("BTK", [["#5001", "Dispatched late", "BTK email 9 Nov"]], never)


def test_btk_rows_never_carry_another_3pl():
    # A Precision order is never added to the BTK sheet, and BTK rows have no 3PL column.
    o = orders(line("#1", "2026-11-01T22:00:00Z", assigned="New3PL"),
               line("#2", "2026-11-01T22:00:00Z", assigned="BTK"))
    st = s.build_state(BT, [["t"], ["status as at 1 Nov 2026"]] + [[]] * 6 + [["h"]], 100)
    p = s.plan_sheet(st, o, D(2026, 11, 8))
    assert [a.number for a in p.appends] == [2]
    fwd, _ = s.build_requests(st, p)
    assert not s.check_never_mention("BTK", fwd, CFG["btk_register"]["never_mention"])


# ---- numbered Fault Log statuses ("1. Open – overdue" ... "5. Closed") ------

def test_config_uses_numbered_fault_log_statuses():
    assert FL.open_status == "1. Open – overdue" and FL.late_status == "4. Dispatched late"
    assert BT.open_status == "Not yet dispatched" and BT.late_status == "Dispatched late"


def test_status_key():
    k = s.status_key
    assert k("1. Open – overdue") == k("Open – overdue") == k("Open - overdue") == k(" 1) open — Overdue ")
    for other in ("2. Raised with 3PL", "3. Customer contacted", "4. Dispatched late", "5. Closed"):
        assert k(other) != k("Open – overdue")


def test_numbered_and_old_open_rows_flip_but_manual_statuses_stay():
    st = s.build_state(FL, fl_values([fl_row(5008, status="1. Open – overdue"),
                                      fl_row(5009, status="Open – overdue"),
                                      fl_row(5010, status="2. Raised with 3PL"),
                                      fl_row(5011, status="3. Customer contacted"),
                                      fl_row(5012, status="5. Closed")]), 498)
    o = orders(*[line(f"#{n}", "2026-10-29T01:00:00Z", "2026-11-06T01:00:00Z") for n in range(5008, 5013)])
    p = s.plan_sheet(st, o, D(2026, 11, 8))
    status = {c.row: c.new for c in p.changes if c.col == FL.status_col}
    assert status == {2: "4. Dispatched late", 3: "4. Dispatched late"}
    assert {c.row for c in p.changes if c.col == FL.dispatched_col} == {2, 3, 4, 5, 6}


def test_new_fault_log_rows_use_dropdown_values():
    o = orders(line("#5300", "2026-11-01T22:00:00Z", "2026-11-06T01:00:00Z"),
               line("#5301", "2026-11-01T22:00:00Z"))
    assert s.new_row_cells(FL, 70, o[5300])[10] == {"stringValue": "4. Dispatched late"}
    assert s.new_row_cells(FL, 71, o[5301])[10] == {"stringValue": "1. Open – overdue"}
    assert s.new_row_cells(BT, 70, o[5301])[8] == {"stringValue": "Not yet dispatched"}


# ---- personalised orders: 13 business days; dispatch = first carrier scan -----
# Customer promise 7-13 business days from the original order date. Shopify marks a
# personalised order fulfilled when its label is made (the handover to AusCraft),
# days before the carrier first scans the parcel, so a parcel counts as dispatched
# at its first carrier scan. Real examples from Shopify:
#   #5190 placed Fri 13 Nov, "fulfilled" 19 Nov, first Australia Post scan 29 Nov (UTC).

PERS = s.personal_cfg(CFG)
XMAS = {D(2026, 11, 3), D(2026, 12, 25), D(2026, 12, 28), D(2027, 1, 1)}
CFGP = dict(CFG, personalisation=PERS)


def pline(name, created, fuls="-", tags="Personalisation", assigned="New3PL", outs="-", note="-"):
    return f"{name} | {created} | - | {tags} | Customer | Y | {fuls} | {assigned} | {outs} | {note}"


def pev(ln, today=D(2026, 12, 5), hol=HOL):
    return s.evaluate(s.parse_order_line(ln), hol, today, TZ, MAP, 2, PERS)


def evall(*lines, today=D(2026, 12, 5), hol=XMAS):
    raw = {s.order_number(l.split(" | ")[0]): s.parse_order_line(l) for l in lines}
    return s.evaluate_all(raw, hol, today, TZ, CFGP)


L5190 = pline("#5190", "2026-11-13T10:52:03Z", "2026-11-19T05:48:27Z@SUCCESS@New3PL@2026-11-29T21:14:19Z")


def test_personalised_config():
    c = CFG["personalisation"]
    assert c["tag"] == "Personalisation" and c["promise_business_days"] == 13
    assert c["writes_enabled"] is False                       # off until the A/B layout + evidence dry run is approved
    assert "2027-10-01" not in CFG["vic_public_holidays"]     # AFL Grand Final Friday 2027: not confirmed
    assert any(u["year"] == 2027 for u in CFG["unconfirmed_holidays"])
    assert {"2026-12-25", "2026-12-28", "2027-01-01", "2027-01-26"} <= set(CFG["vic_public_holidays"])
    assert "AusCraft" in CFG["btk_register"]["never_mention"]


def test_due_is_13_business_days_from_order_date():
    o = pev(L5190)
    assert o.personalised and o.due == D(2026, 12, 2)         # Fri 13 Nov + 13 business days


def test_christmas_holidays_push_the_deadline():
    placed = "2026-12-10T22:00:00Z"                           # Fri 11 Dec, 9am Melbourne
    with_hols = pev(pline("#6300", placed), hol=HOL)          # config adds Christmas and the close-down
    assert with_hols.due == D(2027, 1, 11)                    # 14-22 Dec = 7 days; closed 23 Dec-3 Jan; 4-11 Jan
    assert s.workday(D(2026, 12, 11), 13, HOL) == D(2026, 12, 30)   # what the sheet alone would say


def test_on_time_uses_first_carrier_scan_not_handover():
    o = pev(L5190)
    assert o.dispatched == D(2026, 11, 30) and not o.late     # 29 Nov 21:14 UTC = 30 Nov Melbourne
    assert "first scanned" in o.basis


def test_handover_without_scan_is_not_dispatch():
    ln = pline("#5870", "2026-11-29T07:55:00Z", "2026-12-11T03:38:00Z@SUCCESS@New3PL@-")
    assert not pev(ln, today=D(2026, 12, 16)).late            # placed Sun 29 Nov: due Wed 16 Dec
    o = pev(ln, today=D(2026, 12, 17))
    assert o.dispatched is None and o.late and "handover" in o.basis


def test_personalised_needs_scan_field():
    with pytest.raises(s.SweepError):
        pev(pline("#1", "2026-11-13T10:52:03Z", "2026-11-19T05:48:27Z@SUCCESS@New3PL"))


def test_split_personalised_order_waits_for_every_item():
    bt = "2026-11-15T21:18:45Z@SUCCESS@BTK@2026-11-16T08:57:08Z"
    part = pev(pline("#5239", "2026-11-14T22:40:04Z", bt, outs="1@New3PL"), today=D(2026, 11, 27))
    assert part.dispatched is None and "not sent yet" in part.basis
    both = pev(pline("#5239", "2026-11-14T22:40:04Z",
                     bt + ";2026-11-19T05:48:48Z@SUCCESS@New3PL@2026-11-25T15:49:40Z"), today=D(2026, 12, 7))
    assert both.dispatched == D(2026, 11, 26) and not both.late   # due Thu 3 Dec


def test_note_links_from_real_notes():
    assert s.note_links(5989, "Replacement lid for personalisation. Previous order #5318.") == [(5989, 5318)]
    assert s.note_links(6052, "Replacement order for 5655") == [(6052, 5655)]
    assert s.note_links(6051, "Replacement personalisation items for #5796") == [(6051, 5796)]
    assert s.note_links(5396, "Processed at $0, no refund: customer got replacement order #5554.") == [(5554, 5396)]
    assert s.note_links(5459, "drawer 75814 moved to #6575 ($0, ships from Precision)") == [(6575, 5459)]
    assert s.note_links(6049, "Personalisation replacement item") == []
    assert s.note_links(5554, "#5396 fulfilled without perso. Return label issued.") == []
    assert s.note_links(6218, "Refund applied to #6446 replacement order.") == [(6446, 6218)]
    assert s.note_links(6656, "A Customer #6334 | MONOGRAM: ABC | BTK to Auscraft", ["Personalisation", "REPLACEMENT"]) \
        == [(6656, 6334)]
    assert s.note_links(6656, "A Customer #6334 | MONOGRAM: ABC", ["Personalisation"]) == []
    assert s.note_links(6937, "Replacement for #6568: 2nd Personalised Taupe box never reached the customer") \
        == [(6937, 6568)]


def test_replacement_keeps_original_date_and_waits_for_replacement():
    orig = pline("#5318", "2026-11-16T13:04:33Z", "2026-11-19T05:49:14Z@SUCCESS@New3PL@2026-11-25T07:12:59Z")
    repl = pline("#5989", "2026-11-30T23:22:00Z",
                 "2026-12-06T23:58:00Z@CANCELLED@BTK@-;2026-12-18T04:50:00Z@SUCCESS@BTK@2026-12-18T07:00:00Z",
                 assigned="BTK", note='"Replacement lid for personalisation. Previous order #5318."')
    ev = evall(orig, repl, today=D(2026, 12, 20))
    for n in (5318, 5989):
        o = ev[n]
        assert o.chain == (5318, 5989) and o.root == 5318
        assert o.order_date == D(2026, 11, 17) and o.due == D(2026, 12, 4)   # clock not restarted
        assert o.dispatched == D(2026, 12, 18) and o.late
    alone = evall(repl, today=D(2026, 12, 20))[5989]
    assert alone.due == D(2026, 12, 18) and not alone.late             # what restarting would wrongly say


def test_replaced_order_without_tracking_does_not_block_chain():
    orig = pline("#5396", "2026-11-18T21:14:38Z", "2026-11-22T23:12:19Z@SUCCESS@New3PL@-",
                 note='"Processed at $0, no refund: customer got replacement order #5554."')
    repl = pline("#5554", "2026-11-22T23:05:00Z", "2026-11-25T04:30:00Z@SUCCESS@New3PL@2026-11-30T01:00:00Z")
    o = evall(orig, repl, today=D(2026, 12, 20))[5396]
    assert o.chain == (5396, 5554) and o.dispatched == D(2026, 11, 30) and not o.late   # due 8 Dec


def test_chain_gets_one_row_under_the_original():
    orig = pline("#5318", "2026-11-16T13:04:33Z", "2026-11-19T05:49:14Z@SUCCESS@New3PL@2026-11-25T07:12:59Z")
    repl = pline("#5989", "2026-11-30T23:22:00Z", "2026-12-18T04:50:00Z@SUCCESS@BTK@2026-12-18T07:00:00Z",
                 assigned="BTK", note='"Previous order #5318."')
    ev = evall(orig, repl, today=D(2026, 12, 20))
    st = s.build_state(FL, fl_values([fl_row(5008, disp="x")]), 498)
    p = s.plan_sheet(st, ev, D(2026, 12, 20), PERS, XMAS)
    assert [a.number for a in p.appends] == [5318]
    # Same chain but the replacement's parcel has no carrier scan: not proof it is outstanding.
    unscanned = pline("#5989", "2026-11-30T23:22:00Z", "2026-12-18T04:50:00Z@SUCCESS@BTK@-", assigned="BTK",
                      note='"Previous order #5318."')
    p2 = s.plan_sheet(st, evall(orig, unscanned, today=D(2026, 12, 20)), D(2026, 12, 20), PERS, XMAS)
    assert p2.appends == [] and any("#5318" in f and "missing carrier scan" in f for f in p2.flags)
    cells = s.new_row_cells(FL, 3, ev[5318])
    assert cells[3] == {"formulaValue": "=WORKDAY(B3,13,$N$2:$N)"}
    assert cells[6] == {"formulaValue": '=IF(E3="","",NETWORKDAYS(D3+1,E3,$N$2:$N))'}
    assert cells[11]["stringValue"].startswith("Personalised: customer promise 7-13 business days, due 4 Dec 2026")


def fl_row_m(num, disp="", status="1. Open – overdue", notes="", m=""):
    return [str(num), "Fri 13 Nov 2026", "9:52 pm", "Fri 20 Nov 2026", disp, "", "", "Precision", "x", "",
            status, notes, m]


def test_on_time_personalised_rows_are_removed_unless_people_wrote_on_them():
    st = s.build_state(FL, fl_values([
        fl_row_m(5190, "Thu 19 Nov 2026", "5. Closed", "Personalised order: weekly monogram batch (Wed 18 Nov, due Fri 20 Nov), not late"),
        fl_row_m(5239, "Thu 19 Nov 2026", "5. Closed", "", "Gorgias 01 Dec: customer confirms receipt"),
        fl_row_m(5203, "Thu 19 Nov 2026", "3. Customer contacted", ""),
        fl_row_m(5205, "Thu 19 Nov 2026", "4. Dispatched late", "called customer about initials"),
    ]), 498)
    lines = [pline(f"#{n}", "2026-11-13T22:00:00Z", "2026-11-19T05:48:00Z@SUCCESS@New3PL@2026-11-27T01:00:00Z")
             for n in (5190, 5239, 5203, 5205)]
    p = s.plan_sheet(st, evall(*lines, today=D(2026, 12, 20)), D(2026, 12, 20), PERS, XMAS)
    assert [(r, n) for r, n, _ in p.removes] == [(2, 5190)]
    assert len(p.reviews) == 3 and all("kept because" in x for x in p.reviews)
    assert p.changes == []


def test_late_personalised_row_is_corrected():
    st = s.build_state(FL, fl_values([
        fl_row_m(5318, "Thu 19 Nov 2026", "5. Closed",
                 "Personalised order: weekly monogram batch (Wed 18 Nov, due Fri 20 Nov), not late", "Viktor context"),
        fl_row_m(5870, "Fri 11 Dec 2026", "4. Dispatched late", ""),
        fl_row_m(5871, "", "3. Customer contacted", "rang customer"),
    ]), 498)
    st.rows[2][3] = "Fri 20 Nov 2026"
    orig = pline("#5318", "2026-11-16T13:04:33Z", "2026-11-19T05:49:14Z@SUCCESS@New3PL@2026-11-25T07:12:59Z")
    repl = pline("#5989", "2026-11-30T23:22:00Z", "2026-12-18T04:50:00Z@SUCCESS@BTK@2026-12-18T07:00:00Z",
                 assigned="BTK", note='"Previous order #5318."')
    handover = pline("#5870", "2026-11-29T07:55:00Z", "2026-12-11T03:38:00Z@SUCCESS@New3PL@-")
    human = pline("#5871", "2026-11-29T07:55:00Z", "2026-12-11T03:38:00Z@SUCCESS@New3PL@-")
    p = s.plan_sheet(st, evall(orig, repl, handover, human, today=D(2026, 12, 21)), D(2026, 12, 21), PERS, XMAS)
    ch = {(c.row, c.col): c.new for c in p.changes}
    assert all(c.personal for c in p.changes) and not p.removes
    assert ch[(2, 4)] == D(2026, 12, 18)                                  # E: replacement's scan
    assert ch[(2, 3)] == "=WORKDAY(B2,13,$N$2:$N)" and isinstance(ch[(2, 3)], s.Formula)
    assert ch[(2, 6)] == '=IF(E2="","",NETWORKDAYS(D2+1,E2,$N$2:$N))'
    assert ch[(2, 10)] == "4. Dispatched late"                             # machine "Closed" reopened
    assert ch[(2, 11)].startswith("Personalised: customer promise 7-13 business days, due 4 Dec 2026 (with #5989)")
    assert all(col != 12 for _, col in ch)                                 # column M never written
    assert (3, 4) not in ch and (3, 10) not in ch                          # handover only, no scan: not
    assert any(f.startswith("row 3 #5870") for f in p.flags)                # proof either way -> flagged
    assert (4, 10) not in ch and (4, 11) not in ch                         # people's status/note kept


def snapshot_for(rows, width=13):
    return {r: [{"userEnteredValue": {"stringValue": f"r{r}c{c}"}} for c in range(width)] for r in rows}


def test_removal_requests_keep_holiday_column_and_roll_back_exactly():
    st = s.build_state(FL, fl_values([fl_row(5008, disp="x"), fl_row(5190, disp="x"), fl_row(5191, disp="x")]), 498)
    plan = s.Plan(FL, removes=[(3, 5190, "on time"), (4, 5191, "on time")],
                  holiday_adds=[(2, D(2026, 11, 3)), (3, D(2026, 12, 25))])
    with pytest.raises(s.SweepError):
        s.build_requests(st, plan, {})                                       # no snapshot, no write
    fwd, back = s.build_requests(st, plan, snapshot_for([3, 4]))
    dels = [r["deleteRange"]["range"] for r in fwd if "deleteRange" in r]
    assert [d["startRowIndex"] for d in dels] == [3, 2]                      # bottom-up
    assert all(d["startColumnIndex"] == 0 and d["endColumnIndex"] == 13 for d in dels)   # A..M, never N
    ins = [r["insertRange"]["range"]["startRowIndex"] for r in back if "insertRange" in r]
    assert ins == [2, 3]                                                     # top-down on undo
    assert back[1]["updateCells"]["rows"][0]["values"][0] == {"userEnteredValue": {"stringValue": "r3c0"}}
    clear = [r["repeatCell"] for r in fwd if "repeatCell" in r]
    assert len(clear) == 1 and clear[0]["cell"] == {} and clear[0]["fields"] == "userEnteredValue"
    assert clear[0]["range"]["startRowIndex"] == 1 and clear[0]["range"]["endRowIndex"] == 498   # N2:N498 emptied
    assert clear[0]["range"]["startColumnIndex"] == 13 and clear[0]["range"]["endColumnIndex"] == 14
    hol = [r["updateCells"] for r in fwd if "updateCells" in r and r["updateCells"]["range"]["startColumnIndex"] == 13]
    assert hol[1]["rows"][0]["values"][0]["userEnteredValue"] == {"numberValue": 46381}     # 25 Dec in N3
    undo_clear = [r for r in back if "repeatCell" in r]
    assert len(undo_clear) == 1                                                              # empty again, then
    undo = [r["updateCells"] for r in back if "updateCells" in r and r["updateCells"]["range"]["startColumnIndex"] == 13]
    assert back.index(undo_clear[0]) < back.index({"updateCells": undo[0]})
    assert undo[0]["range"]["startRowIndex"] == 1                                            # 3 Nov back in N2


def test_holiday_column_is_rewritten_when_holidays_are_missing():
    st = s.build_state(FL, fl_values([fl_row(5008, disp="x"), fl_row(5009, disp="x")]), 498)
    p = s.plan_sheet(st, {}, D(2026, 12, 20), PERS, XMAS)
    # Official holidays only: the close-down (23-24 Dec ...) is not written to the calendar.
    assert p.holiday_adds[:4] == [(2, D(2026, 11, 3)), (3, D(2026, 12, 25)), (4, D(2026, 12, 28)),
                                  (5, D(2027, 1, 1))]
    bt = s.build_state(BT, btk_values([btk_row(5008, disp="x")]), 500)
    assert s.plan_sheet(bt, {}, D(2026, 12, 20), PERS, XMAS).holiday_adds[0] == (9, D(2026, 11, 3))
    complete = dict(PERS, _holidays=set(XMAS), _sheet_holidays=set(XMAS))
    st2 = s.build_state(FL, fl_values([fl_row(5008, disp="x")]), 498)
    st2.holidays = set(XMAS)
    assert s.plan_sheet(st2, {}, D(2026, 12, 20), complete, XMAS).holiday_adds == []   # nothing missing: no rewrite


def test_holiday_formula_errors_only_tolerated_when_the_rewrite_will_be_written():
    cells = s.problem_cells(["Order Fault Log: D2 shows #VALUE!", "Order Fault Log: J9 shows #VALUE!",
                             "BTK Service Register: B4 (Orders dispatched late) shows '3' but the rows give 4"])
    assert cells[:2] == [("D", "#VALUE!"), ("J", "#VALUE!")] and cells[2][0] == ""
    assert set("DFGIJ") == set(s.HOLIDAY_FORMULA_COLS["fault_log"])


def test_writes_off_keeps_only_standard_actions():
    st = s.build_state(FL, fl_values([fl_row_m(5870, "Fri 11 Dec 2026", "4. Dispatched late", "")]), 498)
    ev = evall(pline("#5870", "2026-11-29T07:55:00Z", "2026-12-11T03:38:00Z@SUCCESS@New3PL@2026-12-21T00:00:00Z"),
               line("#5900", "2026-11-29T22:00:00Z", "2026-12-04T00:00:00Z"), today=D(2026, 12, 21))
    p = s.plan_sheet(st, ev, D(2026, 12, 21), PERS, XMAS)
    std = s.only_standard(p)
    assert p.changes and not std.changes and not std.holiday_adds and not std.removes
    assert [a.number for a in std.appends] == [5900]


def test_btk_personalised_rows_use_13_day_formulas_and_never_name_auscraft():
    o = evall(pline("#6400", "2026-11-29T22:00:00Z", "2026-12-21T00:00:00Z@SUCCESS@BTK@2026-12-21T05:00:00Z",
                    assigned="BTK"), today=D(2026, 12, 22))[6400]
    cells = s.new_row_cells(BT, 90, o)
    assert cells[4] == {"formulaValue": "=WORKDAY(B90,13,$L$9:$L)"}
    assert cells[7] == {"formulaValue": '=IF(F90="","",NETWORKDAYS(E90+1,F90,$L$9:$L))'}
    assert not s.check_never_mention("x", cells, CFG["btk_register"]["never_mention"])
    assert s.check_never_mention("x", [{"stringValue": "Sent to Auscraft"}], CFG["btk_register"]["never_mention"])


# ---- split orders: 3PL = the warehouse(s) still holding unsent items ---------
# Real orders: #5958/#5966/#5976 were split New3PL (Precision) + BTK. Precision
# sent its part on 5 Dec; BTK still has White Classic lid 70957 (+70959 on #5976).

def sev(ln, today=D(2026, 12, 5)):
    return s.evaluate(s.parse_order_line(ln), HOL, today, TZ, MAP, 2)


L5958_NOW = ("#5958 | 2026-11-30T11:19:56Z | - | Split-Fulfilment | Customer | Y | "
             "2026-12-05T04:37:48Z@SUCCESS@New3PL | New3PL | 1@BTK")
L5958_BEFORE = ("#5958 | 2026-11-30T11:19:56Z | - | Split-Fulfilment | Customer | Y | - | New3PL | "
                "2@New3PL;1@BTK")


def test_outstanding_lists_every_warehouse():
    r = s.parse_order_line(L5958_BEFORE)
    assert r["outstanding"] == 3 and r["outstanding_locations"] == ["New3PL", "BTK"]
    old = s.parse_order_line("#1 | 2026-11-30T11:19:56Z | - | - | Customer | Y | - | BTK | 1@New3PL")
    assert old["outstanding_locations"] == ["New3PL"]          # single-warehouse format still reads
    with pytest.raises(s.SweepError):
        s.parse_order_line("#1 | 2026-11-30T11:19:56Z | - | - | Customer | Y | - | BTK | 1@BTK;oops")


def test_part_sent_split_order_goes_to_warehouse_still_holding_items():
    o = sev(L5958_NOW)
    assert o.late and o.split and o.dispatched is None
    assert o.tpls == ("BTK",) and o.tpl == "BTK"               # not Precision, which sent its part


def test_unsent_split_order_is_recorded_under_both():
    o = sev(L5958_BEFORE, today=D(2026, 12, 3))
    assert o.late and o.split and o.tpls == ("BTK", "Precision") and o.tpl == "BTK + Precision"


def test_single_warehouse_order_unchanged():
    o = sev("#1 | 2026-11-30T11:19:56Z | - | - | Customer | Y | - | New3PL | 1@New3PL")
    assert not o.split and o.tpl == "Precision"
    done = sev("#2 | 2026-11-30T11:19:56Z | - | - | Customer | Y | 2026-12-04T00:00:00Z@SUCCESS@New3PL | New3PL | -")
    assert not done.split and done.tpl == "Precision"


def test_open_fault_log_row_3pl_corrected_and_btk_register_gets_it():
    fl = s.build_state(FL, fl_values([fl_row(5958, status="1. Open – overdue")]), 498)
    fl.rows[2][7] = "Precision"
    o = {5958: sev(L5958_NOW)}
    p = s.plan_sheet(fl, o, D(2026, 12, 5))
    assert [(c.row, c.col, c.old, c.new) for c in p.changes] == [(2, 7, "Precision", "BTK")]
    bt = s.build_state(BT, btk_values([btk_row(5008, disp="x")]), 500)
    pb = s.plan_sheet(bt, o, D(2026, 12, 5))
    assert [a.number for a in pb.appends] == [5958]
    # Recorded under both: still goes to BTK's register; Fault Log H names both
    both = {5958: sev(L5958_BEFORE, today=D(2026, 12, 3))}
    assert [a.number for a in s.plan_sheet(bt, both, D(2026, 12, 3)).appends] == [5958]
    assert s.new_row_cells(FL, 3, both[5958])[7] == {"stringValue": "BTK + Precision"}
    # BTK's register rows never name the other warehouse
    assert not s.check_never_mention("x", s.new_row_cells(BT, 3, both[5958]), CFG["btk_register"]["never_mention"])


def test_3pl_not_rewritten_once_dispatched_or_for_unsplit_orders():
    fl = s.build_state(FL, fl_values([fl_row(5958, disp="Mon 7 Dec 2026"),
                                      fl_row(1, status="1. Open – overdue")]), 498)
    fl.rows[2][7] = "Precision"
    fl.rows[3][7] = "Somewhere"
    o = {5958: sev(L5958_NOW), 1: sev("#1 | 2026-11-30T11:19:56Z | - | - | Customer | Y | - | New3PL | 1@New3PL")}
    assert all(c.col != 7 for c in s.plan_sheet(fl, o, D(2026, 12, 5)).changes)


def test_precision_only_split_remainder_stays_out_of_btk_register():
    o = {7: sev("#7 | 2026-11-30T11:19:56Z | - | - | Customer | Y | "
                "2026-12-01T00:00:00Z@SUCCESS@BTK | BTK | 1@New3PL")}
    assert o[7].tpls == ("Precision",)
    bt = s.build_state(BT, btk_values([btk_row(5008, disp="x")]), 500)
    assert s.plan_sheet(bt, o, D(2026, 12, 5)).appends == []


# ---- fixes found by the 1-2 Jan 2027 dry run ---------------------------------

def test_live_path_uses_config_holidays():
    # evaluate_all with the plain config (as cmd_plan calls it) must exclude 25 and 28 Dec.
    raw = {6195: s.parse_order_line(pline("#6195", "2026-12-09T02:16:34Z", outs="1@New3PL"))}
    o = s.evaluate_all(raw, HOL, D(2027, 1, 2), TZ, CFG)[6195]
    assert o.due == D(2027, 1, 7) and not o.late                # 10-22 Dec = 9 days; closed to 3 Jan; 4-7 Jan
    assert s.evaluate_all(raw, HOL, D(2027, 1, 8), TZ, CFG)[6195].late


def test_personalised_order_with_nothing_to_ship_is_excluded():
    o = evall(pline("#5160", "2026-11-13T05:07:24Z"), today=D(2027, 1, 2))[5160]
    assert o.excluded == "nothing to ship"
    st = s.build_state(FL, fl_values([fl_row(5008, disp="x")]), 498)
    assert s.plan_sheet(st, {5160: o}, D(2027, 1, 2), PERS, XMAS).appends == []


def test_replacement_row_keeps_the_original_deadline_as_a_date():
    orig = pline("#5318", "2026-11-16T13:04:33Z", "2026-11-19T05:49:14Z@SUCCESS@New3PL@2026-11-25T07:12:59Z")
    repl = pline("#5989", "2026-11-30T23:22:00Z", "2026-12-18T04:50:00Z@SUCCESS@BTK@2026-12-18T07:00:00Z",
                 assigned="BTK", note='"Previous order #5318."')
    ev = evall(orig, repl, today=D(2027, 1, 2))
    assert s.personal_due_value(BT, 85, ev[5989], 13) == D(2026, 12, 4)          # not WORKDAY(B85, 13)
    assert isinstance(s.personal_due_value(FL, 3, ev[5318], 13), s.Formula)
    assert "original #5318" in s.personal_note(ev[5989], "7-13 business days")


def test_note_says_why_an_order_is_not_counted_as_dispatched():
    o = evall(pline("#5870", "2026-11-29T07:55:00Z", "2026-12-11T03:38:00Z@SUCCESS@New3PL@-"), today=D(2027, 1, 2))[5870]
    assert s.personal_note(o, "7-13 business days").endswith("label made but no carrier scan yet (handover is not dispatch)")


def test_btk_register_judges_btk_part_handover_counts():
    # #6446 replaces #6218's box: BTK handed it over 22 Dec (no carrier scan). Due 30 Dec from #6218's date.
    orig = pline("#6218", "2026-12-09T10:43:21Z", note='"Refund applied to #6446 replacement order."')
    repl = pline("#6446", "2026-12-14T06:03:30Z", "2026-12-22T03:27:22Z@SUCCESS@BTK@-", tags="REPLACEMENT",
                 assigned="BTK", note='"Monogram: ABC. Replaces the box on #6218."')
    ev = evall(orig, repl, today=D(2027, 1, 8))                               # due 7 Jan (close-down skipped)
    assert ev[6446].late and ev[6446].dispatched is None                      # Fault Log: not dispatched to customer
    assert ev[6446].btk_involved and ev[6446].btk_done == D(2026, 12, 22)
    bt = s.build_state(BT, btk_values([btk_row(6446, disp="22 Dec 2026")]), 500)
    p = s.plan_sheet(bt, ev, D(2027, 1, 8), PERS, XMAS)
    assert [(r, n) for r, n, _ in p.removes] == [(9, 6446)]                  # BTK's part was on time


def test_btk_part_sent_without_scan_is_not_added_to_btk_register():
    # #5895: BTK part marked fulfilled 30 Nov without tracking; personalised part went via AusCraft.
    o = evall(pline("#5895", "2026-11-29T15:45:00Z", "2026-11-30T00:33:00Z@SUCCESS@BTK@-;"
                    "2026-12-04T10:09:00Z@SUCCESS@New3PL@-", assigned="BTK"), today=D(2027, 1, 2))
    assert o[5895].late                                                      # Fault Log: no scans, overdue
    bt = s.build_state(BT, btk_values([btk_row(5008, disp="x")]), 500)
    assert s.plan_sheet(bt, o, D(2027, 1, 2), PERS, XMAS).appends == []       # BTK's part done 30 Nov, on time
    st = s.build_state(FL, fl_values([fl_row(5008, disp="x")]), 498)
    fp = s.plan_sheet(st, o, D(2027, 1, 2), PERS, XMAS)
    assert fp.appends == [] and o[5895].unconfirmed                           # Fault Log: flagged, not opened
    assert any(f.startswith("#5895") for f in fp.flags)


def test_btk_still_holding_personalised_items_is_late_in_btk_register():
    o = evall(pline("#7001", "2026-12-01T00:00:00Z", assigned="BTK", outs="1@BTK"), today=D(2027, 1, 2))
    bt = s.build_state(BT, btk_values([btk_row(5008, disp="x")]), 500)
    assert [a.number for a in s.plan_sheet(bt, o, D(2027, 1, 2), PERS, XMAS).appends] == [7001]


def test_only_auscraft_parcels_need_a_carrier_scan():
    # #5895: personalised box via AusCraft (39GK, scanned 4 Dec) + BTK standard items sent 30 Nov without tracking.
    ln = pline("#5895", "2026-11-29T15:45:59Z",
               "2026-12-04T10:09:58Z@SUCCESS@New3PL@2026-12-04T01:45:33Z@P;2026-11-30T00:33:40Z@SUCCESS@BTK@-@-",
               assigned="BTK")
    o = pev(ln, today=D(2027, 1, 2))
    assert o.dispatched == D(2026, 12, 4) and not o.late and "dispatched" in o.basis
    # #6099: customer asked for no initials; Precision sent the plain box directly (no Shopify scans).
    plain = pev(pline("#6099", "2026-12-06T11:30:30Z", "2026-12-12T11:23:42Z@SUCCESS@New3PL@-@-"), today=D(2027, 1, 2))
    assert plain.dispatched == D(2026, 12, 12) and not plain.late
    # An AusCraft parcel without a scan is still not dispatch.
    auscraft = pev(pline("#5532", "2026-11-22T08:44:28Z", "2026-11-25T04:30:06Z@SUCCESS@New3PL@-@P"), today=D(2027, 1, 2))
    assert auscraft.dispatched is None and auscraft.late


def test_parcel_kind_must_be_p_or_dash():
    with pytest.raises(s.SweepError):
        s.parse_order_line(pline("#1", "2026-11-22T08:44:28Z", "2026-11-25T04:30:06Z@SUCCESS@New3PL@-@X"))
    assert CFG["personalisation"]["auscraft_tracking_prefixes"] == ["39GK"]


def test_scan_on_cancelled_rerecorded_fulfilment_counts():
    # #5870: AusCraft parcel scanned 6 Dec, delivered 8 Dec; Shopify cancelled it and re-recorded 11 Dec without tracking.
    ln = pline("#5870", "2026-11-29T07:55:35Z",
               "2026-12-11T03:38:38Z@SUCCESS@New3PL@-@P;2026-12-04T10:09:55Z@CANCELLED@New3PL@2026-12-06T20:53:31Z@P")
    o = pev(ln, today=D(2027, 1, 2))
    assert o.dispatched == D(2026, 12, 7) and not o.late and "cancelled, re-recorded" in o.basis   # 7 Dec Melbourne
    no_scan = pev(pline("#5870", "2026-11-29T07:55:35Z", "2026-12-11T03:38:38Z@SUCCESS@New3PL@-@P"), today=D(2027, 1, 2))
    assert no_scan.dispatched is None and no_scan.late


def test_close_down_23_dec_to_first_working_monday():
    pub = {D.fromisoformat(d) for d in CFG["vic_public_holidays"]}
    days = s.shutdown_days(CFG, pub)
    assert min(d for d in days if d.year == 2026) == D(2026, 12, 23)
    assert max(d for d in days if d < D(2027, 6, 1)) == D(2027, 1, 3)        # reopens Mon 4 Jan 2027
    assert max(days) == D(2028, 1, 9)                                         # Mon 3 Jan 2028 is a holiday
    assert D(2027, 1, 4) not in days and D(2028, 1, 10) not in days
    # Applies to standard orders too: ordered Tue 22 Dec, 2 business days -> Tue 5 Jan.
    o = s.evaluate_all({1: s.parse_order_line(line("#1", "2026-12-21T22:00:00Z"))}, HOL, D(2027, 1, 2), TZ, CFG)[1]
    assert o.due == D(2027, 1, 5) and not o.late


# ---- BTK stopped dispatching on 2 Jan 2027 -----------------------------------

@pytest.fixture
def btk_ended(monkeypatch):
    monkeypatch.setattr(s, "_BTK_END", D(2027, 1, 2))
    monkeypatch.setattr(s, "_TODAY", D(2027, 1, 2))


def test_config_has_btk_end_date():
    assert CFG["btk_register"]["dispatch_ended"] == "2027-01-02"


def test_btk_register_takes_no_new_rows_after_the_end(btk_ended):
    o = orders(line("#6684", "2026-12-22T06:09:55Z") + " | 1@BTK", today=D(2027, 1, 2))
    assert o[6684].late and o[6684].unsent_at == ("BTK",)
    bt = s.build_state(BT, btk_values([btk_row(5008, disp="x")]), 500)
    p = s.plan_sheet(bt, o, D(2027, 1, 2))
    assert p.appends == [] and any("closed out" in n for n in p.notes)
    st = s.build_state(FL, fl_values([fl_row(5008, disp="x")]), 498)
    fl = s.plan_sheet(st, o, D(2027, 1, 2))
    assert [a.number for a in fl.appends] == [6684]                            # still tracked internally
    assert s.new_row_cells(FL, 3, o[6684])[11]["stringValue"].startswith("BTK no longer dispatches (from 2 Jan 2027)")


def test_existing_row_still_at_btk_gets_a_note_only_if_blank(btk_ended):
    st = s.build_state(FL, fl_values([fl_row(6684, status="1. Open – overdue"),
                                      fl_row(6685, status="1. Open – overdue", notes="chasing BTK")]), 498)
    o = orders(line("#6684", "2026-12-22T06:09:55Z") + " | 1@BTK",
               line("#6685", "2026-12-22T06:09:55Z") + " | 1@BTK", today=D(2027, 1, 2))
    p = s.plan_sheet(st, o, D(2027, 1, 2))
    assert [(c.row, c.col) for c in p.changes] == [(2, 11)]                    # people's note untouched
    assert sum("move to Precision" in n for n in p.notes) == 2


def test_btk_register_rows_still_close_out(btk_ended):
    bt = s.build_state(BT, btk_values([btk_row(6413, status="Not yet dispatched")]), 500)
    o = orders(line("#6413", "2026-12-13T22:33:52Z", "2026-12-29T11:23:29Z"), today=D(2027, 1, 2))
    got = {(c.row, c.col): c.new for c in s.plan_sheet(bt, o, D(2027, 1, 2)).changes}
    assert got[(9, 5)] == D(2026, 12, 29) and got[(9, 8)] == "Dispatched late"


def test_before_the_end_nothing_is_flagged():
    o = orders(line("#6684", "2026-12-22T06:09:55Z") + " | 1@BTK", today=D(2027, 1, 2))
    assert s.btk_flag(o[6684], D(2027, 1, 2), D(2027, 1, 1)) == ""
    assert s.btk_flag(o[6684], None, D(2027, 1, 2)) == ""


def test_live_fault_log_layout_title_row_and_filtered_holidays():
    # 2 Jan 2027: a "Last updated" row was added above the headers; formulas read holidays
    # through FILTER(..., ISNUMBER(...)) so a blank-text cell can't break WORKDAY.
    assert LIVE_FL.first_data_row == 3 and LIVE_FL.date_pattern == "dd mmm yyyy"   # as the live sheet shows
    assert LIVE_FL.hol_range == "FILTER($N$3:$N,ISNUMBER($N$3:$N))"
    o = orders(line("#7000", "2027-01-05T01:00:00Z"), today=D(2027, 1, 5))[7000]
    cells = s.new_row_cells(LIVE_FL, 300, o)
    # Since 2 Jan 2027 (later): A = Order date, B = Order number; formulas read the date from A.
    assert LIVE_FL.order_col == 1 and LIVE_FL.date_col == 0
    assert cells[0] == {"numberValue": s.date_to_serial(D(2027, 1, 5))} and cells[1] == {"numberValue": 7000}
    assert cells[3] == {"formulaValue": "=WORKDAY(A300,2,FILTER($N$3:$N,ISNUMBER($N$3:$N)))"}
    assert "A300-1" in cells[8]["formulaValue"] and "B300" not in json.dumps(cells)


def test_stale_lists_untagged_chain_members_without_scans():
    # #6488: free gift tagged REPLACEMENT for personalised #6148, read by step 2 (no scans).
    gift = s.parse_order_line('#6488 | 2026-12-14T12:24:11Z | - | REPLACEMENT | Customer | Y | '
                              '2026-12-15T05:56:11Z@SUCCESS@New3PL | New3PL | - | "FREE GIFT for #6148"')
    orig = s.parse_order_line(pline("#6148", "2026-12-08T01:00:00Z", "2026-12-15T05:00:00Z@SUCCESS@New3PL@2026-12-16T01:00:00Z@P"))
    assert s.chain_members_without_scans({6488: gift, 6148: orig}, PERS) == {6488}
    scanned = s.parse_order_line('#6488 | 2026-12-14T12:24:11Z | - | REPLACEMENT | Customer | Y | '
                                 '2026-12-15T05:56:11Z@SUCCESS@New3PL@2026-12-16T23:21:09Z@- | New3PL | - | "FREE GIFT for #6148"')
    assert s.chain_members_without_scans({6488: scanned, 6148: orig}, PERS) == set()
