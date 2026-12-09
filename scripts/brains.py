#!/usr/bin/env python3
"""Market brains: a daily call (long / short / stand down) for gold, EUR/USD, Nasdaq,
crude oil, corn, soybeans and wheat, each from the clues that actually move it.

  Gold      real interest rates (10-year TIPS yield), the US dollar, trend, fund positioning
  EUR/USD   the gap between US and euro-area 2-year rates, trend, fund positioning
  Nasdaq    fear gauge (VIX), the US 10-year yield, trend, fund positioning
  Crude oil US crude stocks vs normal (EIA weekly), trend, fund positioning
  Grains    rain and heat in the regions growing the crop right now, trend, fund positioning

Every clue scores +1 (pushes the price up), -1 (down) or 0. A total of +2 or more means
"long setups only", -2 or less "short setups only", anything else "stand down".
Fund positioning works as in the gas desk: very crowded funds add fuel when the data
turns against them. These are simple, public rules: the paper robot for each market
measures whether they add an edge. Natural gas keeps its own brain (brief.py).

  python3 brains.py run                 # every market
  python3 brains.py run --market GC     # one market
  python3 brains.py show

Data: Yahoo Finance (prices, dollar index, VIX), FRED (US yields), ECB (euro yields),
EIA (crude stocks), CFTC (positioning), Open-Meteo (crop weather). All free.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import markets as M  # noqa: E402
from desk_common import (DeskError, desk_path, hours_since, iso, parse_iso, read_json, to_et, utcnow,  # noqa: E402
                         write_json)

THRESHOLD = 2
CROWD_HIGH, CROWD_LOW, LOOKBACK = 85.0, 15.0, 156


class Ctx(object):
    """Fetch each shared series once per run."""
    def __init__(self, now):
        self.now, self._c = now, {}

    def get(self, key, fn):
        if key not in self._c:
            try:
                self._c[key] = ("ok", fn())
            except Exception as e:  # remember the failure, don't retry it for every market
                self._c[key] = ("err", e)
        st, val = self._c[key]
        if st == "err":
            raise DeskError(str(val)[:160])
        return val

    def daily(self, symbol):
        return self.get("d:" + symbol, lambda: M.daily_closes(symbol)[0])

    def fred(self, series):
        return self.get("f:" + series, lambda: M.fred(series))


def _back(series, n):
    return series[-1 - n][1] if len(series) > n else series[0][1]


# ─── Drivers: each returns (score, text) ─────────────────────────────────────────
def d_trend(m, ctx):
    c = [x[1] for x in ctx.daily(m["symbol"])]
    if len(c) < 60:
        raise DeskError("not enough daily prices")
    sma, sma_before = sum(c[-50:]) / 50.0, sum(c[-60:-10]) / 50.0
    gap = 100.0 * (c[-1] / sma - 1)
    if c[-1] > sma and sma > sma_before:
        return 1, "uptrend: price %.1f%% above its 50-day average, which is rising" % gap
    if c[-1] < sma and sma < sma_before:
        return -1, "downtrend: price %.1f%% below its 50-day average, which is falling" % -gap
    return 0, "no clear trend (price %+.1f%% vs its 50-day average)" % gap


def d_real_yield(m, ctx):
    s = ctx.fred("DFII10")
    ch = (s[-1][1] - _back(s, 10)) * 100
    if ch <= -10:
        return 1, "real interest rates fell %.0f bp in 2 weeks: gold pays more by comparison" % -ch
    if ch >= 10:
        return -1, "real interest rates rose %.0f bp in 2 weeks: a headwind for gold" % ch
    return 0, "real interest rates steady (%+.0f bp in 2 weeks, now %.2f%%)" % (ch, s[-1][1])


def d_dollar(m, ctx):
    s = ctx.daily("DX-Y.NYB")
    ch = 100.0 * (s[-1][1] / _back(s, 10) - 1)
    if ch <= -1.0:
        return 1, "US dollar down %.1f%% in 2 weeks: supportive for gold" % -ch
    if ch >= 1.0:
        return -1, "US dollar up %.1f%% in 2 weeks: a headwind for gold" % ch
    return 0, "US dollar steady (%+.1f%% in 2 weeks)" % ch


def d_rate_gap(m, ctx):
    us = dict(ctx.fred("DGS2"))
    eu = dict(ctx.get("ecb2y", M.ecb_2y))
    days = sorted(set(us) & set(eu))
    if len(days) < 25:
        raise DeskError("not enough overlapping US/euro yield days")
    gap_now = us[days[-1]] - eu[days[-1]]
    gap_then = us[days[-21]] - eu[days[-21]]
    ch = (gap_now - gap_then) * 100
    if ch <= -15:
        return 1, "US-vs-euro 2-year rate gap narrowed %.0f bp in a month: favours the euro" % -ch
    if ch >= 15:
        return -1, "US-vs-euro 2-year rate gap widened %.0f bp in a month: favours the dollar" % ch
    return 0, "US-vs-euro rate gap about steady (%+.0f bp in a month, now %.2f pts)" % (ch, gap_now)


def d_vix(m, ctx):
    s = ctx.daily("^VIX")
    last, ch = s[-1][1], 100.0 * (s[-1][1] / _back(s, 5) - 1)
    if last >= 25 or ch >= 25:
        return -1, "fear gauge (VIX) at %.1f, %+.0f%% in a week: risk-off" % (last, ch)
    if last <= 17 and ch <= 0:
        return 1, "fear gauge (VIX) calm at %.1f and easing: risk-on" % last
    return 0, "fear gauge (VIX) at %.1f (%+.0f%% in a week)" % (last, ch)


def d_yields(m, ctx):
    s = ctx.fred("DGS10")
    ch = (s[-1][1] - _back(s, 10)) * 100
    if ch >= 15:
        return -1, "US 10-year yield up %.0f bp in 2 weeks: pressure on tech valuations" % ch
    if ch <= -15:
        return 1, "US 10-year yield down %.0f bp in 2 weeks: relief for tech" % -ch
    return 0, "US 10-year yield steady (%+.0f bp in 2 weeks, now %.2f%%)" % (ch, s[-1][1])


def d_crude_stocks(m, ctx):
    import datetime as dt
    lv = ctx.get("crude", M.crude_stocks)
    weeks = sorted(lv)
    w = weeks[-1]
    wd = dt.date.fromisoformat(w)

    def near(target):
        best = min(weeks, key=lambda x: abs((dt.date.fromisoformat(x) - target).days))
        return best if abs((dt.date.fromisoformat(best) - target).days) <= 4 else None
    lv_avg, ch_avg = [], []
    for k in range(1, 6):
        d0 = near(wd - dt.timedelta(days=364 * k))
        d1 = near(wd - dt.timedelta(days=364 * k + 7))
        if d0:
            lv_avg.append(lv[d0])
        if d0 and d1:
            ch_avg.append(lv[d0] - lv[d1])
    prev = near(wd - dt.timedelta(days=7))
    if not lv_avg or not ch_avg or not prev:
        raise DeskError("not enough crude stock history")
    pct = 100.0 * (lv[w] / (sum(lv_avg) / len(lv_avg)) - 1)
    surprise = (lv[w] - lv[prev]) - sum(ch_avg) / len(ch_avg)       # thousand barrels
    score, parts = 0, []
    if surprise <= -2000:
        score += 1
        parts.append("stocks fell %.1fM barrels more than usual for the week" % (-surprise / 1000))
    elif surprise >= 2000:
        score -= 1
        parts.append("stocks rose %.1fM barrels more than usual for the week" % (surprise / 1000))
    else:
        parts.append("weekly change about normal (%+.1fM bbl vs usual)" % (surprise / 1000))
    if pct <= -3:
        score += 1
        parts.append("%.1f%% below the 5-year average" % -pct)
    elif pct >= 3:
        score -= 1
        parts.append("%.1f%% above the 5-year average" % pct)
    else:
        parts.append("near the 5-year average (%+.1f%%)" % pct)
    return max(-2, min(2, score)), "US crude stocks (week to %s): %s" % (w, "; ".join(parts))


def d_crop(m, ctx, crop):
    month = ctx.now.month
    active = [r for r in M.CROP_REGIONS if crop in r[2] and month in r[3]]
    if not active:
        return 0, "no big %s region is in its weather-sensitive months right now" % crop
    score, parts = 0, []
    for r in active:
        o = ctx.get("crop:" + r[0], lambda r=r: M.crop_region_outlook(r, ctx.now))
        south = r[1][0][0] < 0
        summer = (month in (12, 1, 2)) if south else (month in (6, 7, 8))
        bit = "%s next 2 weeks: rain %s%% of normal, %+.1f C" % (
            r[0], "?" if o["rain_pct"] is None else "%.0f" % o["rain_pct"], o["temp_gap_c"])
        if o["rain_pct"] is not None and o["rain_pct"] <= 60:
            score += 1
            bit += " (dry: crop stress)"
        elif o["rain_pct"] is not None and o["rain_pct"] >= 150:
            score -= 1
            bit += " (wet: good for crops)"
        if summer and o["temp_gap_c"] >= 2.5:
            score += 1
            bit += " (heat stress)"
        parts.append(bit)
    return max(-2, min(2, score)), "; ".join(parts)


DRIVERS = {"trend": d_trend, "real_yield": d_real_yield, "dollar": d_dollar, "rate_gap": d_rate_gap,
           "vix": d_vix, "yields": d_yields, "crude_stocks": d_crude_stocks}
LABELS = {"trend": "Trend", "real_yield": "Real rates", "dollar": "Dollar", "rate_gap": "Rate gap", "vix": "Fear",
          "yields": "Yields", "crude_stocks": "Stocks", "cot": "Funds", "crop": "Crop weather"}


def crowding(rows):
    if len(rows) < 10:
        raise DeskError("not enough CFTC weeks")
    window = [r["net"] for r in rows[-LOOKBACK:]]
    lo, hi = min(window), max(window)
    idx = 50.0 if hi == lo else 100.0 * (rows[-1]["net"] - lo) / (hi - lo)
    return {"index": round(idx, 1), "net": rows[-1]["net"], "change": rows[-1]["net"] - rows[-2]["net"],
            "date": rows[-1]["date"], "weeks": len(window)}


def think(code, m, ctx, cot_rows):
    drivers, score, warnings = [], 0, []
    for d in m["drivers"]:
        if d == "cot":
            continue
        key = "crop" if d.startswith("crop:") else d
        try:
            s, text = d_crop(m, ctx, d.split(":", 1)[1]) if key == "crop" else DRIVERS[d](m, ctx)
            drivers.append({"name": LABELS[key], "score": s, "text": text})
            score += s
        except (DeskError, KeyError, ValueError, IndexError, ZeroDivisionError) as e:
            drivers.append({"name": LABELS.get(key, key), "score": 0, "text": "no data (%s)" % str(e)[:90],
                            "error": True})
    if "cot" in m["drivers"]:
        try:
            cr = crowding(cot_rows)
            who = M.CFTC_SIDE[m["cot"][0]][2]
            crowd = "crowded long" if cr["index"] >= CROWD_HIGH else "crowded short" if cr["index"] <= CROWD_LOW \
                else "not extreme"
            text = "%s %s (index %.0f/100, net %+.0f contracts as of %s)" % (who, crowd, cr["index"], cr["net"],
                                                                               cr["date"])
            s = 0
            if crowd == "crowded short" and score > 0:
                s, text = 1, text + ": bullish data + crowded shorts = squeeze fuel"
            elif crowd == "crowded long" and score < 0:
                s, text = -1, text + ": bearish data + crowded longs = selling fuel"
            elif crowd == "crowded long" and score > 0:
                warnings.append("Funds already crowded long: take profits quicker, size smaller")
            elif crowd == "crowded short" and score < 0:
                warnings.append("Funds already crowded short: take profits quicker, size smaller")
            score += s
            drivers.append({"name": "Funds", "score": s, "text": text, "cot_index": cr["index"]})
        except DeskError as e:
            drivers.append({"name": "Funds", "score": 0, "text": "no data (%s)" % e, "error": True})
    if code == "CL":
        et = to_et(ctx.now)
        if et.weekday() == 2 and 9 * 60 + 30 <= et.hour * 60 + et.minute <= 11 * 60:
            warnings.append("EIA petroleum report Wednesday 10:30 New York: no new trades 30 min either side")
    bias = "long" if score >= THRESHOLD else "short" if score <= -THRESHOLD else "none"
    ok = sum(1 for d in drivers if not d.get("error"))
    if ok < 2:
        bias = "none"
        warnings.append("Too few clues loaded to make a call")
    return {"name": m["name"], "symbol": m["symbol"], "bias": bias, "score": score, "drivers": drivers,
            "warnings": warnings, "micro": m.get("micro"), "unit": m.get("unit"), "decimals": m.get("decimals", 2)}


def run(only=None, now=None, quiet=False):
    now = now or utcnow()
    ctx = Ctx(now)
    todo = [(c, m) for c, m in M.MARKETS.items() if m.get("brain") != "gas" and (not only or c == only)]
    if not todo:
        raise DeskError("unknown market %r (choose from %s)" % (only, ", ".join(c for c in M.MARKETS if c != "NG")))
    by_report = {}
    for c, m in todo:
        if "cot" in m:
            by_report.setdefault(m["cot"][0], []).append((m["cot"][1], m["cot"][2]))
    cot = {}
    for rep, codes in by_report.items():
        try:
            cot.update({(rep, k): v for k, v in M.cftc_positions(rep, codes, now).items()})
        except (DeskError, OSError) as e:
            print("  ! CFTC %s: %s" % (rep, e), file=sys.stderr)
    state = read_json(desk_path("brains.json"), {}) or {}
    out = state.get("markets", {})
    for c, m in todo:
        res = think(c, m, ctx, cot.get((m["cot"][0], m["cot"][1]), []) if "cot" in m else [])
        res["updated_utc"] = iso(now)
        out[c] = res
        hpath = desk_path(M.state_file(c, "bias_history"))
        hist = read_json(hpath, []) or []
        if not hist or hist[-1].get("bias") != res["bias"] or hist[-1].get("score") != res["score"] or \
                (hours_since(hist[-1].get("generated_utc"), now) or 0) >= 1:
            hist.append({"generated_utc": iso(now), "bias": res["bias"], "score": res["score"]})
        write_json(hpath, hist[-3000:])
    write_json(desk_path("brains.json"), {"updated_utc": iso(now), "markets": out})
    if not quiet:
        report(out, [c for c, _ in todo])
    return out


def report(out, codes=None):
    word = {"long": "LONG ONLY", "short": "SHORT ONLY", "none": "STAND DOWN"}
    for c in codes or out:
        r = out[c]
        print("%-7s %-16s %-11s score %+d" % (c, r["name"], word[r["bias"]], r["score"]))
        for d in r["drivers"]:
            print("          %s %-12s %s" % ("+" if d["score"] > 0 else "-" if d["score"] < 0 else " ", d["name"], d["text"]))
        for w in r["warnings"]:
            print("          ! " + w)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Market brains")
    ap.add_argument("cmd", nargs="?", default="run", choices=["run", "show"])
    ap.add_argument("--market", help="one of: " + ", ".join(c for c in M.MARKETS if c != "NG"))
    ap.add_argument("--now")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "show":
            st = read_json(desk_path("brains.json"))
            if not st:
                raise DeskError("no calls yet: run 'brains.py run'")
            report(st["markets"])
        else:
            run(a.market.upper() if a.market else None, parse_iso(a.now))
    except (DeskError, OSError, ValueError) as e:
        print("brains: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
