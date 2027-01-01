#!/usr/bin/env python3
"""Offline helper for the late dispatch sweep routine (Stackers Australia).

The routine (see ROUTINE_PROMPT.md) reads Shopify and the two Google Sheets
through the Claude connectors and saves what it read into work/. This script
does the date maths and builds the exact sheet edits. It never talks to
Shopify or Google and needs no keys: standard library only.

Commands (run from the repo root):
  python3 late-dispatch-sweep/sweep.py should-run          RUN or SKIP (every second day)
  python3 late-dispatch-sweep/sweep.py stale               open sheet rows to look up in Shopify
  python3 late-dispatch-sweep/sweep.py plan                print the plan, write work/*_requests.json
  python3 late-dispatch-sweep/sweep.py explain 5190 5318   how each order's due date and dispatch were worked out
  python3 late-dispatch-sweep/sweep.py verify              check work/*_after.json read-backs
  python3 late-dispatch-sweep/sweep.py finish --status ok  write logs/YYYY-MM-DD.txt and push it

Input files in late-dispatch-sweep/work/:
  orders.txt         one Shopify order per line (format: see parse_order_line)
  fault_log.json     get_values result of 'Late dispatch'!A1:N  (Order Fault Log)
  btk.json           get_values result of 'Late dispatch'!A1:L  (BTK Service Register)
  meta.json          {"fault_log": {"row_count": N, "revision_id": "..."},
                      "btk": {"row_count": N, "revision_id": "..."}}
  fault_log_snapshot.json, btk_snapshot.json
                     get_spreadsheet grid data (userEnteredValue, userEnteredFormat,
                     dataValidation) of the rows `plan` asks for, so personalised-row
                     corrections and removals can be rolled back exactly
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
WORK = HERE / "work"
SHEETS_EPOCH = dt.date(1899, 12, 30)
ERROR_MARKERS = ("#REF!", "#VALUE!", "#NAME?", "#N/A")

# Defaults; config.json "statuses" overrides them. The Fault Log dropdown is
# numbered ("1. Open – overdue" ... "5. Closed"); en dash as in the sheet.
FL_OPEN = "1. Open – overdue"
FL_LATE = "4. Dispatched late"
BTK_OPEN = "Not yet dispatched"
BTK_LATE = "Dispatched late"


class SweepError(Exception):
    """A failure that should stop the run with a clear message."""


# --------------------------------------------------------------------------
# Dates and business days
# --------------------------------------------------------------------------

def to_local(ts: str | None, tz: ZoneInfo) -> dt.datetime | None:
    if not ts or ts == "-":
        return None
    return dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(tz)


def is_business_day(d: dt.date, holidays: set[dt.date]) -> bool:
    return d.weekday() < 5 and d not in holidays


def workday(start: dt.date, days: int, holidays: set[dt.date]) -> dt.date:
    """=WORKDAY(start, days, holidays) for days >= 1."""
    d, left = start, days
    while left > 0:
        d += dt.timedelta(days=1)
        if is_business_day(d, holidays):
            left -= 1
    return d


def networkdays(start: dt.date, end: dt.date, holidays: set[dt.date]) -> int:
    """=NETWORKDAYS(start, end, holidays)."""
    if start > end:
        return -networkdays(end, start, holidays)
    n, d = 0, start
    while d <= end:
        n += is_business_day(d, holidays)
        d += dt.timedelta(days=1)
    return n


def received_by_3pl(order_dt: dt.datetime, cutoff: dt.time, holidays: set[dt.date]) -> dt.date:
    """Order date if it's a business day and the time is before the cut-off,
    otherwise the next business day. Matches the sheets' column formula."""
    d = order_dt.date()
    t = order_dt.time().replace(second=0, microsecond=0)
    if is_business_day(d, holidays) and t < cutoff:
        return d
    return workday(d, 1, holidays)


def date_to_serial(d: dt.date) -> int:
    return (d - SHEETS_EPOCH).days


def time_to_fraction(t: dt.time) -> float:
    return (t.hour * 60 + t.minute) / 1440


_DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y", "%a %d %b %Y", "%d %b %Y", "%d %B %Y", "%a %d %B %Y")


def parse_sheet_date(v) -> dt.date | None:
    if v is None or str(v).strip() == "":
        return None
    if isinstance(v, (int, float)):
        return SHEETS_EPOCH + dt.timedelta(days=int(v))
    s = str(v).strip()
    for fmt in _DATE_FORMATS:
        try:
            return dt.datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    raise SweepError(f"Could not read {s!r} as a date")


def long_date(d: dt.date) -> str:
    return f"{d.day} {d.strftime('%B %Y')}"     # 8 November 2026


def short_date(d: dt.date) -> str:
    return f"{d.day} {d.strftime('%b %Y')}"     # 8 Nov 2026


def hhmm(t: dt.time) -> str:
    return t.strftime("%H:%M")


# --------------------------------------------------------------------------
# Orders
# --------------------------------------------------------------------------

def parse_order_line(line: str) -> dict:
    """One order per line, fields separated by ' | ':

      name | createdAt | cancelledAt | tags | purchasingEntity | shippable | fulfilments | assigned | outstanding | note

      name             #5086
      createdAt        2026-11-04T07:27:03Z (UTC, as Shopify returns it)
      cancelledAt      timestamp or -
      tags             comma-separated, or -
      purchasingEntity Customer or PurchasingCompany (the __typename), or -
      shippable        Y if any line item has requiresShipping true, else N
      fulfilments      createdAt@status@location[@firstScan@kind];... or -
                       firstScan and kind are required for orders tagged Personalisation
                       (see ROUTINE_PROMPT.md step 2b):
                       firstScan  the parcel's first carrier scan at or after the order was
                                  placed, or - if the carrier hasn't scanned it yet
                       kind       P if the parcel goes through AusCraft (a "Personalised ..."
                                  item, or an AusCraft label such as 39GK...), - if a warehouse
                                  sent it straight to the customer. P parcels count as
                                  dispatched only at their first scan (a handover is not
                                  dispatch); - parcels count on their fulfilment date.
      assigned         first fulfillmentOrders assignedLocation name, or -
      outstanding      units still to ship and where, one <units>@<location name> per
                       warehouse that still has unsent items, joined with ';'
                       (e.g. 1@BTK or 2@BTK;1@New3PL), or -
                       Optional: older 8-field lines are read as outstanding = -.
      note             the order note as a JSON string, when it mentions a replacement
                       ("replac", "previous order", "moved to"); otherwise -. Optional.
    """
    p = [x.strip() for x in line.split(" | ", 9)]
    while len(p) < 10 and len(p) >= 8:
        p.append("-")
    if len(p) != 10:
        raise SweepError(f"orders.txt line has {len(p)} fields, expected 9 or 10: {line!r}")
    name, created, cancelled, tags, pe, ship, fuls, assigned, outs, note = p
    if note != "-":
        try:
            note = json.loads(note)
        except ValueError:
            raise SweepError(f"note must be a JSON string or - in line {line!r}") from None
    else:
        note = None
    out_units, out_locs = 0, []
    if outs != "-":
        for part in outs.split(";"):
            u, sep, loc = part.partition("@")
            if not sep or not u.strip().isdigit() or not loc.strip():
                raise SweepError(f"outstanding must be <units>@<location>[;...] or - in line {line!r}")
            if int(u) > 0:
                out_units += int(u)
                if loc.strip() not in out_locs:
                    out_locs.append(loc.strip())
    fl = []
    if fuls != "-":
        for f in fuls.split(";"):
            parts = f.split("@")
            if len(parts) not in (3, 4, 5):
                raise SweepError(f"Bad fulfilment {f!r} in line {line!r}")
            if len(parts) == 5 and parts[4] not in ("P", "-"):
                raise SweepError(f"Parcel kind must be P or - in {f!r} (line {line!r})")
            fl.append({"createdAt": parts[0], "status": parts[1], "location": parts[2],
                       "scan_known": len(parts) >= 4,
                       "scan": parts[3] if len(parts) >= 4 and parts[3] != "-" else None,
                       # without the kind, assume the parcel went through AusCraft (needs a scan)
                       "needs_scan": parts[4] == "P" if len(parts) == 5 else True})
    if ship not in ("Y", "N"):
        raise SweepError(f"shippable must be Y or N in line {line!r}")
    return {"name": name, "createdAt": created, "cancelledAt": None if cancelled == "-" else cancelled,
            "tags": [] if tags == "-" else [t.strip() for t in tags.split(",")],
            "purchasingEntity": None if pe == "-" else pe, "shippable": ship == "Y",
            "fulfillments": fl, "assigned": None if assigned == "-" else assigned,
            "outstanding": out_units, "outstanding_locations": out_locs,
            "outstanding_location": out_locs[0] if out_locs else None, "note": note}


def load_orders(path: Path) -> dict[int, dict]:
    out = {}
    for line in path.read_text().splitlines():
        if line.strip() and not line.startswith("#!"):
            o = parse_order_line(line)
            out[order_number(o["name"])] = o
    return out


@dataclass
class Order:
    number: int
    placed: dt.datetime          # Melbourne
    due: dt.date
    dispatched: dt.date | None
    cancelled: dt.date | None
    location: str | None
    tpl: str | None
    late: bool
    excluded: str | None = None
    completed: dt.date | None = None   # last parcel's date, once nothing is left to ship
    outstanding: int = 0               # units still to ship (part-dispatched orders)
    personalised: bool = False         # 13-business-day promise; dispatched = carrier scan
    tpls: tuple = ()                   # every 3PL the order is recorded under (tpl joins them)
    split: bool = False                # items still unsent and the order is split or part sent
    chain: tuple = ()                  # original + replacement orders, evaluated together
    root: int | None = None            # the original order of the chain
    basis: str = ""                    # how the dispatch date was decided (for the plan/explain)
    btk_involved: bool = False         # personalised: BTK held or sent any item
    btk_done: dt.date | None = None    # personalised: when BTK let go of its last item (handover counts)
    unsent_at: tuple = ()              # 3PLs that still hold unsent items
    unconfirmed: bool = False          # personalised: "not dispatched" rests only on missing carrier scans
    reviewed: str = ""                 # personalised: decided from recorded evidence (reviewed_orders)

    @property
    def order_date(self) -> dt.date:
        return self.placed.date()


def order_number(v) -> int | None:
    if v is None or str(v).strip() == "":
        return None
    if isinstance(v, (int, float)):
        return int(v)
    digits = re.sub(r"\D", "", str(v))
    return int(digits) if digits else None


def map_3pl(location: str | None, mapping: dict[str, str]) -> tuple[str | None, bool]:
    if not location:
        return None, False
    for k, v in mapping.items():
        if k.lower() == location.lower():
            return v, True
    return location, False


GOOD = lambda f: f["status"].upper() not in ("CANCELLED", "ERROR", "FAILURE")  # noqa: E731


def personalised_completion(raw: dict, tz: ZoneInfo, superseded: bool = False) -> tuple[str, dt.date | None, str]:
    """Customer dispatch of a personalised order, judged on carrier scans.

    A fulfilment in Shopify is recorded when the parcel's label is made, which for
    personalised items is the handover to AusCraft, days before AusCraft posts it.
    So a parcel counts as dispatched to the customer at its first carrier scan.
    Returns (state, date, basis): state "done" (everything sent and scanned; date =
    the last parcel's first scan), "open" (items unsent, or a parcel not scanned yet),
    or "nothing" (no parcel to wait for). `superseded`: the order was replaced, so its
    own unscanned parcels don't hold up the chain."""
    if raw.get("cancelledAt"):
        return "nothing", None, "cancelled"
    good = [f for f in raw["fulfillments"] if GOOD(f)]
    name = raw["name"]
    if raw.get("outstanding", 0) > 0:
        return "open", None, f"{name}: {raw['outstanding']} item(s) not sent yet"
    if not good:
        return "nothing", None, f"{name}: nothing to ship"
    unknown = [f for f in good if not f.get("scan_known")]
    if unknown:
        raise SweepError(f"{name} is personalised but its fulfilments have no firstScan field; "
                         "use the personalised-order query (step 2b) for this order")
    # AusCraft parcels count at their first carrier scan; parcels a warehouse sent
    # straight to the customer count on their fulfilment date, as for standard orders.
    scans = [to_local(f["scan"] if f.get("needs_scan", True) else f["createdAt"], tz)
             for f in good if f["scan"] or not f.get("needs_scan", True)]
    unscanned = [f for f in good if f.get("needs_scan", True) and not f["scan"]]
    # Shopify sometimes cancels a fulfilment after the parcel was posted and records it
    # again without tracking. The carrier's scans on the cancelled record are real.
    moved = [to_local(f["scan"], tz) for f in raw["fulfillments"] if not GOOD(f) and f.get("scan")]
    if unscanned and moved:
        scans += [max(moved)] * len(unscanned)
        unscanned = []
        name += " (scan taken from a cancelled, re-recorded fulfilment)"
    if unscanned and not superseded:
        return "open", None, (f"{name}: {len(unscanned)} parcel(s) labelled {', '.join(short_date(to_local(f['createdAt'], tz).date()) for f in unscanned)} "
                              "but not scanned by the carrier (handover, not dispatch)")
    if not scans:
        return "nothing", None, f"{name}: replaced; its own parcels were never scanned"
    last = max(scans).date()
    direct = [f for f in good if not f.get("needs_scan", True)]
    how = "last parcel dispatched" if direct else "last parcel first scanned"
    return "done", last, f"{name}: {how} {short_date(last)}"


def btk_part(raws: list[dict], tz: ZoneInfo, mapping: dict[str, str]) -> tuple[bool, dt.date | None]:
    """BTK's own part of a personalised order (or replacement chain): whether BTK held
    any item, and when it let go of the last one (a handover to AusCraft counts: the
    BTK Service Register measures BTK, not AusCraft). None while BTK still holds items."""
    involved, done, holding = False, [], False
    for raw in raws:
        if raw.get("cancelledAt"):
            continue
        for loc in raw.get("outstanding_locations") or []:
            if map_3pl(loc, mapping)[0] == "BTK":
                involved = holding = True
        for f in raw["fulfillments"]:
            if GOOD(f) and map_3pl(f["location"], mapping)[0] == "BTK":
                involved = True
                done.append(to_local(f["createdAt"], tz).date())
    return involved, (None if holding or not done else max(done))


def is_personalised(raw: dict, personal: dict | None) -> bool:
    return bool(personal) and personal["tag"].lower() in {t.lower() for t in raw["tags"]}


def personal_holidays(holidays: set[dt.date], personal: dict | None) -> set[dt.date]:
    return set(holidays) | set((personal or {}).get("_holidays", ()))


def evaluate(raw: dict, holidays: set[dt.date], today: dt.date, tz: ZoneInfo,
             mapping: dict[str, str], promise_days: int, personal: dict | None = None) -> Order:
    placed = to_local(raw["createdAt"], tz)
    personalised = is_personalised(raw, personal)
    if personalised:
        holidays = personal_holidays(holidays, personal)
    due = workday(placed.date(), personal["promise_business_days"], holidays) if personalised \
        else workday(placed.date(), promise_days, holidays)
    good = sorted((f for f in raw["fulfillments"]
                   if f["status"].upper() not in ("CANCELLED", "ERROR", "FAILURE")),
                  key=lambda f: f["createdAt"])
    dispatched = to_local(good[0]["createdAt"], tz).date() if good else None
    location = (good[0]["location"] if good and good[0]["location"] not in ("", "-") else None) \
        or raw.get("assigned")
    outstanding = raw.get("outstanding", 0)
    holders = raw.get("outstanding_locations") or \
        ([raw["outstanding_location"]] if raw.get("outstanding_location") else [])
    completed = to_local(good[-1]["createdAt"], tz).date() if good and not outstanding else None
    split = bool(outstanding and holders and (good or len(holders) > 1))
    locations = [location] if location else []
    if outstanding and good:
        # Part dispatched: the customer is still waiting for the rest, so the
        # order counts as not yet dispatched.
        dispatched = None
    if split:
        # A split or part-sent order belongs to whichever warehouse(s) still
        # hold unsent items, not the one that sent first or is listed first.
        locations = holders
        location = ", ".join(holders)
    tpls = tuple(sorted({map_3pl(loc, mapping)[0] for loc in locations}))
    tpl = " + ".join(tpls) or None
    basis = ""
    state = None
    btk_involved, btk_done = False, None
    if personalised:
        state, when, basis = personalised_completion(raw, tz)
        dispatched = completed = when if state == "done" else None
        btk_involved, btk_done = btk_part([raw], tz, mapping)
    late = dispatched > due if dispatched else today > due

    tags = {t.lower() for t in raw["tags"]}
    excluded = None
    if raw["cancelledAt"]:
        excluded = "cancelled"
    elif not raw["shippable"]:
        excluded = "no shippable items"
    elif "test" in tags:
        excluded = "test tag"
    elif raw["purchasingEntity"] == "PurchasingCompany" or "b2b" in tags:
        excluded = "B2B"
    elif state == "nothing":
        excluded = "nothing to ship"

    # TODO(precision-sla): Precision's own SLA (orders received by 6:00am are
    # dispatched the same business day) is a second, stricter late test. When
    # it is in scope, add a `precision_late` flag here using received_by_3pl()
    # with the Precision cut-off; do not change `late`, which is the customer
    # promise test.

    c = to_local(raw["cancelledAt"], tz)
    return Order(order_number(raw["name"]), placed, due, dispatched, c.date() if c else None,
                 location, tpl, late, excluded, completed, outstanding if good else 0, personalised,
                 tpls, split, (), None, basis, btk_involved, btk_done,
                 tuple(sorted({map_3pl(loc, mapping)[0] for loc in holders})) if outstanding else ())


# Replacement orders are separate Shopify orders linked by their notes. On the
# replacement: "Replacement order for 5655", "Replacement ... items for #5796",
# "Previous order #5318". On the original: "got replacement order #5554",
# "moved to #6575".
_NOTE_IS_REPLACEMENT_OF = (re.compile(r"replac\w*[^#\d\n]{0,60}?\bfor\s+(?:order\s+)?#?(\d{4,6})\b", re.I),
                           re.compile(r"previous order\s*#?(\d{4,6})\b", re.I))
_NOTE_HAS_REPLACEMENT = (re.compile(r"replacement order\s*#(\d{4,6})\b", re.I),
                         re.compile(r"#(\d{4,6})\s+replacement order\b", re.I),
                         re.compile(r"moved to\s*#(\d{4,6})\b", re.I))
_ORDER_REF = re.compile(r"#(\d{4,6})\b")


def note_links(num: int, note: str | None, tags=()) -> list[tuple[int, int]]:
    """(replacement, original) pairs stated in order `num`'s note. An order tagged
    REPLACEMENT whose note names another order (e.g. "<customer name> #6334 | ...")
    is a replacement for the first order it names."""
    out = []
    if any(str(t).lower() == "replacement" for t in tags):
        refs = [int(m) for m in _ORDER_REF.findall(note or "") if int(m) != num]
        if refs:
            out.append((num, refs[0]))
    for pat in _NOTE_IS_REPLACEMENT_OF:
        out += [(num, int(m)) for m in pat.findall(note or "") if int(m) != num]
    for pat in _NOTE_HAS_REPLACEMENT:
        out += [(int(m), num) for m in pat.findall(note or "") if int(m) != num]
    return out


def chains(raw_orders: dict[int, dict]) -> dict[int, int]:
    """order -> original order of its replacement chain (itself if none)."""
    parent: dict[int, int] = {}
    for num, r in raw_orders.items():
        for child, orig in note_links(num, r.get("note"), r.get("tags", ())):
            if child != orig:
                parent.setdefault(child, orig)
    root = {}
    for num in set(raw_orders) | set(parent):
        seen, cur = {num}, num
        while cur in parent and parent[cur] not in seen:
            cur = parent[cur]
            seen.add(cur)
        root[num] = cur
    return root


def chain_references(raw_orders: dict[int, dict]) -> set[int]:
    """Order numbers named as originals/replacements in notes but not loaded."""
    refs = {n for num, r in raw_orders.items()
            for pair in note_links(num, r.get("note"), r.get("tags", ())) for n in pair}
    return refs - set(raw_orders)


def chain_members_without_scans(raw_orders: dict[int, dict], personal: dict | None) -> set[int]:
    """Orders in a personalised replacement chain that were read without carrier
    scans (step 2 query): they need the step 2b query, because the chain is only
    dispatched when every member's parcels have been scanned."""
    roots = chains(raw_orders)
    groups: dict[int, set[int]] = {}
    for n in raw_orders:
        groups.setdefault(roots.get(n, n), set()).add(n)
    out = set()
    for members in groups.values():
        if len(members) > 1 and any(is_personalised(raw_orders[m], personal) for m in members):
            out |= {m for m in members if raw_orders[m]["fulfillments"]
                    and not all(f["scan_known"] for f in raw_orders[m]["fulfillments"])}
    return out


def evaluate_all(raw_orders: dict[int, dict], holidays: set[dt.date], today: dt.date, tz: ZoneInfo,
                 cfg: dict) -> dict[int, Order]:
    """Evaluate every order; personalised replacement chains are judged together:
    the original's purchase date, and dispatched only when every order in the
    chain has nothing left to send and every parcel has been scanned."""
    personal = cfg.get("personalisation")
    if personal and "_holidays" not in personal:
        personal = personal_cfg(cfg)   # adds the Victorian public holidays from config
    cfg = dict(cfg, personalisation=personal)
    mapping, days = cfg["location_to_3pl"], cfg["promise_business_days"]
    # Warehouses are closed on public holidays and over the close-down for every order.
    holidays = personal_holidays(holidays, personal)
    out = {n: evaluate(r, holidays, today, tz, mapping, days, personal) for n, r in raw_orders.items()}
    roots = chains(raw_orders)
    groups: dict[int, list[int]] = {}
    for n in raw_orders:
        groups.setdefault(roots.get(n, n), []).append(n)
    for root, members in groups.items():
        if len(members) < 2 or not any(out[m].personalised for m in members):
            continue
        members = sorted(members)
        placed = min(out[m].placed for m in members)
        hol = personal_holidays(holidays, personal)
        due = workday(placed.date(), personal["promise_business_days"], hol)
        replaced = {orig for num in members
                    for child, orig in note_links(num, raw_orders[num].get("note"), raw_orders[num].get("tags", ()))
                    if child in members and orig in members}
        results = []
        for m in members:
            # An order that has a replacement doesn't need its own unscanned
            # parcels scanned: the replacement is what the customer waits for.
            results.append((m,) + personalised_completion(raw_orders[m], tz, m in replaced))
        open_ = [m for m, st, _, _ in results if st == "open"]
        done = [d for _, st, d, _ in results if st == "done"]
        dispatched = None if open_ or not done else max(done)
        late = dispatched > due if dispatched else today > due
        basis = "; ".join(b for _, _, _, b in results)
        holder = out[open_[0]] if open_ else out[root] if root in out else out[members[0]]
        nothing = all(st == "nothing" for _, st, _, _ in results)
        involved, done_btk = btk_part([raw_orders[m] for m in members], tz, mapping)
        for m in members:
            o = out[m]
            excl = o.excluded if o.excluded not in ("nothing to ship", None) else ("nothing to ship" if nothing else None)
            unsent = tuple(sorted({t for mm in members for t in out[mm].unsent_at}))
            out[m] = Order(o.number, placed, due, dispatched, o.cancelled, holder.location, holder.tpl, late,
                           excl, dispatched, holder.outstanding, True, holder.tpls, holder.split,
                           tuple(members), root if root in raw_orders else members[0], basis, involved, done_btk,
                           unsent)
    for n, o in out.items():
        if o.personalised and o.dispatched is None and not o.cancelled and not o.excluded:
            # Missing public carrier scans don't prove the customer is still waiting.
            if "not scanned by the carrier" in o.basis and "not sent yet" not in o.basis:
                out[n] = replace(o, unconfirmed=True)
    return apply_reviewed(out, cfg.get("reviewed_orders", []))


def apply_reviewed(out: dict[int, "Order"], entries: list[dict]) -> dict[int, "Order"]:
    """Source-backed decisions recorded in config.json `reviewed_orders` (customer
    receipt confirmed in correspondence, dispatch evidence): they override the
    scan-based verdict for every order they name and the rest of its chain, so a
    reviewed on-time order is never added back as open/overdue."""
    for e in entries:
        nums = {int(str(x).lstrip("#")) for x in e["orders"]}
        nums |= {m for n in nums if n in out for m in out[n].chain}
        when = dt.date.fromisoformat(e["evidence_date"])
        for n in nums:
            o = out.get(n)
            if o is None:
                continue
            if e["decision"] == "on_time":
                disp = o.dispatched if (o.dispatched and o.dispatched <= when) else when
                late = False
            elif e["decision"] == "late":
                disp, late = when, True
            else:
                raise SweepError(f"reviewed_orders: decision must be on_time or late, not {e['decision']!r}")
            out[n] = replace(o, dispatched=disp, completed=disp, late=late, unconfirmed=False,
                             reviewed=f"{e['evidence']} (reviewed {e.get('reviewed', '?')})",
                             basis=(o.basis + "; " if o.basis else "") + "reviewed: " + e["evidence"])
    return out


# --------------------------------------------------------------------------
# Sheet layouts
# --------------------------------------------------------------------------

@dataclass
class Layout:
    key: str
    label: str
    spreadsheet_id: str
    tab: str
    sheet_id: int
    first_data_row: int
    last_col: int            # last column we may write (0-based)
    dispatched_col: int
    status_col: int
    notes_col: int | None    # None: no notes column we may write
    holiday_col: int
    open_status: str
    late_status: str
    date_pattern: str
    tpl_col: int | None = None   # 3PL column we keep current on open split orders (Fault Log H)
    due_col: int = 3             # "Due by" (Fault Log D / BTK E)
    late_col: int = 6            # business days late (Fault Log G / BTK H)
    keep_cols: tuple = ()        # columns people write in: a row with text there is never removed
    hol_range: str = "$N$2:$N"
    hol_template: str = ""       # holiday reference with {row} for the first data row
    header_first_cell: str = ""  # text in column A of the headings row ("" = fixed first_data_row)
    header_checks: tuple = ()    # (column, start of heading text) pairs that must match
    metadata: dict | None = None # last-updated/by row above the headings (Fault Log only)
    bad_holiday_cells: tuple = () # holiday cells holding text (e.g. ""), not dates: force a rewrite
    order_col: int = 0           # "Order number" column (Fault Log: B since 02 Jan 2027)
    date_col: int = 1            # "Order date" column (Fault Log: A since 02 Jan 2027)
    date_heading: str = ""       # heading text of the order-date column (found from the sheet)
    order_link: str = ""         # Shopify admin URL template with {id}
    context_col: int | None = None   # customer context (Fault Log M), read for receipt evidence


class Formula(str):
    """A cell value to write as a formula."""


CLEAR = ""   # CellChange.new == CLEAR empties the cell


def layouts(cfg: dict) -> tuple[Layout, Layout]:
    f, b = cfg["fault_log"], cfg["btk_register"]
    fs, bs = f.get("statuses", {}), b.get("statuses", {})
    fl = Layout("fault_log", "Order Fault Log", f["spreadsheet_id"], f["tab"], f["sheet_id"],
                f["first_data_row"], last_col=11, dispatched_col=4, status_col=10, notes_col=11,
                holiday_col=13, open_status=fs.get("open", FL_OPEN), late_status=fs.get("late", FL_LATE),
                date_pattern=f.get("date_pattern", "ddd d mmm yyyy"), tpl_col=7, due_col=3, late_col=6,
                keep_cols=(11, 12), hol_range=f.get("holiday_ref", "$N$2:$N").replace("{row}", str(f["first_data_row"])),
                hol_template=f.get("holiday_ref", "") if "{row}" in f.get("holiday_ref", "") else "",
                header_first_cell=f.get("header_first_cell", ""),
                date_heading=f.get("date_heading", ""), order_link=f.get("order_link", ""), context_col=12,
                order_col=f.get("order_col", 0), date_col=f.get("date_col", 1),
                header_checks=tuple((int(k), v) for k, v in (f.get("header_checks") or {}).items()),
                metadata=f.get("metadata"))
    # BTK column J is "BTK comment": never written, so there is no notes column.
    bt = Layout("btk", "BTK Service Register", b["spreadsheet_id"], b["tab"], b["sheet_id"],
                b["first_data_row"], last_col=9, dispatched_col=5, status_col=8, notes_col=None,
                holiday_col=11, open_status=bs.get("open", BTK_OPEN), late_status=bs.get("late", BTK_LATE),
                date_pattern="d mmm yyyy", due_col=4, late_col=7, keep_cols=(9,), hol_range="$L$9:$L")
    return fl, bt


def personal_due_formula(L: Layout, n: int, days: int) -> str:
    return f"=WORKDAY({col_letter(L.date_col)}{n},{days},{L.hol_range})"


def personal_due_value(L: Layout, n: int, o: "Order", days: int):
    """The Due by cell for a personalised row: the 13-business-day formula on the
    row's own order date, or, for a replacement order's row, the original order's
    deadline as a fixed date (the clock is not restarted)."""
    if o.root and o.root != o.number:
        return o.due
    return Formula(personal_due_formula(L, n, days))


def personal_late_formula(L: Layout, n: int) -> str:
    due, disp = col_letter(L.due_col), col_letter(L.dispatched_col)
    return f'=IF({disp}{n}="","",NETWORKDAYS({due}{n}+1,{disp}{n},{L.hol_range}))'


def personal_note(o: Order, promise_text: str) -> str:
    extra = ""
    others = [m for m in o.chain if m != o.number]
    if others:
        extra = " (with " + ", ".join(f"#{m}" for m in others) + ")"
    why = ""
    if o.dispatched is None:
        if "not scanned" in o.basis:
            why = "; label made but no carrier scan yet (handover is not dispatch)"
        elif "not sent yet" in o.basis:
            why = "; items not sent yet"
    root = f"; original #{o.root}" if o.root and o.root != o.number else ""
    flag = btk_flag(o, _BTK_END, _TODAY)
    return (f"Personalised: customer promise {promise_text}, due {short_date(o.due)}{extra}{root}{why}"
            + (f". {flag}" if flag else ""))


MACHINE_NOTE = re.compile(r"^\s*(Personalised( order)?:|Cancelled in Shopify|BTK no longer dispatches)", re.I)


def btk_flag(o: "Order", ended: dt.date | None, today: dt.date) -> str:
    """After BTK stopped dispatching, an item still assigned to BTK will never ship
    unless it's moved to Precision in Shopify."""
    if ended and today >= ended and "BTK" in o.unsent_at:
        return f"BTK no longer dispatches (from {short_date(ended)}): item(s) still assigned to BTK; move to Precision in Shopify"
    return ""
HUMAN_STATUSES = {"raised with 3pl", "customer contacted"}


def new_row_cells(L: Layout, n: int, o: Order, promise_days: int = 13,
                  promise_text: str = "7-13 business days") -> list[dict | None]:
    """userEnteredValue for columns A..last_col of new row n (None = leave blank)."""
    date = {"numberValue": date_to_serial(o.order_date)}
    time = {"numberValue": time_to_fraction(o.placed.time())}
    disp = {"numberValue": date_to_serial(o.dispatched)} if o.dispatched else None
    if L.key == "fault_log":
        h, B = L.hol_range, col_letter(L.date_col)   # B = the order-date column (A since 02 Jan 2027)
        if o.personalised:
            dv = personal_due_value(L, n, o, promise_days)
            due_cell = {"formulaValue": str(dv)} if isinstance(dv, Formula) else {"numberValue": date_to_serial(dv)}
            over_cell = {"formulaValue": personal_late_formula(L, n)}
            note = {"stringValue": personal_note(o, promise_text)}
        else:
            due_cell = {"formulaValue": f"=WORKDAY({B}{n},2,{h})"}
            over_cell = {"formulaValue": f'=IF(E{n}="","",F{n}-2)'}
            flag = btk_flag(o, _BTK_END, _TODAY)
            note = {"stringValue": flag} if flag else None
        first_two = [None, None]
        first_two[L.order_col], first_two[L.date_col] = {"numberValue": o.number}, date
        return first_two + [                                                      # A, B (order no./date)
            time,                                                                 # C
            due_cell,                                                             # D
            disp,                                                                 # E
            {"formulaValue": f'=IF(E{n}="","",NETWORKDAYS({B}{n}+1,E{n},{h}))'},  # F
            over_cell,                                                            # G
            {"stringValue": o.tpl or ""},                                         # H
            {"formulaValue": f'=IF(AND(WORKDAY({B}{n}-1,1,{h})={B}{n},C{n}<IF(H{n}="Precision",'
                             f'TIME(6,0,0),TIME(12,0,0))),{B}{n},WORKDAY({B}{n},1,{h}))'},  # I
            {"formulaValue": f'=IF(E{n}="","",NETWORKDAYS(I{n},E{n},{h})-1)'},     # J
            {"stringValue": L.late_status if o.dispatched else L.open_status},    # K
            note,                                                                 # L notes (new rows only)
        ]
    h = "$L$9:$L"
    return [
        {"stringValue": f"#{o.number}"},                                          # A
        date,                                                                     # B
        time,                                                                     # C
        {"formulaValue": f"=IF(AND(WORKDAY(B{n}-1,1,{h})=B{n},C{n}<TIME(12,0,0)),"
                         f"B{n},WORKDAY(B{n},1,{h}))"},                           # D
        ({"formulaValue": str(personal_due_value(L, n, o, promise_days))}
         if isinstance(personal_due_value(L, n, o, promise_days), Formula)
         else {"numberValue": date_to_serial(o.due)}) if o.personalised
        else {"formulaValue": f"=WORKDAY(B{n},2,{h})"},                           # E
        disp,                                                                     # F
        {"formulaValue": f'=IF(F{n}="","",NETWORKDAYS(D{n},F{n},{h})-1)'},        # G
        {"formulaValue": personal_late_formula(L, n) if o.personalised
         else f'=IF(F{n}="","",NETWORKDAYS(B{n}+1,F{n},{h})-2)'},                 # H
        {"stringValue": L.late_status if o.dispatched else L.open_status},      # I
        None,                                                                     # J BTK comment
    ]


# --------------------------------------------------------------------------
# Sheet state and planning
# --------------------------------------------------------------------------

@dataclass
class SheetState:
    layout: Layout
    row_count: int
    rows: dict[int, list]        # sheet row -> displayed values
    by_order: dict[int, int]
    last_data_row: int
    holidays: set[dt.date]
    a2: str | None
    links: dict | None = None    # sheet row -> order link in the order-number cell (None: not read)
    context: dict = field(default_factory=dict)   # unused placeholder for compatibility


def live_layout(L: Layout, values: list[list]) -> Layout:
    """Find the headings row from the sheet itself (the Fault Log has a
    last-updated/by row above its headings) and check the headings of the columns
    the sweep reads and writes. Returns the layout with first_data_row (and the
    holiday reference that depends on it) set from the live sheet."""
    if not L.header_first_cell:
        return L
    want = L.header_first_cell.strip().lower()
    found, order_col = None, None
    for i, r in enumerate(values[:15]):
        cells = [str(v).strip().lower() for v in (r or [])]
        if want in cells[:4]:
            found, order_col = i + 1, cells.index(want)
            break
    if found is None:
        raise SweepError(f"{L.label}: no headings row with '{L.header_first_cell}' in columns A-D "
                         "in the first 15 rows; the tab layout changed, stop")
    head = list(values[found - 1]) + [""] * 30
    date_col = L.date_col
    if L.date_heading:
        cells = [str(v).strip().lower() for v in head[:4]]
        if L.date_heading.strip().lower() not in cells:
            raise SweepError(f"{L.label}: no '{L.date_heading}' heading in row {found}, columns A-D; stop")
        date_col = cells.index(L.date_heading.strip().lower())
    if {order_col, date_col} != {0, 1}:
        raise SweepError(f"{L.label}: order number/date headings are in columns {col_letter(order_col)}/"
                         f"{col_letter(date_col)}; only A and B (either order) are supported; stop")
    for col, start in L.header_checks:
        if not str(head[col]).strip().lower().startswith(start.lower()):
            raise SweepError(f"{L.label}: heading {col_letter(col)}{found} is '{head[col]}', expected "
                             f"'{start}...'; columns may have moved, stop")
    hol = L.hol_template.replace("{row}", str(found + 1)) if L.hol_template else L.hol_range
    return replace(L, first_data_row=found + 1, hol_range=hol, order_col=order_col, date_col=date_col)


def link_problems(L: Layout, before: list[list], before_links: dict, after: list[list],
                  after_links: dict) -> list[str]:
    """Every order link that was there must still be there, unchanged; an order
    that had none may only gain its verified Shopify link (order_ids.json)."""
    def by_order(vals, links):
        LL = live_layout(L, vals)
        out = {}
        for i, r in enumerate(vals[LL.first_data_row - 1:], LL.first_data_row):
            num = order_number(r[LL.order_col]) if len(r) > LL.order_col else None
            if num is not None:
                out[num] = links.get(i)
        return out
    b, a = by_order(before, before_links), by_order(after, after_links)
    probs = []
    for num, url in a.items():
        if num in b and b[num]:
            if url != b[num]:
                probs.append(f"{L.label}: order {num} link changed or lost")
        elif url and url != order_url(L, num):
            probs.append(f"{L.label}: order {num} has a link that is not its verified Shopify link")
    return probs


def holiday_cell_problems(L: Layout, grid) -> tuple:
    """Rows whose holiday cell holds text (an empty-text "" or a typed string)
    instead of a real date or a truly blank cell. grid: get_spreadsheet grid data
    (userEnteredValue) for the holiday column."""
    bad = []
    for start, rows in grid_rows(grid):
        for i, r in enumerate(rows):
            vals = r.get("values") or [{}]
            uv = (vals[0] or {}).get("userEnteredValue")
            if uv and "stringValue" in uv and start + i + 1 >= L.first_data_row:
                bad.append(start + i + 1)
    return tuple(bad)


def grid_rows(grid):
    data = grid.get("content", grid) if isinstance(grid, dict) else grid
    for sh in data.get("sheets", []):
        for d in sh.get("data", []):
            yield d.get("startRow", 0), d.get("rowData", [])


def build_state(L: Layout, values: list[list], row_count: int) -> SheetState:
    """values: get_values result for the whole tab starting at A1."""
    L = live_layout(L, values)
    rows, by_order, holidays = {}, {}, set()
    last = L.first_data_row - 1
    width = max(L.holiday_col + 1, L.last_col + 1)
    for i in range(L.first_data_row - 1, len(values)):
        n = i + 1
        r = [("" if v is None else v) for v in values[i]] + [""] * width
        r = r[:width]
        rows[n] = r
        if str(r[L.holiday_col]).strip():
            try:
                holidays.add(parse_sheet_date(r[L.holiday_col]))
            except SweepError as e:
                raise SweepError(f"{L.label}: holiday cell {col_letter(L.holiday_col)}{n}: {e}") from None
        if any(str(v).strip() for v in r[: L.last_col + 1]):
            last = n
        num = order_number(r[L.order_col])
        if num is not None:
            if num in by_order:
                raise SweepError(f"{L.label}: order {num} is in rows {by_order[num]} and {n}; "
                                 "remove the duplicate before the next run")
            by_order[num] = n
    a2 = None
    if L.key == "btk" and len(values) > 1 and values[1]:
        a2 = str(values[1][0])
    return SheetState(L, row_count, rows, by_order, last, holidays, a2)


@dataclass
class CellChange:
    row: int
    col: int
    old: object
    new: object       # date, str, Formula or CLEAR
    why: str
    personal: bool = False   # part of the personalised-order rules (gated by writes_enabled)


@dataclass
class Plan:
    layout: Layout
    appends: list[Order] = field(default_factory=list)
    changes: list[CellChange] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    removes: list[tuple[int, int, str]] = field(default_factory=list)   # (row, order, reason)
    reviews: list[str] = field(default_factory=list)                     # on time but kept (has people's notes)
    holiday_adds: list[tuple[int, dt.date]] = field(default_factory=list)   # rewrite of the holiday column
    link_adds: list[tuple[int, int, str]] = field(default_factory=list)     # (row, order, url): missing links
    flags: list[str] = field(default_factory=list)                          # need a person / evidence check


def _blank(v) -> bool:
    return v is None or str(v).strip() == ""


def _norm_dash(s: str) -> str:
    return re.sub(r"\s*[-–—]\s*", " - ", str(s).strip())


def status_key(s) -> str:
    """Status text for comparing: ignores a leading dropdown number such as
    "1. " or "4) ", the kind of dash, spacing and case. So "Open – overdue"
    and "1. Open - overdue" match, but "2. Raised with 3PL" never matches open."""
    return _norm_dash(re.sub(r"^\s*\d+\s*[.)]\s*", "", str(s))).casefold()


RECEIPT_WORDS = re.compile(r"\b(receiv|deliver|arriv|resolved)", re.IGNORECASE)


def plan_personalised_row(p: Plan, st: SheetState, row: int, o: Order, today: dt.date,
                          promise_days: int, promise_text: str, hol: set[dt.date]) -> None:
    """13-business-day rule for a personalised order's existing row: remove it if the
    order went out in time or isn't overdue yet; otherwise correct its due date,
    dispatch date, days late, status and (machine) note. Rows people have written
    on are kept and listed for review instead of removed."""
    L, r, num = st.layout, st.rows[row], o.number
    notes_txt = str(r[L.notes_col]).strip() if L.notes_col is not None else ""
    human_note = bool(notes_txt) and not MACHINE_NOTE.match(notes_txt)
    status = str(r[L.status_col])
    human_status = status_key(status) in HUMAN_STATUSES
    kept_for = [f"{col_letter(c)} has text" for c in L.keep_cols
                if c != L.notes_col and str(r[c]).strip()]
    if human_note:
        kept_for.append(f"{col_letter(L.notes_col)} has a note")
    if human_status:
        kept_for.append(f"Status is {status!r}")
    chain = f" [chain {', '.join('#%d' % m for m in o.chain)}]" if o.chain else ""
    on_time = (o.dispatched is not None and o.dispatched <= o.due) or (o.dispatched is None and today <= o.due)
    if on_time:
        why = (f"dispatched {short_date(o.dispatched)}, due {short_date(o.due)}" if o.dispatched
               else f"not dispatched yet, not due until {short_date(o.due)}")
        if o.reviewed:
            why += f"; evidence: {o.reviewed}"
        if kept_for:
            p.reviews.append(f"row {row} #{num}: {why}{chain}; kept because {', '.join(kept_for)}")
        else:
            p.removes.append((row, num, why + chain))
        return
    # Not proven on time. Before writing it as late/open, check the evidence.
    ctx = str(r[L.context_col]).strip() if L.context_col is not None else ""
    if o.unconfirmed:
        p.flags.append(f"row {row} #{num}{chain}: due {short_date(o.due)}; the only sign it is still outstanding "
                       "is a missing carrier scan. Check the customer conversation for receipt and record the "
                       "result in reviewed_orders; row left as it is.")
        return
    if ctx and RECEIPT_WORDS.search(ctx) and not o.reviewed:
        p.flags.append(f"row {row} #{num}{chain}: column M mentions receipt/delivery; check it before the row "
                       "is marked late; row left as it is.")
        return
    # Genuinely late: correct the row.
    def change(col, new, why):
        p.changes.append(CellChange(row, col, r[col], new, f"#{num} {why}", personal=True))
    try:
        cur_disp = parse_sheet_date(r[L.dispatched_col])
    except SweepError:
        cur_disp = "?"
    if cur_disp != o.dispatched:
        if L.key == "btk":
            change(L.dispatched_col, o.dispatched or CLEAR,
                   "BTK sent its last item" if o.dispatched else "BTK still holds items")
        else:
            change(L.dispatched_col, o.dispatched or CLEAR,
                   "dispatched to the customer (AusCraft parcels: first carrier scan)" if o.dispatched
                   else "not dispatched to the customer yet")
    try:
        cur_due = parse_sheet_date(r[L.due_col])
    except SweepError:
        cur_due = None
    want_late = str(networkdays(o.due + dt.timedelta(days=1), o.dispatched, hol)) if o.dispatched else ""
    if cur_due != o.due or cur_disp != o.dispatched or str(r[L.late_col]).strip() != want_late:
        change(L.due_col, personal_due_value(L, row, o, promise_days), f"due {short_date(o.due)}"
               + (f" (original #{o.root})" if o.root and o.root != o.number else ""))
        change(L.late_col, Formula(personal_late_formula(L, row)),
               f"{want_late or 'n/a'} business days late" if want_late else "days late (blank until dispatched)")
    want_status = L.late_status if o.dispatched else L.open_status
    machine_closed = status_key(status) == "closed" and notes_txt and MACHINE_NOTE.match(notes_txt)
    if not human_status and (status_key(status) != "closed" or machine_closed) \
            and status_key(status) != status_key(want_status):
        change(L.status_col, want_status, "status")
    if L.notes_col is not None and not human_note:
        want_note = personal_note(o, promise_text)
        if notes_txt != want_note:
            change(L.notes_col, want_note, "note")


def btk_view(o: Order, today: dt.date) -> Order:
    """A personalised order as BTK's Service Register sees it: BTK's own part against
    the same 13-business-day deadline. BTK's part is done when it sent or handed over
    its last item; whether AusCraft has posted it is tracked in the internal Fault Log."""
    late = o.btk_done > o.due if o.btk_done else today > o.due
    return replace(o, dispatched=o.btk_done, completed=o.btk_done, late=late, outstanding=0, split=False,
                   tpls=("BTK",), tpl="BTK")


def plan_sheet(st: SheetState, orders: dict[int, Order], today: dt.date, personal: dict | None = None,
               hol: set[dt.date] | None = None) -> Plan:
    L, p = st.layout, Plan(st.layout)
    if L.key == "btk":
        orders = {n: (btk_view(o, today) if o.personalised and o.btk_involved else o) for n, o in orders.items()}
    days = (personal or {}).get("promise_business_days", 13)
    text = (personal or {}).get("promise_text", "7-13 business days")
    phol = hol if hol is not None else st.holidays
    for num, row in sorted(st.by_order.items(), key=lambda kv: kv[1]):
        o = orders.get(num)
        if o is None:
            continue
        r = st.rows[row]
        if o.personalised and not o.cancelled:
            if L.key == "btk" and not o.btk_involved:
                p.notes.append(f"#{num} (row {row}) is personalised but BTK held none of its items; left unchanged.")
                continue
            plan_personalised_row(p, st, row, o, today, days, text, phol)
            continue
        if o.cancelled:
            if L.notes_col is not None and _blank(r[L.notes_col]):
                p.changes.append(CellChange(row, L.notes_col, "", f"Cancelled in Shopify {short_date(o.cancelled)}",
                                            f"#{num} cancelled"))
            elif L.notes_col is None:
                p.notes.append(f"#{num} (row {row}) was cancelled in Shopify on {short_date(o.cancelled)}; "
                               "left unchanged (this tab has no notes column we may write).")
            continue
        flag = btk_flag(o, _BTK_END, today) if L.key == "fault_log" else ""
        if flag:
            p.notes.append(f"#{num} (row {row}): {flag}.")
            if L.notes_col is not None and _blank(r[L.notes_col]):
                p.changes.append(CellChange(row, L.notes_col, "", flag, f"#{num} still assigned to BTK"))
        if (L.tpl_col is not None and o.split and o.tpl and _blank(r[L.dispatched_col])
                and str(r[L.tpl_col]).strip() != o.tpl):
            p.changes.append(CellChange(row, L.tpl_col, r[L.tpl_col], o.tpl,
                                        f"#{num} unsent items now with {o.tpl}"))
        done = o.completed or o.dispatched
        if _blank(r[L.dispatched_col]) and o.dispatched:
            # The row was open last time, so record when the whole order went
            # out (the last parcel), not the first parcel.
            p.changes.append(CellChange(row, L.dispatched_col, "", done, f"#{num} now fulfilled"))
            if done <= o.due:
                p.notes.append(f"#{num} (row {row}) dispatched {short_date(done)}, on time by our "
                               "calculation; Status not changed.")
            elif status_key(r[L.status_col]) == status_key(L.open_status):
                p.changes.append(CellChange(row, L.status_col, r[L.status_col], L.late_status,
                                            f"#{num} now dispatched"))
    for num in sorted(orders):
        o = orders[num]
        if num in st.by_order or o.excluded or not o.late:
            continue
        if o.chain and (num != o.root or any(m in st.by_order for m in o.chain)):
            continue   # a replacement chain gets one row, under the original order
        if L.key == "btk" and ("BTK" not in o.tpls or (o.personalised and not o.btk_involved)):
            continue
        if L.key == "btk" and _BTK_END and today >= _BTK_END:
            p.notes.append(f"#{num} not added: BTK's register is closed out (BTK stopped dispatching "
                           f"{short_date(_BTK_END)}); it is in the Fault Log.")
            continue
        if o.unconfirmed:
            chain = f" [chain {', '.join('#%d' % m for m in o.chain)}]" if o.chain else ""
            p.flags.append(f"#{num}{chain}: due {short_date(o.due)}; not added as open: the only sign it is "
                           "outstanding is a missing carrier scan. Check the customer conversation for receipt "
                           "and record the result in reviewed_orders.")
            continue
        p.appends.append(o)
    if personal and personal.get("_holidays"):
        # The sheet calendar keeps every date already there and adds any official
        # Victorian holiday missing from it. The close-down days are not written:
        # the column is the public-holiday calendar.
        official = set(personal.get("_sheet_holidays", personal["_holidays"]))
        want = sorted(official | st.holidays)
        if set(want) != st.holidays or L.bad_holiday_cells:
            # Rewrite the column from the first data row: every cell is emptied
            # first (which also clears empty-text cells that break WORKDAY), then
            # the holidays are listed in date order.
            p.holiday_adds = [(L.first_data_row + i, h) for i, h in enumerate(want)]
    if L.order_link and st.links is not None:
        for num, row in sorted(st.by_order.items(), key=lambda kv: kv[1]):
            if row not in st.links and order_url(L, num):
                p.link_adds.append((row, num, order_url(L, num)))
    if L.key == "btk" and st.a2 is not None:
        pat = re.compile(r"(status as at )\d{1,2} [A-Za-z]+ \d{4}", re.IGNORECASE)
        if not pat.search(st.a2):
            p.notes.append("A2 has no 'status as at <date>' text; left unchanged.")
        else:
            new = pat.sub(lambda m: m.group(1) + long_date(today), st.a2, count=1)
            if new != st.a2:
                p.changes.append(CellChange(2, 0, st.a2, new, "status date"))
    return p


def col_letter(i: int) -> str:
    return chr(ord("A") + i)


def load_snapshot(data) -> dict[int, list[dict]]:
    """get_spreadsheet grid data (as saved by the routine) -> {sheet row: [cells from column A]}."""
    if isinstance(data, dict) and "content" in data:
        data = data["content"]
    rows: dict[int, list[dict]] = {}
    for sh in (data or {}).get("sheets", []):
        for block in sh.get("data", []):
            r0, c0 = block.get("startRow", 0), block.get("startColumn", 0)
            for i, rd in enumerate(block.get("rowData", [])):
                cells = rows.setdefault(r0 + i + 1, [])
                vals = rd.get("values", [])
                need = c0 + len(vals)
                cells.extend({} for _ in range(need - len(cells)))
                for j, v in enumerate(vals):
                    cells[c0 + j] = v
    return rows


def snapshot_rows_needed(plan: Plan) -> list[int]:
    return sorted({r for r, _, _ in plan.removes} | {c.row for c in plan.changes if c.personal})


def build_requests(st: SheetState, plan: Plan, snapshot: dict[int, list[dict]] | None = None
                   ) -> tuple[list[dict], list[dict]]:
    """(forward, rollback) spreadsheets.batchUpdate requests for one spreadsheet.
    Order: cell changes, new rows, holiday dates, then removals bottom-up. Removal
    deletes only columns A..(holiday column - 1) and shifts the cells below up, so
    the holiday column never moves. Rollback reverses all of it exactly, using
    the snapshot for corrected and removed rows."""
    L, sid = st.layout, st.layout.sheet_id
    width = L.last_col + 1
    snapshot = snapshot or {}
    need = snapshot_rows_needed(plan)
    missing = [r for r in need if r not in snapshot]
    if missing:
        raise SweepError(f"{L.label}: snapshot missing for rows {missing}")
    fwd, back = [], []
    if plan.appends:
        start = st.last_data_row + 1
        end = start + len(plan.appends) - 1
        if end > st.row_count:
            extra = end - st.row_count
            fwd.append({"appendDimension": {"sheetId": sid, "dimension": "ROWS", "length": extra}})
            back.append({"deleteDimension": {"range": {"sheetId": sid, "dimension": "ROWS",
                                                       "startIndex": st.row_count,
                                                       "endIndex": st.row_count + extra}}})
        dest = {"sheetId": sid, "startRowIndex": start - 1, "endRowIndex": end,
                "startColumnIndex": 0, "endColumnIndex": width}
        if st.last_data_row >= L.first_data_row:
            src = {"sheetId": sid, "startRowIndex": st.last_data_row - 1, "endRowIndex": st.last_data_row,
                   "startColumnIndex": 0, "endColumnIndex": width}
            for pt in ("PASTE_FORMAT", "PASTE_DATA_VALIDATION"):
                fwd.append({"copyPaste": {"source": src, "destination": dest, "pasteType": pt}})
            # The pasted format carries the row above's Shopify order link; give each
            # new row its own verified link (or none), never the copied one.
            oc = {"startColumnIndex": L.order_col, "endColumnIndex": L.order_col + 1}
            link_rows = []
            for o in plan.appends:
                url = order_url(L, o.number)
                link_rows.append({"values": [{"userEnteredFormat": {"textFormat": {"link": {"uri": url}}}} if url
                                             else {}]})
            fwd.append({"updateCells": {"range": dict(dest, **oc), "rows": link_rows,
                                        "fields": "userEnteredFormat.textFormat.link"}})
            back.append({"updateCells": {"range": dict(dest, **oc), "rows": [{"values": [{}]}] * len(link_rows),
                                         "fields": "userEnteredFormat.textFormat.link"}})
        rows = [{"values": [({"userEnteredValue": v} if v else {}) for v in new_row_cells(L, start + i, o, *_PROMISE)]}
                for i, o in enumerate(plan.appends)]
        fwd.append({"updateCells": {"range": dest, "rows": rows, "fields": "userEnteredValue"}})
        back.append({"updateCells": {"range": dest, "rows": [{"values": [{}] * width}] * len(rows),
                                     "fields": "userEnteredValue"}})
    for ch in plan.changes:
        rng = {"sheetId": sid, "startRowIndex": ch.row - 1, "endRowIndex": ch.row,
               "startColumnIndex": ch.col, "endColumnIndex": ch.col + 1}
        if isinstance(ch.new, dt.date):
            cell = {"userEnteredValue": {"numberValue": date_to_serial(ch.new)},
                    "userEnteredFormat": {"numberFormat": {"type": "DATE", "pattern": L.date_pattern}}}
            fields = "userEnteredValue,userEnteredFormat.numberFormat"
        elif isinstance(ch.new, Formula):
            cell, fields = {"userEnteredValue": {"formulaValue": str(ch.new)}}, "userEnteredValue"
        elif ch.new == CLEAR:
            cell, fields = {}, "userEnteredValue"
        else:
            cell, fields = {"userEnteredValue": {"stringValue": ch.new}}, "userEnteredValue"
        fwd.append({"updateCells": {"range": rng, "rows": [{"values": [cell]}], "fields": fields}})
        if ch.row in snapshot:
            snap = snapshot[ch.row][ch.col] if ch.col < len(snapshot[ch.row]) else {}
            old = {k: snap[k] for k in ("userEnteredValue", "userEnteredFormat") if k in snap}
            back.append({"updateCells": {"range": rng, "rows": [{"values": [old]}],
                                         "fields": "userEnteredValue,userEnteredFormat.numberFormat"}})
        else:
            old = {"userEnteredValue": {"stringValue": str(ch.old)}} if not _blank(ch.old) else {}
            back.append({"updateCells": {"range": rng, "rows": [{"values": [old]}], "fields": "userEnteredValue"}})
    for row, num, url in plan.link_adds:
        rng = {"sheetId": sid, "startRowIndex": row - 1, "endRowIndex": row,
               "startColumnIndex": L.order_col, "endColumnIndex": L.order_col + 1}
        fwd.append({"updateCells": {"range": rng, "fields": "userEnteredFormat.textFormat.link",
                                    "rows": [{"values": [{"userEnteredFormat": {"textFormat": {"link": {"uri": url}}}}]}]}})
        back.append({"updateCells": {"range": rng, "fields": "userEnteredFormat.textFormat.link",
                                     "rows": [{"values": [{}]}]}})
    if plan.holiday_adds:
        col = {"startColumnIndex": L.holiday_col, "endColumnIndex": L.holiday_col + 1}
        whole = {"sheetId": sid, "startRowIndex": L.first_data_row - 1, "endRowIndex": st.row_count, **col}
        # One request that empties every cell of the column (same effect as sending
        # an empty cell for each row, and short enough to copy exactly).
        blank = {"repeatCell": {"range": whole, "cell": {}, "fields": "userEnteredValue"}}
        def put(row, d):
            return {"updateCells": {"range": {"sheetId": sid, "startRowIndex": row - 1, "endRowIndex": row, **col},
                                    "rows": [{"values": [{"userEnteredValue": {"numberValue": date_to_serial(d)},
                                              "userEnteredFormat": {"numberFormat": {"type": "DATE",
                                                                                     "pattern": L.date_pattern}}}]}],
                                    "fields": "userEnteredValue,userEnteredFormat.numberFormat"}}
        fwd.append(blank)
        fwd += [put(r, h) for r, h in plan.holiday_adds]
        old = [(n, parse_sheet_date(rr[L.holiday_col])) for n, rr in sorted(st.rows.items())
               if str(rr[L.holiday_col]).strip()]
        back += [put(n, h) for n, h in reversed(old)]   # reversed below: runs after the clear
        back.append(blank)
    back.reverse()
    reinserts = []
    for row, _, _ in sorted(plan.removes, reverse=True):
        rng = {"sheetId": sid, "startRowIndex": row - 1, "endRowIndex": row,
               "startColumnIndex": 0, "endColumnIndex": L.holiday_col}
        fwd.append({"deleteRange": {"range": rng, "shiftDimension": "ROWS"}})
        cells = (snapshot[row] + [{}] * L.holiday_col)[:L.holiday_col]
        keep = [{k: c[k] for k in ("userEnteredValue", "userEnteredFormat", "dataValidation") if k in c}
                for c in cells]
        reinserts.append({"insertRange": {"range": rng, "shiftDimension": "ROWS"}})
        reinserts.append({"updateCells": {"range": rng, "rows": [{"values": keep}],
                                          "fields": "userEnteredValue,userEnteredFormat,dataValidation"}})
    # Undo removals first (top-down), which puts every other row back where it was.
    paired = [reinserts[i:i + 2] for i in range(0, len(reinserts), 2)][::-1]
    back = [req for pair in paired for req in pair] + back
    return fwd, back


_PROMISE = (13, "7-13 business days")   # set from config in cmd_plan
_BTK_END: dt.date | None = None           # btk_register.dispatch_ended, set in cmd_plan
_TODAY: dt.date = dt.date.today()
_ORDER_IDS: dict[int, str] = {}           # order number -> Shopify legacyResourceId (work/order_ids.json)


def order_url(L: "Layout", num: int) -> str | None:
    """The verified Shopify admin link for an order: only from the id Shopify returned
    for that order name (work/order_ids.json), never guessed."""
    oid = _ORDER_IDS.get(num)
    return L.order_link.format(id=oid) if (L.order_link and oid) else None


def load_links(grid) -> dict[int, str]:
    """get_spreadsheet grid data (hyperlink field) of the order-number column ->
    {sheet row: url} for every cell that carries a link."""
    out = {}
    for start, rows in grid_rows(grid):
        for i, r in enumerate(rows):
            v = (r.get("values") or [{}])[0] or {}
            url = v.get("hyperlink") or (((v.get("userEnteredFormat") or {}).get("textFormat") or {})
                                         .get("link") or {}).get("uri")
            if url:
                out[start + i + 1] = url
    return out


def only_standard(plan: Plan) -> Plan:
    """The plan without the personalised-order actions (used while
    personalisation.writes_enabled is false)."""
    return Plan(plan.layout, [o for o in plan.appends if not o.personalised],
                [c for c in plan.changes if not c.personal], plan.notes,
                link_adds=list(plan.link_adds), flags=list(plan.flags))


HOLIDAY_FORMULA_COLS = {"fault_log": "DFGIJ", "btk": "DEGH"}   # formulas that use the holiday range


def problem_cells(problems: list[str]) -> list[tuple[str, str]]:
    """'Order Fault Log: D2 shows #VALUE!' -> ('D', '#VALUE!'); other problems -> ('', text)."""
    out = []
    for x in problems:
        m = re.search(r": ([A-Z])\d+ shows (#\S+)$", x)
        out.append((m.group(1), m.group(2)) if m else ("", x))
    return out


# --------------------------------------------------------------------------
# Checks
# --------------------------------------------------------------------------

def check_errors(label: str, values: list[list]) -> list[str]:
    out = []
    for i, r in enumerate(values):
        for j, v in enumerate(r):
            if isinstance(v, str) and v.strip() in ERROR_MARKERS:
                out.append(f"{label}: {col_letter(j)}{i + 1} shows {v.strip()}")
    return out


def check_btk_counts(values: list[list], L: Layout) -> list[str]:
    data = values[L.first_data_row - 1:]
    st = lambda r: r[L.status_col] if len(r) > L.status_col else ""  # noqa: E731
    want = {4: sum(st(r) == BTK_LATE for r in data),
            5: sum(st(r) == BTK_OPEN for r in data),
            6: sum(1 for r in data if r and str(r[0]).strip())}
    names = {4: "Orders dispatched late", 5: "Not yet dispatched", 6: "Total"}
    out = []
    for row, n in want.items():
        got = values[row - 1][1] if len(values) >= row and len(values[row - 1]) > 1 else ""
        if str(got).strip() != str(n):
            out.append(f"BTK Service Register: B{row} ({names[row]}) shows {got!r} but the rows give {n}")
    return out


def check_never_mention(label: str, payload, terms: list[str]) -> list[str]:
    """The BTK Service Register is shared with BTK: it must never name another
    3PL. Scans any cell values or request JSON for the configured terms."""
    text = json.dumps(payload, ensure_ascii=False).lower()
    return [f"{label}: contains '{t}', which must never appear in the sheet shared with BTK"
            for t in terms if t.lower() in text]


def sheet_problems(L: Layout, values: list[list], never: list[str] | None = None) -> list[str]:
    p = check_errors(L.label, values)
    if L.key == "btk":
        p += check_btk_counts(values, L)
        p += check_never_mention(L.label, values, never or [])
    return p


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

def describe(plan: Plan, st: SheetState, cutoffs: dict[str, dt.time]) -> list[str]:
    L = plan.layout
    out = [f"== {L.label} / {L.tab} =="]
    if plan.appends:
        start = st.last_data_row + 1
        out.append(f"Add {len(plan.appends)} row(s) from row {start}:")
        for i, o in enumerate(plan.appends):
            tpl_for_cutoff = "BTK" if L.key == "btk" else o.tpl
            cut = cutoffs.get(tpl_for_cutoff or "", cutoffs["BTK"])
            rec = received_by_3pl(o.placed, cut, st.holidays)
            if o.dispatched:
                disp = (f"dispatched {short_date(o.dispatched)} "
                        f"(+{networkdays(o.order_date + dt.timedelta(days=1), o.dispatched, st.holidays) - 2} bd late, "
                        f"{networkdays(rec, o.dispatched, st.holidays) - 1} bd after cut-off)")
            elif o.outstanding:
                disp = f"part dispatched, {o.outstanding} unit(s) still to ship"
            else:
                disp = "not dispatched"
            tpl = f" | {o.tpl}" if L.key == "fault_log" else ""
            tpl += " | personalised (13 business days)" if o.personalised and L.key == "fault_log" else ""
            status = L.late_status if o.dispatched else L.open_status
            out.append(f"  row {start + i}: #{o.number} | {short_date(o.order_date)} {hhmm(o.placed.time())}"
                       f" | received {short_date(rec)} | due {short_date(o.due)} | {disp}{tpl} | {status}")
    else:
        out.append("Add: none")
    if plan.changes:
        out.append(f"Change {len(plan.changes)} cell(s):")
        for ch in plan.changes:
            old = "(blank)" if _blank(ch.old) else ch.old
            new = short_date(ch.new) if isinstance(ch.new, dt.date) else "(blank)" if ch.new == CLEAR else ch.new
            if ch.row == 2 and ch.col == 0:
                m_old = re.search(r"status as at [^.,]*", str(old), re.I)
                m_new = re.search(r"status as at [^.,]*", str(new), re.I)
                old, new = (m_old.group(0) if m_old else old), (m_new.group(0) if m_new else new)
            out.append(f"  {col_letter(ch.col)}{ch.row}: {old} -> {new}   ({ch.why})")
    else:
        out.append("Change: none")
    if plan.removes:
        out.append(f"Remove {len(plan.removes)} personalised row(s) (on time under the 13-business-day promise, "
                   "or not overdue yet):")
        out += [f"  row {r} #{n}: {why}" for r, n, why in sorted(plan.removes)]
    if plan.reviews:
        out.append(f"Keep {len(plan.reviews)} personalised row(s) that are not late but have people's notes "
                   "(review and close or remove by hand):")
        out += [f"  {x}" for x in plan.reviews]
    if plan.holiday_adds:
        out.append(f"Rewrite the holiday column {col_letter(L.holiday_col)} (empty {col_letter(L.holiday_col)}"
                   f"{L.first_data_row}:{col_letter(L.holiday_col)}{st.row_count}, then list): "
                   + ", ".join(short_date(h) for _, h in plan.holiday_adds))
    if plan.link_adds:
        out.append(f"Add the missing Shopify order link to {len(plan.link_adds)} order-number cell(s) "
                   f"(column {col_letter(L.order_col)}; existing links are never changed):")
        out += [f"  row {r} #{n}" for r, n, _ in plan.link_adds]
    if plan.flags:
        out.append(f"NEEDS A PERSON ({len(plan.flags)}): not written, evidence needed:")
        out += [f"  {f}" for f in plan.flags]
    out += [f"  note: {n}" for n in plan.notes]
    return out


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def load_cfg() -> dict:
    return json.loads((HERE / "config.json").read_text())


def melb_today(cfg: dict, override: str | None) -> dt.date:
    if override:
        return dt.date.fromisoformat(override)
    return dt.datetime.now(ZoneInfo(cfg["timezone"])).date()


def read_values(name: str) -> list[list]:
    path = WORK / name
    if not path.exists():
        raise SweepError(f"Missing {path.relative_to(HERE.parent)}")
    data = json.loads(path.read_text())
    return data["values"] if isinstance(data, dict) else data


def personal_cfg(cfg: dict) -> dict:
    personal = dict(cfg.get("personalisation") or {})
    personal.setdefault("promise_business_days", 13)
    personal.setdefault("promise_text", "7-13 business days")
    public = {dt.date.fromisoformat(d) for d in cfg.get("vic_public_holidays", [])}
    # Public holidays plus the yearly warehouse/AusCraft close-down (weekdays only matter).
    personal["_holidays"] = public | {d for d in shutdown_days(cfg, public) if d.weekday() < 5}
    personal["_sheet_holidays"] = set(public)
    return personal


def cmd_explain(cfg, args) -> int:
    """How each order's due date and dispatch were decided (personalised rules included)."""
    tz = ZoneInfo(cfg["timezone"])
    today = melb_today(cfg, args.today)
    holidays = set()
    try:
        holidays = _states(cfg)[0].holidays
    except (SweepError, FileNotFoundError):
        pass
    c = dict(cfg, personalisation=personal_cfg(cfg))
    raw = load_orders(WORK / "orders.txt")
    ev = evaluate_all(raw, holidays, today, tz, c)
    for n in args.orders:
        o = ev.get(int(str(n).lstrip("#")))
        if o is None:
            print(f"#{n}: not in orders.txt")
            continue
        verdict = "LATE" if o.late else ("on time" if o.dispatched else "not due yet")
        chain = f" (original #{o.root}; chain {', '.join('#%d' % m for m in o.chain)})" if o.chain else ""
        kind = "personalised" if o.personalised else "standard"
        disp = f"dispatched {o.dispatched:%a %d %b %Y}" if o.dispatched else "not dispatched"
        print(f"#{o.number}: placed {o.placed:%a %d %b %Y %H:%M}{chain} | {kind} | due {o.due:%a %d %b %Y} | {disp}")
        print(f"    {verdict}; {o.basis or 'first Shopify fulfilment'}")
    return 0


def shutdown_days(cfg: dict, public: set[dt.date]) -> set[dt.date]:
    """The yearly close-down: from `shutdown.starts` (23 Dec) up to, not including,
    the first working Monday in January (a Monday that is a public holiday doesn't
    count). Worked out for every year whose following January is in the holiday list."""
    sd = cfg.get("shutdown")
    if not sd:
        return set()
    month, day = (int(x) for x in sd["starts"].split("-"))
    out = set()
    for year in sorted({h.year - 1 for h in public if h.month == 1}):
        d = dt.date(year, month, day)
        reopen = dt.date(year + 1, 1, 1)
        while reopen.weekday() != 0 or reopen in public:
            reopen += dt.timedelta(days=1)
        while d < reopen:
            out.add(d)
            d += dt.timedelta(days=1)
    return out


def cmd_should_run(cfg, args) -> int:
    today = melb_today(cfg, args.today)
    sc = cfg["schedule"]
    gap = (today - dt.date.fromisoformat(sc["anchor_date"])).days
    print("RUN" if gap >= 0 and gap % sc["every_n_days"] == 0 else "SKIP", today)
    return 0


def _states(cfg) -> tuple[SheetState, SheetState]:
    meta = json.loads((WORK / "meta.json").read_text()) if (WORK / "meta.json").exists() else {}
    fl, bt = layouts(cfg)
    out = (build_state(fl, read_values("fault_log.json"), meta.get("fault_log", {}).get("row_count", 10**6)),
           build_state(bt, read_values("btk.json"), meta.get("btk", {}).get("row_count", 10**6)))
    for st in out:
        f = WORK / f"{st.layout.key}_holiday_cells.json"
        if f.exists():
            st.layout = replace(st.layout, bad_holiday_cells=holiday_cell_problems(st.layout, json.loads(f.read_text())))
        f = WORK / f"{st.layout.key}_links.json"
        if f.exists():
            st.links = load_links(json.loads(f.read_text()))
    return out


def protected_column_changes(L: Layout, before: list[list], after: list[list]) -> list[str]:
    """What the write must never change: the rows above the headings (metadata and
    headings) and, for every order still in the tab, its column M (customer
    context, Fault Log) text. Order rows that are gone must have had none."""
    probs = []
    Lb, La = live_layout(L, before), live_layout(L, after)
    if Lb.first_data_row != La.first_data_row:
        probs.append(f"{L.label}: headings row moved from {Lb.first_data_row - 1} to {La.first_data_row - 1}")
    # Only a tab with a detected headings row (the Fault Log's metadata + headings);
    # the BTK register's title rows carry the status date and counts, which change.
    for i in range(Lb.first_data_row - 1 if L.header_first_cell else 0):
        b = [str(v) for v in (before[i] if i < len(before) else [])]
        a = [str(v) for v in (after[i] if i < len(after) else [])]
        if b + [""] * (len(a) - len(b)) != a + [""] * (len(b) - len(a)):
            probs.append(f"{L.label}: row {i + 1} (metadata/headings) changed")
    for col in [c for c in L.keep_cols if c != L.notes_col]:
        def by_order(vals, first):
            out = {}
            for r in vals[first - 1:]:
                num = order_number(r[Lb.order_col]) if len(r) > Lb.order_col else None
                if num is not None:
                    out[num] = str(r[col]) if len(r) > col else ""
            return out
        b, a = by_order(before, Lb.first_data_row), by_order(after, La.first_data_row)
        for num, text in b.items():
            if num in a and a[num] != text:
                probs.append(f"{L.label}: {col_letter(col)} changed for order {num}")
            elif num not in a and text.strip():
                probs.append(f"{L.label}: order {num} with {col_letter(col)} text was removed")
    return probs


def cmd_stale(cfg, args) -> int:
    orders = load_orders(WORK / "orders.txt")
    missing = set()
    for st in _states(cfg):
        for num, row in st.by_order.items():
            if _blank(st.rows[row][st.layout.dispatched_col]) and num not in orders:
                missing.add(num)
    missing |= chain_references(orders)   # originals/replacements named in order notes
    missing |= chain_members_without_scans(orders, personal_cfg(cfg))   # re-read with step 2b
    if missing:
        print(" OR ".join(f"name:#{n}" for n in sorted(missing)))
    else:
        print("NONE")
    return 0


def cmd_plan(cfg, args) -> int:
    tz = ZoneInfo(cfg["timezone"])
    today = melb_today(cfg, args.today)
    states = _states(cfg)
    never = cfg["btk_register"].get("never_mention", [])
    pre = {st.layout.key: sheet_problems(st.layout, read_values(f), never)
           for st, f in zip(states, ("fault_log.json", "btk.json"))}

    raw = load_orders(WORK / "orders.txt")
    mapping = cfg["location_to_3pl"]
    cutoffs = {k: dt.time.fromisoformat(v) for k, v in cfg["cutoffs"].items()}
    personal = personal_cfg(cfg)
    global _PROMISE, _BTK_END, _TODAY
    _PROMISE = (personal["promise_business_days"], personal["promise_text"])
    end = cfg["btk_register"].get("dispatch_ended")
    _BTK_END, _TODAY = (dt.date.fromisoformat(end) if end else None), today
    global _ORDER_IDS
    f = WORK / "order_ids.json"
    _ORDER_IDS = {int(str(k).lstrip("#")): str(v) for k, v in json.loads(f.read_text()).items()} if f.exists() else {}
    per_sheet = [evaluate_all(raw, st.holidays, today, tz, cfg) for st in states]
    plans = [plan_sheet(st, o, today, personal, personal_holidays(st.holidays, personal))
             for st, o in zip(states, per_sheet)]
    enabled = bool(personal.get("writes_enabled"))
    warnings = []
    for st, p in zip(states, plans):
        probs = pre[st.layout.key]
        if not probs:
            continue
        cells = problem_cells(probs)
        fixable = (enabled and p.holiday_adds and
                   all(c in HOLIDAY_FORMULA_COLS[st.layout.key] and v == "#VALUE!" for c, v in cells))
        msg = (f"{st.layout.label} shows {len(probs)} error cell(s) ("
               + ", ".join(sorted({f'{c} {v}' if c else v for c, v in cells})) + ")")
        if fixable:
            warnings.append(msg + ": formulas that use the holiday column; the holiday-column rewrite below "
                            "should clear them (checked after writing, rolled back if not).")
        elif args.dry_run:
            warnings.append(msg + ". A live run would stop here and write nothing.")
        else:
            raise SweepError("The sheets already show problems, so nothing will be written:\n  " + "\n  ".join(probs))

    ev = per_sheet[0]
    window_start = today - dt.timedelta(days=cfg["lookback_days"] + 1)
    in_window = [o for o in ev.values() if o.order_date >= window_start]
    excl: dict[str, int] = {}
    for o in in_window:
        if o.excluded:
            excl[o.excluded] = excl.get(o.excluded, 0) + 1
    late_by: dict[str, int] = {}
    for o in in_window:
        if o.late and not o.excluded:
            late_by[o.tpl or "(no location)"] = late_by.get(o.tpl or "(no location)", 0) + 1
    new_by: dict[str, int] = {}
    for o in plans[0].appends:
        new_by[o.tpl or "(no location)"] = new_by.get(o.tpl or "(no location)", 0) + 1
    unmapped = sorted({loc.strip() for o in ev.values() if o.location and not o.excluded and o.late
                       for loc in o.location.split(",") if not map_3pl(loc.strip(), mapping)[1]})
    fmt = lambda d: ", ".join(f"{k} {v}" for k, v in sorted(d.items())) or "none"  # noqa: E731

    lines = [f"Late dispatch sweep, {today:%a %d %b %Y} (Melbourne), mode: {cfg['mode']}",
             "Personalised orders: " + personal["promise_text"] + f" promise, due {personal['promise_business_days']} "
             "business days after the original order; dispatched = every parcel's first carrier scan. "
             + ("Writes ENABLED." if enabled else "Writes OFF (personalisation.writes_enabled is false): "
                "personalised changes below are shown but NOT written.")]
    if states[0].holidays != states[1].holidays:
        lines.append("WARNING: the two sheets list different holidays; each sheet uses its own.")
    if not any(h >= today for h in states[0].holidays | states[1].holidays):
        lines.append("WARNING: no public holidays on or after today are listed in the sheets.")
    lines += [f"WARNING: {w}" for w in warnings]
    for u in cfg.get("unconfirmed_holidays", []):
        lines.append(f"FLAG: {u['name']} ({u['year']}) is not yet confirmed on the official Victorian list; "
                     "it is NOT counted as a holiday and not written to the sheets. Add the date to "
                     "vic_public_holidays once it is announced.")
    for st in states:
        if st.layout.bad_holiday_cells:
            lines.append(f"NOTE: {st.layout.label} holiday cells hold text instead of dates in rows "
                         f"{list(st.layout.bad_holiday_cells)[:10]}; the holiday column is rewritten so they are truly blank.")
    lines += [
        f"Orders checked: {len(in_window)} placed in the last {cfg['lookback_days']} days"
        + (f" (+{len(ev) - len(in_window)} older orders looked up for open rows)" if len(ev) > len(in_window) else ""),
        f"Excluded: {fmt(excl)}",
        f"Late orders in the window by 3PL: {fmt(late_by)}",
        f"New late orders by 3PL: {fmt(new_by)}",
        f"New rows: Fault Log {len(plans[0].appends)}, BTK {len(plans[1].appends)}",
        f"Cells to update: Fault Log {len(plans[0].changes)}, BTK {len(plans[1].changes)}",
        f"Personalised rows to remove: Fault Log {len(plans[0].removes)}, BTK {len(plans[1].removes)}; "
        f"kept for review: Fault Log {len(plans[0].reviews)}, BTK {len(plans[1].reviews)}",
        f"Unmapped locations: {', '.join(unmapped) or 'none'}",
        "",
    ]
    for st, p in zip(states, plans):
        lines += describe(p, st, cutoffs) + [""]

    WORK.mkdir(exist_ok=True)
    meta = json.loads((WORK / "meta.json").read_text()) if (WORK / "meta.json").exists() else {}
    to_write = [p if enabled else only_standard(p) for p in plans]
    if args.dry_run:
        lines.append("DRY RUN (--dry-run): no request files written.")
        text = "\n".join(lines)
        (WORK / "summary.txt").write_text(text + "\n")
        print(text)
        return 0
    snaps, wanted = [], {}
    for st, p, key in zip(states, to_write, ("fault_log", "btk")):
        rows = snapshot_rows_needed(p)
        path = WORK / f"{key}_snapshot.json"
        snap = load_snapshot(json.loads(path.read_text())) if path.exists() else {}
        last = col_letter(st.layout.holiday_col - 1)
        if [r for r in rows if r not in snap]:
            wanted[key] = [f"'{st.layout.tab}'!A{r}:{last}{r}" for r in rows]
        snaps.append(snap)
    if wanted:
        (WORK / "snapshot_ranges.json").write_text(json.dumps(wanted, indent=1))
        lines.append("SNAPSHOT NEEDED: save the grid data of these rows, then run plan again: "
                     + json.dumps(wanted))
        text = "\n".join(lines)
        (WORK / "summary.txt").write_text(text + "\n")
        print(text)
        return 3
    for st, p, key, snap in zip(states, to_write, ("fault_log", "btk"), snaps):
        fwd, back = build_requests(st, p, snap)
        if key == "btk":
            bad = check_never_mention("BTK Service Register writes", fwd, never)
            if bad:
                raise SweepError("Refusing to write: " + "; ".join(bad))
        body = {"spreadsheetId": st.layout.spreadsheet_id, "requests": fwd}
        rev = meta.get(key, {}).get("revision_id")
        if rev:
            body["writeControl"] = {"requiredRevisionId": rev}
        (WORK / f"{key}_requests.json").write_text(json.dumps(body, ensure_ascii=False, indent=1))
        (WORK / f"{key}_rollback.json").write_text(json.dumps(
            {"spreadsheetId": st.layout.spreadsheet_id, "requests": back}, ensure_ascii=False, indent=1))
    lines.append("Writes needed: " + (", ".join(
        k for k, p in (("fault_log", to_write[0]), ("btk", to_write[1]))
        if p.appends or p.changes or p.removes or p.holiday_adds or p.link_adds) or "none"))
    text = "\n".join(lines)
    (WORK / "summary.txt").write_text(text + "\n")
    print(text)
    return 0


def cmd_verify(cfg, args) -> int:
    global _ORDER_IDS
    f = WORK / "order_ids.json"
    _ORDER_IDS = {int(str(k).lstrip("#")): str(v) for k, v in json.loads(f.read_text()).items()} if f.exists() else {}
    fl, bt = layouts(cfg)
    problems = []
    never = cfg["btk_register"].get("never_mention", [])
    for L, f in ((fl, "fault_log_after.json"), (bt, "btk_after.json")):
        after = read_values(f)
        problems += sheet_problems(live_layout(L, after), after, never)
        before_f = f.replace("_after", "")
        if (WORK / before_f).exists():
            problems += protected_column_changes(L, read_values(before_f), after)
        lb, la = WORK / f"{L.key}_links.json", WORK / f"{L.key}_links_after.json"
        if lb.exists() and la.exists() and (WORK / before_f).exists():
            problems += link_problems(L, read_values(before_f), load_links(json.loads(lb.read_text())),
                                      after, load_links(json.loads(la.read_text())))
        hf = WORK / f"{L.key}_holiday_cells_after.json"
        if hf.exists():
            bad = holiday_cell_problems(live_layout(L, after), json.loads(hf.read_text()))
            if bad:
                problems.append(f"{L.label}: holiday cells hold text, not dates, in rows {list(bad)[:10]}")
    text = ("Verification: FAILED\n  " + "\n  ".join(problems)) if problems else \
        "Verification: no #REF!/#VALUE!/#NAME?/#N/A; BTK B4:B6 match the rows."
    (WORK / "verify.txt").write_text(text + "\n")
    print(text)
    return 1 if problems else 0


def stamp_text(now: dt.datetime) -> str:
    """The Fault Log's B1 format, e.g. '02 Jan 2027 10:41:07 AEDT +1100'."""
    return now.strftime("%d %b %Y %H:%M:%S %Z %z")


def cmd_stamp(cfg, args) -> int:
    """After confirmed writes only: B1 = the actual update time with timezone,
    D1 = who updated (Claude). Only for the Fault Log, and only when A1/C1 still
    read 'Last updated' / 'Updated by'. Writes work/fault_log_stamp_requests.json."""
    fl, _ = layouts(cfg)
    meta = fl.metadata or {}
    out = WORK / "fault_log_stamp_requests.json"
    out.unlink(missing_ok=True)
    if not meta:
        print("No metadata row configured; nothing to stamp.")
        return 0
    if not (WORK / "verify.txt").exists() or "FAILED" in (WORK / "verify.txt").read_text():
        raise SweepError("stamp: verification has not passed; nothing stamped")
    vals = read_values("fault_log_after.json") if (WORK / "fault_log_after.json").exists() else read_values("fault_log.json")
    row = [str(v) for v in (vals[0] if vals else [])] + [""] * 4
    labels = meta.get("labels", {"A1": "Last updated", "C1": "Updated by"})
    if row[0].strip() != labels["A1"] or row[2].strip() != labels["C1"]:
        print(f"Row 1 reads '{row[0]}' / '{row[2]}', not '{labels['A1']}' / '{labels['C1']}'; not stamped.")
        return 0
    now = dt.datetime.now(ZoneInfo(cfg["timezone"]))
    if args.at:
        now = dt.datetime.fromisoformat(args.at).astimezone(ZoneInfo(cfg["timezone"]))
    sid = fl.sheet_id
    cell = lambda col, text: {"updateCells": {  # noqa: E731
        "range": {"sheetId": sid, "startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": col, "endColumnIndex": col + 1},
        "rows": [{"values": [{"userEnteredValue": {"stringValue": text}}]}], "fields": "userEnteredValue"}}
    reqs = [cell(1, stamp_text(now)), cell(3, meta.get("updated_by", "Claude"))]
    out.write_text(json.dumps({"spreadsheetId": fl.spreadsheet_id, "requests": reqs}, indent=1))
    print(f"Stamp: B1 '{stamp_text(now)}', D1 '{meta.get('updated_by', 'Claude')}' -> {out.name}")
    return 0


def cmd_finish(cfg, args) -> int:
    today = melb_today(cfg, args.today)
    parts = [f"=== Run at {dt.datetime.now(ZoneInfo(cfg['timezone'])):%Y-%m-%d %H:%M} Melbourne: {args.status.upper()} ==="]
    for f in ("summary.txt", "verify.txt"):
        if (WORK / f).exists():
            parts.append((WORK / f).read_text().rstrip())
    parts.append(f"Errors: {args.note or 'none'}")
    entry = "\n".join(parts) + "\n\n"
    logs = HERE / "logs"
    logs.mkdir(exist_ok=True)
    name = f"{today:%Y-%m-%d}.txt"
    with open(logs / name, "a") as fh:
        fh.write(entry)
    print(entry)
    if args.push:
        print(push_log(cfg["logs_branch"], name, entry))
    return 0


def push_log(branch: str, name: str, entry: str) -> str:
    """Append the entry to late-dispatch-sweep/logs/<name> on the logs branch and push.
    Uses a temporary worktree so the checked-out branch is left alone."""
    repo = HERE.parent
    tmp = Path(tempfile.mkdtemp())
    wt = tmp / "wt"
    git = lambda *a, cwd=repo: subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True)  # noqa: E731
    try:
        if git("fetch", "origin", branch).returncode == 0:
            r = git("worktree", "add", "-B", branch, str(wt), f"origin/{branch}")
        else:
            r = git("worktree", "add", "--detach", str(wt))
            if r.returncode == 0:
                git("checkout", "--orphan", branch, cwd=wt)
                git("rm", "-rfq", ".", cwd=wt)
        if r.returncode != 0:
            return f"Log not pushed (worktree): {r.stderr.strip()}"
        dest = wt / "late-dispatch-sweep" / "logs" / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "a") as fh:
            fh.write(entry)
        git("add", str(dest.relative_to(wt)), cwd=wt)
        c = git("commit", "-qm", f"Late dispatch sweep log {name[:-4]}", cwd=wt)
        if c.returncode != 0:
            return f"Log not pushed (commit): {c.stderr.strip() or c.stdout.strip()}"
        for wait in (0, 2, 4, 8, 16):
            if wait:
                import time
                time.sleep(wait)
            p = git("push", "-u", "origin", branch, cwd=wt)
            if p.returncode == 0:
                return f"Log pushed to branch {branch}"
        return f"Log not pushed (push): {p.stderr.strip()}"
    finally:
        git("worktree", "remove", "--force", str(wt))
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["should-run", "stale", "plan", "verify", "stamp", "finish", "explain"])
    ap.add_argument("orders", nargs="*", help="explain: order numbers")
    ap.add_argument("--today", help="override today's Melbourne date (YYYY-MM-DD)")
    ap.add_argument("--status", default="ok", help="finish: ok, dry-run or failed")
    ap.add_argument("--note", default="", help="finish: error text to record")
    ap.add_argument("--push", action="store_true", help="finish: push the log to the logs branch")
    ap.add_argument("--dry-run", action="store_true", help="plan: show everything, write no request files")
    ap.add_argument("--at", help="stamp: the write time (ISO), default now")
    args = ap.parse_args(argv)
    cfg = load_cfg()
    try:
        return {"should-run": cmd_should_run, "stale": cmd_stale, "plan": cmd_plan,
                "verify": cmd_verify, "stamp": cmd_stamp, "finish": cmd_finish, "explain": cmd_explain}[args.command](cfg, args)
    except SweepError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
