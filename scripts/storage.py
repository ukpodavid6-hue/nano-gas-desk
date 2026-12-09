#!/usr/bin/env python3
"""Storage desk: the US government's weekly natural gas inventory count (EIA).

This is the free, official version of the hedge funds' "oil tank shadows": how much
gas sits in US underground storage, released most Thursdays at 10:30 a.m. New York
time. Less gas than the 5-year average (a deficit) is a bullish backdrop; more (a
surplus) is bearish. The surplus or deficit shrinking or growing week to week shows
which way it is turning.

  python3 storage.py run      # fetch the latest report and compare
  python3 storage.py show     # print the last saved result
  python3 storage.py next     # when the next report comes out, in your time

Data: https://ir.eia.gov/ngs/wngsr.json (U.S. Energy Information Administration,
public domain, no key needed).
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk_common import (DeskError, desk_path, fmt_et, fmt_local, http_get, iso, minutes_to_eia,  # noqa: E402
                         next_eia_release, read_json, read_text, utcnow, write_json, parse_iso)

URL = "https://ir.eia.gov/ngs/wngsr.json"
PCT_THRESHOLD = 3.0       # % vs the 5-year average that counts as a real surplus/deficit
TREND_THRESHOLD = 10.0    # bcf change in the surplus/deficit week to week that counts as a turn


def _num(v):
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _find(obj, key):
    """First number stored under `key` anywhere inside obj (handles nested shapes)."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k.lower() == key.lower():
                n = _num(v)
                if n is not None:
                    return n
                inner = _find(v, "value") if isinstance(v, (dict, list)) else None
                if inner is None and isinstance(v, (dict, list)):
                    for x in (v.values() if isinstance(v, dict) else v):
                        if isinstance(x, bool):
                            continue
                        inner = _num(x)
                        if inner is not None:
                            break
                if inner is not None:
                    return inner
        for v in obj.values():
            r = _find(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find(v, key)
            if r is not None:
                return r
    return None


def _points(series):
    """[(date, value)] from the series' data, whatever its shape."""
    out = []
    for item in series.get("data") or []:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            out.append((str(item[0])[:10], _num(item[1])))
        elif isinstance(item, dict):
            d = next((str(v)[:10] for k, v in item.items() if "date" in k.lower() or k.lower() == "period"), None)
            v = next((_num(v) for k, v in item.items() if k.lower() in ("value", "val")), None)
            if d:
                out.append((d, v))
    return [(d, v) for d, v in out if v is not None]


def parse(text):
    doc = json.loads(text.lstrip("\ufeff"))
    series = None
    for s in doc.get("series") or []:
        sid = str(s.get("series_id", "")).lower()
        if "swo_r48" in sid or str(s.get("name", "")).lower().startswith("total lower 48"):
            series = s
            break
    if series is None:
        raise DeskError("EIA report has no 'total lower 48' series")
    pts = dict(_points(series))
    cur_w, wk_ago, yr_ago = str(doc.get("current_week", ""))[:10], str(doc.get("week_ago", ""))[:10], \
        str(doc.get("year_ago", ""))[:10]
    if cur_w not in pts:
        dates = sorted(pts)
        if not dates:
            raise DeskError("EIA report has no data points")
        cur_w = dates[-1]
    level = pts[cur_w]
    prev = pts.get(wk_ago)
    year = pts.get(yr_ago)
    calc = series.get("calculated", series)
    five = _find(calc, "5yr-avg")
    net = _find(calc, "net_change")
    if net is None and prev is not None:
        net = level - prev
    out = {"week_ending": cur_w, "release_date": doc.get("release_date"), "level_bcf": level,
           "net_change_bcf": net, "year_ago_bcf": year, "five_year_avg_bcf": five,
           "five_year_label": doc.get("5yr_avg") if isinstance(doc.get("5yr_avg"), str) else None}
    if five:
        out["vs_5yr_bcf"] = round(level - five, 1)
        out["vs_5yr_pct"] = round(100.0 * (level - five) / five, 1)
    if year:
        out["vs_year_ago_bcf"] = round(level - year, 1)
        out["vs_year_ago_pct"] = round(100.0 * (level - year) / year, 1)
    return out


def surprise(cur, fc_state):
    """Actual weekly change vs our own forecast for that week (storage_forecast.py)."""
    if not fc_state or cur.get("net_change_bcf") is None:
        return None
    for h in fc_state.get("history", []):
        if h.get("week_ending") == cur["week_ending"] and h.get("forecast") is not None:
            miss = cur["net_change_bcf"] - h["forecast"]
            return {"forecast": h["forecast"], "miss": round(miss, 1),
                    "threshold": round(max(8.0, 0.8 * (h.get("error") or 10.0)), 1)}
    return None


def classify(cur, last, sup=None):
    reasons, score = [], 0
    if sup:
        if sup["miss"] <= -sup["threshold"]:
            score += 1
            reasons.append("%.0f bcf LESS gas than our forecast (%+.0f expected): bullish surprise" % (
                -sup["miss"], sup["forecast"]))
        elif sup["miss"] >= sup["threshold"]:
            score -= 1
            reasons.append("%.0f bcf MORE gas than our forecast (%+.0f expected): bearish surprise" % (
                sup["miss"], sup["forecast"]))
        else:
            reasons.append("in line with our forecast (%+.0f expected, missed by %+.0f)" % (
                sup["forecast"], sup["miss"]))
    pct = cur.get("vs_5yr_pct")
    if pct is not None:
        if pct <= -PCT_THRESHOLD:
            score += 1
            reasons.append("storage %.1f%% BELOW the 5-year average: tight, supportive" % pct)
        elif pct >= PCT_THRESHOLD:
            score -= 1
            reasons.append("storage %+.1f%% ABOVE the 5-year average: plenty of gas, heavy" % pct)
        else:
            reasons.append("storage close to the 5-year average (%+.1f%%)" % pct)
    if last and last.get("vs_5yr_bcf") is not None and cur.get("vs_5yr_bcf") is not None \
            and last.get("week_ending") != cur.get("week_ending"):
        ch = cur["vs_5yr_bcf"] - last["vs_5yr_bcf"]
        if ch <= -TREND_THRESHOLD:
            score += 1
            reasons.append("vs-average balance fell %.0f bcf this week: tightening (bullish turn)" % ch)
        elif ch >= TREND_THRESHOLD:
            score -= 1
            reasons.append("vs-average balance rose %+.0f bcf this week: loosening (bearish turn)" % ch)
        else:
            reasons.append("vs-average balance about unchanged (%+.0f bcf)" % ch)
    score = max(-2, min(2, score))
    label = "bullish" if score >= 2 else "bearish" if score <= -2 else "lean bullish" if score == 1 \
        else "lean bearish" if score == -1 else "neutral"
    return label, score, reasons


def run(offline=None, now=None, quiet=False):
    now = now or utcnow()
    text = read_text(offline) if offline else http_get(URL)
    cur = parse(text)
    state = read_json(desk_path("storage.json"), {}) or {}
    hist = state.get("history", [])
    last = next((h for h in reversed(hist) if h.get("week_ending") != cur["week_ending"]), None)
    sup = surprise(cur, read_json(desk_path("storage_forecast.json")))
    if sup:
        cur["vs_our_forecast"] = sup
    label, score, reasons = classify(cur, last, sup)
    cur.update({"fetched_utc": iso(now), "signal": label, "score": score, "reasons": reasons,
                "next_release_utc": iso(next_eia_release(now))})
    if not hist or hist[-1].get("week_ending") != cur["week_ending"]:
        hist.append({k: cur.get(k) for k in ("week_ending", "level_bcf", "net_change_bcf",
                                            "five_year_avg_bcf", "vs_5yr_bcf", "vs_5yr_pct")})
    write_json(desk_path("storage.json"), {"latest": cur, "history": hist[-260:]})
    if not quiet:
        report(cur)
    return cur


def report(cur):
    print("STORAGE DESK  (EIA week ending %s)" % cur["week_ending"])
    nc = cur.get("net_change_bcf")
    print("  In storage: %.0f bcf   change: %s" % (
        cur["level_bcf"], ("%+.0f bcf (%s)" % (nc, "injection" if nc > 0 else "withdrawal")) if nc is not None else "n/a"))
    if cur.get("five_year_avg_bcf") is not None:
        print("  vs 5-year average %.0f: %+.0f bcf (%+.1f%%)" % (
            cur["five_year_avg_bcf"], cur["vs_5yr_bcf"], cur["vs_5yr_pct"]))
    if cur.get("year_ago_bcf") is not None:
        print("  vs a year ago %.0f: %+.0f bcf (%+.1f%%)" % (
            cur["year_ago_bcf"], cur["vs_year_ago_bcf"], cur["vs_year_ago_pct"]))
    print("  Signal: %s" % cur["signal"].upper())
    for r in cur["reasons"]:
        print("   - " + r)
    nxt = parse_iso(cur.get("next_release_utc"))
    if nxt:
        print("  Next report: %s  (%s)" % (fmt_local(nxt), fmt_et(nxt)))


def main(argv=None):
    ap = argparse.ArgumentParser(description="EIA weekly natural gas storage")
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run")
    r.add_argument("--offline", help="a saved wngsr.json (testing)")
    r.add_argument("--now", help="pretend the time is this UTC ISO time (testing)")
    sub.add_parser("show")
    nx = sub.add_parser("next")
    nx.add_argument("--now")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "show":
            st = read_json(desk_path("storage.json"))
            if not st:
                raise DeskError("nothing saved yet: run 'storage.py run' first")
            report(st["latest"])
        elif a.cmd == "next":
            now = parse_iso(a.now) or utcnow()
            nxt = next_eia_release(now)
            m = minutes_to_eia(now)
            print("Next EIA storage report: %s  (%s)" % (fmt_local(nxt), fmt_et(nxt)))
            if abs(m) <= 60:
                print("Heads up: the report is %s." % ("in %d min" % m if m >= 0 else "%d min ago" % -m))
            print("Holiday weeks move it: check https://ir.eia.gov/ngs/schedule.html")
        else:
            run(getattr(a, "offline", None), parse_iso(getattr(a, "now", None)))
    except (DeskError, OSError, ValueError) as e:
        print("storage: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
