#!/usr/bin/env python3
"""Positioning desk: how the hedge funds are betting on natural gas (CFTC COT).

Every Friday at 3:30 p.m. New York time the CFTC publishes positions as of Tuesday.
"Managed money" is the hedge funds and CTAs. This script tracks their net position
(long minus short) in NYMEX Henry Hub natural gas futures and ranks it against the
last 3 years (0 = most short they've been, 100 = most long).

This is NOT a buy/sell signal on its own. It tells you how crowded a side is:
very crowded longs fall hard if the weather turns mild; very crowded shorts get
squeezed if a cold snap shows up.

  python3 cot.py run          # fetch and compare
  python3 cot.py show

Data: the CFTC's disaggregated futures-only yearly files (cftc.gov/files/dea/history).
Public, no key. Finished years are cached in gas-desk/cot_cache.json.
"""
import argparse
import csv
import io
import json
import os
import re
import sys
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk_common import (DeskError, desk_path, http_get, iso, read_json, utcnow, write_json,  # noqa: E402
                         parse_iso)

NG_CODE = "023651"            # NAT GAS NYME - New York Mercantile Exchange (Henry Hub)
YEARLY = "https://www.cftc.gov/files/dea/history/fut_disagg_txt_%d.zip"
LOOKBACK_WEEKS = 156
CROWDED_HIGH, CROWDED_LOW = 85.0, 15.0


def _norm(k):
    return re.sub(r"[^a-z0-9]+", "_", str(k).strip().lower()).strip("_")


def _pick(row, *needles):
    exact = "_".join(needles)
    if exact in row:
        return row[exact]
    for k, v in row.items():
        if k.startswith("pct_of_") or k.startswith("change_in_"):
            continue
        if all(n in k for n in needles):
            return v
    return None


def _num(v):
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def normalize(rows, code=NG_CODE):
    out = {}
    for raw in rows:
        row = {_norm(k): v for k, v in raw.items()}
        c = str(_pick(row, "cftc_contract_market_code") or "").strip().strip('"')
        if c != code:
            continue
        date = str(_pick(row, "report_date_as_yyyy_mm_dd") or "")[:10]
        lng = _num(_pick(row, "m_money_positions_long_all"))
        sht = _num(_pick(row, "m_money_positions_short_all"))
        oi = _num(_pick(row, "open_interest_all"))
        name = _pick(row, "market_and_exchange_names")
        if re.match(r"\d{4}-\d{2}-\d{2}", date) and lng is not None and sht is not None:
            out[date] = {"date": date, "mm_long": lng, "mm_short": sht, "open_interest": oi,
                         "market": (name or "").strip()}
    return [out[d] for d in sorted(out)]


def rows_from_zip(blob):
    rows = []
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        for name in z.namelist():
            if name.lower().endswith((".txt", ".csv")):
                text = z.read(name).decode("utf-8", "replace")
                rows.extend(csv.DictReader(io.StringIO(text)))
    return rows


def fetch_yearly(code, years):
    """Finished years never change, so they are kept in gas-desk/cot_cache.json; only this year downloads."""
    cache_path = desk_path("cot_cache.json")
    cache = read_json(cache_path, {}) or {}
    this_year = utcnow().year
    rows = []
    for y in years:
        key = "%s:%d" % (code, y)
        if y < this_year and cache.get(key):
            rows.extend(cache[key])
            continue
        try:
            got = normalize(rows_from_zip(http_get(YEARLY % y, binary=True, timeout=120)), code)
        except (DeskError, zipfile.BadZipFile) as e:
            print("  ! CFTC %d file: %s" % (y, e), file=sys.stderr)
            continue
        if y < this_year and got:
            cache[key] = got
        rows.extend(got)
    write_json(cache_path, cache)
    by_date = {r["date"]: dict(r) for r in rows}
    return [by_date[d] for d in sorted(by_date)]


def load(code, offline=None):
    if offline:
        if offline.endswith(".zip"):
            with open(offline, "rb") as f:
                return normalize(rows_from_zip(f.read()), code)
        with open(offline, "r", encoding="utf-8") as f:
            return normalize(json.load(f), code)
    y = utcnow().year
    return fetch_yearly(code, [y - 3, y - 2, y - 1, y])


def analyse(data):
    if len(data) < 2:
        raise DeskError("not enough CFTC weeks for natural gas (got %d)" % len(data))
    for d in data:
        d["net"] = d["mm_long"] - d["mm_short"]
    cur, prev = data[-1], data[-2]
    window = [d["net"] for d in data[-LOOKBACK_WEEKS:]]
    lo, hi = min(window), max(window)
    idx = 50.0 if hi == lo else 100.0 * (cur["net"] - lo) / (hi - lo)
    res = {"report_date": cur["date"], "market": cur.get("market"), "mm_long": cur["mm_long"],
           "mm_short": cur["mm_short"], "net": cur["net"], "net_change": cur["net"] - prev["net"],
           "open_interest": cur.get("open_interest"), "cot_index": round(idx, 1),
           "weeks_in_index": len(window), "range_low": lo, "range_high": hi}
    notes = []
    if idx >= CROWDED_HIGH:
        res["crowding"] = "crowded long"
        notes.append("funds are near their most LONG in %d weeks: buying late is risky, a mild turn can drop it fast"
                     % len(window))
    elif idx <= CROWDED_LOW:
        res["crowding"] = "crowded short"
        notes.append("funds are near their most SHORT in %d weeks: selling late is risky, a cold snap can squeeze it"
                     % len(window))
    else:
        res["crowding"] = "not extreme"
        notes.append("fund positioning is not extreme (index %.0f of 100)" % idx)
    ch = res["net_change"]
    notes.append("funds %s %s contracts net this week" % ("added" if ch >= 0 else "cut", "{:,.0f}".format(abs(ch))))
    res["notes"] = notes
    return res


def run(code=NG_CODE, offline=None, now=None, quiet=False):
    data = load(code, offline)
    res = analyse(data)
    res["fetched_utc"] = iso(now or utcnow())
    write_json(desk_path("cot.json"), {"latest": res,
                                       "history": [{"date": d["date"], "net": d["net"]} for d in data[-LOOKBACK_WEEKS:]]})
    if not quiet:
        report(res)
    return res


def report(r):
    print("POSITIONING DESK  (CFTC, positions as of %s)" % r["report_date"])
    print("  Managed money: long {:,.0f}  short {:,.0f}  net {:+,.0f}  (week change {:+,.0f})".format(
        r["mm_long"], r["mm_short"], r["net"], r["net_change"]))
    print("  COT index: %.0f / 100 over %d weeks  ->  %s" % (r["cot_index"], r["weeks_in_index"], r["crowding"].upper()))
    for n in r["notes"]:
        print("   - " + n)


def main(argv=None):
    ap = argparse.ArgumentParser(description="CFTC positioning for natural gas")
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run")
    r.add_argument("--code", default=NG_CODE, help="CFTC contract market code (default 023651, NYMEX nat gas)")
    r.add_argument("--offline", help="saved JSON rows or a CFTC yearly zip (testing)")
    r.add_argument("--now")
    sub.add_parser("show")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "show":
            st = read_json(desk_path("cot.json"))
            if not st:
                raise DeskError("nothing saved yet: run 'cot.py run' first")
            report(st["latest"])
        else:
            run(getattr(a, "code", NG_CODE), getattr(a, "offline", None), parse_iso(getattr(a, "now", None)))
    except (DeskError, OSError, ValueError, zipfile.BadZipFile) as e:
        print("cot: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
