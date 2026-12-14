#!/usr/bin/env python3
"""Strategy backtest: brain-filtered ICC on every market over the last 30, 90 and 365 days.

For every past day it rebuilds the market's daily call from data that was known that day
(prices up to the day before, FRED with a 2-day lag, EIA stocks 5 days after the week ends,
CFTC positions 3 days after the report date). It then runs the ICC rules on the candles and
takes only the setups on the side of that day's call.

  30 days  : 5-minute candles (free 5-minute history stops at 60 days); trades held up to 24h
  90 / 365 : 1-hour candles; trades held up to 72 hours

Not replayed: forecast weather (the gas desk's model runs and the crop-region outlooks), so natural
gas uses trend + funds here, and grains/softs use trend + funds only.

  python3 history.py run              # writes gas-desk/history.json
  python3 history.py show
"""
import argparse
import bisect
import datetime as dt
import os
import sys
import time

from desk_common import DeskError, desk_path, iso, read_json, utcnow, write_json
import brains as B
import icc
import markets as M
import paper_bot
import dukascopy

PERIODS = [("30d", 30, "5m"), ("90d", 90, "1h"), ("365d", 365, "1h")]
HOLD = {"5m": 288, "1h": 72, "duka5m": 288}
# Dukascopy throttles GitHub's servers to a trickle (429 on almost every request), so it is off unless asked
# for, e.g. DUKA_DAYS=368 when running from a home connection.
DUKA_DAYS = int(os.environ.get("DUKA_DAYS", "0"))
EXTRA_DAILY = ["DX-Y.NYB", "^VIX", "CL=F", "HG=F", "GC=F", "ZC=F"]
FRED_SERIES = ["DFII10", "DGS10", "DGS2", "DGS5", "T10YIE"]
NG_REPLAY = {"drivers": ["trend", "cot"], "cot": ("disagg", "023651", "NAT GAS")}


_KEYS = {}


def _cut(series, last_ok):
    """Entries of a sorted (date, value) list with date <= last_ok."""
    keys = _KEYS.get(id(series))
    if keys is None:
        keys = _KEYS[id(series)] = [d for d, _ in series]
    return series[:bisect.bisect_right(keys, last_ok)]


class HistCtx(object):
    """Same interface as brains.Ctx, but every series stops at what was known on `day`."""

    def __init__(self, data):
        self.data, self.now, self.day = data, None, None

    def at(self, day):
        self.day = day
        self.now = dt.datetime.combine(day, dt.time(6, 0))
        self._known = (day - dt.timedelta(days=1)).isoformat()
        self._fred_known = (day - dt.timedelta(days=2)).isoformat()
        self._eia_known = (day - dt.timedelta(days=6)).isoformat()      # Friday's week, out the next Wednesday
        return self

    def daily(self, symbol):
        s = self.data["daily"].get(symbol)
        if not s:
            raise DeskError("no daily prices for %s" % symbol)
        cut = _cut(s, self._known)
        if len(cut) < 25:
            raise DeskError("not enough daily prices yet")
        return cut

    def fred(self, series):
        s = self.data["fred"].get(series)
        if not s:
            raise DeskError("no FRED %s" % series)
        return _cut(s, self._fred_known)

    def get(self, key, fn):
        if key in ("ecb2y", "boc2y", "ecb5y", "boe5y"):
            s = self.data.get(key)
            if not s:
                raise DeskError("no %s history" % key)
            return _cut(s, self._fred_known)
        if key.startswith("eia:"):
            lv = self.data["eia"].get(key[4:])
            if not lv:
                raise DeskError("no EIA %s history" % key[4:])
            return {w: v for w, v in lv.items() if w <= self._eia_known}
        if key.startswith("crop:"):
            raise DeskError("crop weather outlooks can't be replayed")
        raise DeskError("not available in the backtest: %s" % key)


_COT_DAY = {}


def _cot_known(cot, day):
    """CFTC rows as known on `day` (reports come out 3 days after their date). Same for every market."""
    if day in _COT_DAY:
        return _COT_DAY[day]
    last_ok = (day - dt.timedelta(days=4)).isoformat()                  # Tuesday's report, out on Friday
    out = {}
    for k, rows in cot.items():
        dates = _KEYS.get(id(rows))
        if dates is None:
            dates = _KEYS[id(rows)] = [r["date"] for r in rows]
        out[k] = rows[:bisect.bisect_right(dates, last_ok)]
    _COT_DAY[day] = out
    return out


def fetch_all(codes, now):
    data = {"daily": {}, "fred": {}, "eia": {}, "bars": {}}
    syms = sorted({M.MARKETS[c]["symbol"] for c in codes} | set(EXTRA_DAILY) |
                  {M.FX_USD_IN.get(ccy, "USD%s=X" % ccy) for c in codes for ccy in M.MARKETS[c].get("fx", ())
                   if ccy != "USD"})
    for s in syms:
        try:
            bars, _ = icc.fetch_bars(s, "1d", "2y", None, None, min_bars=60)
            data["daily"][s] = [(icc.from_ts(b[0]).date().isoformat(), b[4]) for b in bars]
        except DeskError as e:
            print("  ! daily %s: %s" % (s, e), flush=True)
        time.sleep(0.2)
    for f in FRED_SERIES:
        try:
            data["fred"][f] = M.fred(f, days=820)
        except DeskError as e:
            print("  ! FRED %s: %s" % (f, e), flush=True)
    for key, fn in (("ecb2y", M.ecb_2y), ("boc2y", M.boc_2y), ("ecb5y", M.ecb_5y)):
        try:
            data[key] = fn(days=820)
        except DeskError as e:
            print("  ! %s: %s" % (key, e), flush=True)
    for kind in M.EIA_SERIES:
        try:
            data["eia"][kind] = M.eia_stocks(kind)
        except DeskError as e:
            print("  ! EIA %s: %s" % (kind, e), flush=True)
    by_report = {}
    for c in codes:
        m = _replay_market(c)
        if "cot" not in m["drivers"]:
            continue
        if "fx" in m:
            for ccy in m["fx"]:
                if ccy in M.FX_COT:
                    by_report.setdefault("tff", set()).add(M.FX_COT[ccy])
        else:
            by_report.setdefault(m["cot"][0], set()).add((m["cot"][1], m["cot"][2]))
    cot = {}
    for rep, wanted in by_report.items():
        wanted = sorted(wanted)
        try:
            got = M.cftc_positions(rep, wanted, now)
            older = M._cftc_year(rep, now.year - 4, wanted)          # a 4th year back for the 3-year index
            for c, rows in got.items():
                extra = [dict(r, net=r["long"] - r["short"]) for r in older.get(c, [])]
                merged = {r["date"]: r for r in extra + rows}
                cot[(rep, c)] = [merged[d] for d in sorted(merged)]
        except (DeskError, OSError) as e:
            print("  ! CFTC %s: %s" % (rep, e), flush=True)
    data["cot"] = cot
    for c in codes:
        sym = M.MARKETS[c]["symbol"]
        for interval, rng in (("5m", "60d"), ("1h", "730d")):
            try:
                data["bars"][(c, interval)] = icc.fetch_bars(sym, interval, rng, None, None, min_bars=200)[0]
            except DeskError as e:
                print("  ! %s %s: %s" % (c, interval, e), flush=True)
            time.sleep(0.2)
    t0 = time.time()
    for c in codes:
        if not DUKA_DAYS or c not in dukascopy.INSTRUMENT:
            continue
        closes = [v for _, v in data["daily"].get(M.MARKETS[c]["symbol"], [])[-60:]]
        ref = sorted(closes)[len(closes) // 2] if closes else None
        try:
            bars = dukascopy.bars_5m(c, DUKA_DAYS, ref, end=(now - dt.timedelta(days=1)).date())
            data["bars"][(c, "duka5m")] = bars
            print("  %s: %d five-minute candles from Dukascopy (%.0fs so far)" % (c, len(bars), time.time() - t0),
                  flush=True)
        except (DeskError, OSError) as e:
            print("  ! Dukascopy %s: %s (falling back to Yahoo)" % (c, e), flush=True)
    return data


def _replay_market(code):
    m = dict(M.MARKETS[code])
    if m.get("brain") == "gas":
        m.update(NG_REPLAY)
    m["drivers"] = [d for d in m.get("drivers", []) if not d.startswith("crop:")]
    return m


def daily_calls(code, data, first_day, last_day):
    """{date: bias} for each day, rebuilt from what was known that day."""
    m = _replay_market(code)
    ctx = HistCtx(data)
    calls, d = {}, first_day
    while d <= last_day:
        if d.weekday() < 5 or code == "BTC":
            res = B.think(code, m, ctx.at(d), _cot_known(data["cot"], d))
            calls[d.isoformat()] = res["bias"]
        d += dt.timedelta(days=1)
    return calls


def _pack(trades):
    """Compact trade rows: [entry_utc_s, side(1/-1), entry, stop, target, exit_utc_s, exit, r, how (stop/target/time)]."""
    g = lambda x: float("%.7g" % x)
    return [[int(t["entry_time"]), 1 if t["side"] == "long" else -1, g(t["entry"]), g(t["stop"]), g(t["target"]),
             int(t["exit_time"]), g(t["exit"]), t["r"], t["how"]] for t in trades]


def backtest(code, data, calls, interval, days, now, keep=None):
    bars = data["bars"].get((code, interval))
    if not bars:
        return None
    p = icc.Params(max_hold=HOLD[interval])
    signals = icc.run_icc(bars, p)[0]
    start = (now - dt.timedelta(days=days) - dt.datetime(1970, 1, 1)).total_seconds()
    filtered, raw = [], []
    for s in signals:
        t = bars[s["bar"]][0]
        if t < start:
            continue
        when = icc.from_ts(t)
        if paper_bot.near_event(code, when):
            continue
        raw.append(dict(s))
        if calls.get(when.date().isoformat()) == s["side"]:
            filtered.append(dict(s))
    tf, tr = icc.simulate(bars, filtered, p), icc.simulate(bars, raw, p)
    if keep is not None:
        keep[interval] = {"strategy": _pack(tf), "raw": _pack(tr)}
    return {"strategy": icc.stats(tf),
            "raw_icc": icc.stats(tr),
            "candles": interval,
            "from": iso(icc.from_ts(max(bars[0][0], start))), "to": iso(icc.from_ts(bars[-1][0]))}


def run(only=None, now=None, quiet=False):
    now = now or utcnow()
    codes = [c for c in M.MARKETS if not only or c == only]
    t0 = time.time()
    print("history: fetching data for %d markets…" % len(codes), flush=True)
    data = fetch_all(codes, now)
    print("history: data in %.0fs" % (time.time() - t0), flush=True)
    first_day = (now - dt.timedelta(days=366)).date()
    out = {}
    for c in codes:
        try:
            calls = daily_calls(c, data, first_day, now.date())
            row = {"name": M.MARKETS[c]["name"], "sector": M.MARKETS[c].get("sector"),
                   "call_days": {b: sum(1 for v in calls.values() if v == b) for b in ("long", "short", "none")}}
            keep = {}
            duka = (c, "duka5m") in data["bars"]
            for label, days, interval in PERIODS:
                if duka:                                  # a full year of 5-minute candles: same as the add-on
                    interval = "duka5m"
                row[label] = backtest(c, data, calls, interval, days, now,
                                      keep if label == "365d" or (label == "30d" and not duka) else None)
            if duka:
                keep["5m"] = keep.pop("duka5m")
            row["long_candles"] = "5m" if duka else "1h"
            row["prices"] = "Dukascopy spot" if duka else "Yahoo futures"
            row["trades"] = keep
            m = M.MARKETS[c]
            if "fx" in m:
                try:
                    ctx = HistCtx(data).at(now.date() + dt.timedelta(days=1))
                    row["usd_per_point_lot"] = round(100000 * B.usd_value(ctx, m["fx"][1]), 4)
                except DeskError:
                    pass
            row["decimals"] = m.get("decimals", 2)
            row["unit"] = m.get("unit")
            row["micro"] = m.get("micro")
            dropped = [d for d in M.MARKETS[c].get("drivers", []) if d.startswith("crop:")]
            if dropped or m.get("brain") == "gas":
                row["replay_note"] = "weather clue can't be replayed, so this test uses trend + funds only"
            out[c] = row
            if not quiet:
                s = row["365d"]["strategy"] if row.get("365d") else {}
                print("  %-7s 365d %s" % (c, s), flush=True)
        except Exception as e:  # one bad market must not stop the rest
            out[c] = {"name": M.MARKETS[c]["name"], "error": str(e)[:200]}
            print("  ! %s: %s" % (c, e), flush=True)
    write_json(desk_path("history.json"), {"run_utc": iso(now), "periods": [p[0] for p in PERIODS],
                                            "notes": {"30d": "5-minute candles, held up to 24h",
                                                      "90d": "1-hour candles, held up to 72h",
                                                      "365d": "1-hour candles, held up to 72h",
                                                      "not_replayed": "forecast weather (gas model runs, crop outlooks)"},
                                            "markets": out})
    print("history: done in %.0fs" % (time.time() - t0), flush=True)
    return out


def show():
    h = read_json(desk_path("history.json"))
    if not h:
        raise DeskError("no history.json yet")
    for c, r in sorted(h["markets"].items()):
        if r.get("error"):
            print("%-7s error: %s" % (c, r["error"]))
            continue
        bits = []
        for p in h["periods"]:
            s = (r.get(p) or {}).get("strategy") or {}
            bits.append("%s %3d tr %5s%% %+6.2fR" % (p, s.get("trades", 0), s.get("win_rate", "-"), s.get("total_r", 0) or 0))
        print("%-7s %s" % (c, " | ".join(bits)))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["run", "show"])
    ap.add_argument("--market")
    a = ap.parse_args(argv)
    try:
        run(a.market) if a.cmd == "run" else show()
    except DeskError as e:
        print("history: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
