#!/usr/bin/env python3
"""Market brains: a daily call (long / short / stand down) for every futures market and
forex pair the desk watches (natural gas keeps its own, richer brain in brief.py).
Each market reads the clues that actually move it:

  Energy      EIA weekly stocks vs normal (crude, gasoline or diesel), trend, funds
  Metals      real interest rates, the US dollar (copper: risk mood), trend, funds
  Grains      rain and heat in the regions growing the crop right now, trend, funds
  Softs       rain/frost in the coffee, cane, cocoa or cotton regions in season, trend, funds
  Livestock   feed (corn) cost for cattle and hogs, trend, funds
  Indices     fear gauge (VIX), the US 10-year yield, trend, funds
  Bonds       expected Fed path (2-year yield), inflation expectations, flight to safety, trend, funds
  Bitcoin     risk mood, the dollar, trend, funds
  Forex       2-year rate gap (where free data exists: USD, EUR, CAD), risk mood (safe-haven vs
              risk currencies), commodity links (CAD/NGN-oil, AUD-copper, ZAR-gold), trend, funds

Every clue scores +1 (pushes the price up), -1 (down) or 0. A total of +2 or more means
"long setups only", -2 or less "short setups only", anything else "stand down".
Fund positioning works as in the gas desk: very crowded funds add fuel when the data
turns against them. These are simple, public rules: the paper robot for each market
measures whether they add an edge.

  python3 brains.py run                 # every market
  python3 brains.py run --market GC     # one market
  python3 brains.py show

Data: Yahoo Finance (prices, dollar index, VIX), FRED (US yields, inflation expectations),
ECB and Bank of Canada (2-year yields), EIA (petroleum stocks), CFTC (positioning),
Open-Meteo (crop weather). All free.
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
        return 1, "real interest rates fell %.0f bp in 2 weeks: metals that pay no interest look better" % -ch
    if ch >= 10:
        return -1, "real interest rates rose %.0f bp in 2 weeks: a headwind for precious metals" % ch
    return 0, "real interest rates steady (%+.0f bp in 2 weeks, now %.2f%%)" % (ch, s[-1][1])


def d_dollar(m, ctx):
    s = ctx.daily("DX-Y.NYB")
    ch = 100.0 * (s[-1][1] / _back(s, 10) - 1)
    what = m["name"].lower()
    if ch <= -1.0:
        return 1, "US dollar down %.1f%% in 2 weeks: supportive for %s" % (-ch, what)
    if ch >= 1.0:
        return -1, "US dollar up %.1f%% in 2 weeks: a headwind for %s" % (ch, what)
    return 0, "US dollar steady (%+.1f%% in 2 weeks)" % ch


def _y2(ctx, ccy, years=2):
    src = (M.FX_2Y if years == 2 else M.FX_5Y)[ccy]
    if src.startswith("fred:"):
        return ctx.fred(src[5:])
    if src == "ecb":
        return ctx.get("ecb2y", M.ecb_2y)
    if src == "ecb5":
        return ctx.get("ecb5y", M.ecb_5y)
    if src == "boe":
        return ctx.get("boe5y", M.boe_5y)
    return ctx.get("boc2y", M.boc_2y)


def d_rate_gap(m, ctx):
    base, quote = m.get("fx", ("EUR", "USD"))
    years = 2 if base in M.FX_2Y and quote in M.FX_2Y else 5
    b, q = dict(_y2(ctx, base, years)), dict(_y2(ctx, quote, years))
    days = sorted(set(b) & set(q))
    if len(days) < 25:
        raise DeskError("not enough overlapping %s/%s yield days" % (base, quote))
    gap_now = b[days[-1]] - q[days[-1]]
    ch = (gap_now - (b[days[-21]] - q[days[-21]])) * 100
    if ch >= 15:
        return 1, "%s %d-year rates rose %.0f bp vs %s in a month: favours the %s" % (base, years, ch, quote, base)
    if ch <= -15:
        return -1, "%s %d-year rates fell %.0f bp vs %s in a month: favours the %s" % (base, years, -ch, quote, quote)
    return 0, "%s-vs-%s %d-year rate gap about steady (%+.0f bp in a month, now %+.2f pts)" % (base, quote, years, ch, gap_now)


def _mood(ctx):
    """+1 risk-off (fear rising), -1 risk-on (calm and easing), 0 in between."""
    s = ctx.daily("^VIX")
    last, ch = s[-1][1], 100.0 * (s[-1][1] / _back(s, 5) - 1)
    if last >= 25 or ch >= 25:
        return 1, last, ch
    if last <= 17 and ch <= 0:
        return -1, last, ch
    return 0, last, ch


def d_vix(m, ctx):
    mood, last, ch = _mood(ctx)
    if mood > 0:
        return -1, "fear gauge (VIX) at %.1f, %+.0f%% in a week: risk-off" % (last, ch)
    if mood < 0:
        return 1, "fear gauge (VIX) calm at %.1f and easing: risk-on" % last
    return 0, "fear gauge (VIX) at %.1f (%+.0f%% in a week)" % (last, ch)


def d_haven(m, ctx):
    mood, last, ch = _mood(ctx)
    if mood > 0:
        return 1, "fear gauge (VIX) at %.1f, %+.0f%% in a week: money runs to Treasuries" % (last, ch)
    return 0, "fear gauge (VIX) at %.1f: no rush into safe bonds" % last


def d_yields(m, ctx):
    s = ctx.fred("DGS10")
    ch = (s[-1][1] - _back(s, 10)) * 100
    if ch >= 15:
        return -1, "US 10-year yield up %.0f bp in 2 weeks: pressure on stock prices" % ch
    if ch <= -15:
        return 1, "US 10-year yield down %.0f bp in 2 weeks: relief for stocks" % -ch
    return 0, "US 10-year yield steady (%+.0f bp in 2 weeks, now %.2f%%)" % (ch, s[-1][1])


def d_fed_path(m, ctx):
    s = ctx.fred("DGS2")
    ch = (s[-1][1] - _back(s, 10)) * 100
    if ch <= -15:
        return 1, "2-year yield down %.0f bp in 2 weeks: markets expect lower Fed rates" % -ch
    if ch >= 15:
        return -1, "2-year yield up %.0f bp in 2 weeks: markets expect higher Fed rates" % ch
    return 0, "2-year yield steady (%+.0f bp in 2 weeks, now %.2f%%)" % (ch, s[-1][1])


def d_inflation(m, ctx):
    s = ctx.fred("T10YIE")
    ch = (s[-1][1] - _back(s, 10)) * 100
    if ch >= 10:
        return -1, "expected inflation up %.0f bp in 2 weeks: bad for bond prices" % ch
    if ch <= -10:
        return 1, "expected inflation down %.0f bp in 2 weeks: good for bond prices" % -ch
    return 0, "expected inflation steady (%+.0f bp in 2 weeks, now %.2f%%)" % (ch, s[-1][1])


def _pct20(ctx, symbol):
    s = ctx.daily(symbol)
    return 100.0 * (s[-1][1] / _back(s, 20) - 1)


def d_feed(m, ctx):
    ch = _pct20(ctx, "ZC=F")
    if ch >= 5:
        return -1, "corn (feed) up %.1f%% in a month: squeezes feeding margins" % ch
    if ch <= -5:
        return 1, "corn (feed) down %.1f%% in a month: cheaper to feed animals" % -ch
    return 0, "corn (feed) steady (%+.1f%% in a month)" % ch


def d_fx_risk(m, ctx):
    base, quote = m["fx"]
    tilt = M.FX_HAVEN.get(base, 0) - M.FX_HAVEN.get(quote, 0)      # >0: base is the safer currency
    mood, last, ch = _mood(ctx)
    safe = base if tilt > 0 else quote
    if mood == 0:
        return 0, "risk mood neutral (VIX %.1f): no pull toward or away from the %s" % (last, safe)
    s = 1 if tilt * mood > 0 else -1
    if mood > 0:
        return s, "fear rising (VIX %.1f, %+.0f%% in a week): money runs to the %s" % (last, ch, safe)
    return s, "calm markets (VIX %.1f and easing): money leaves the %s for higher-yielding currencies" % (last, safe)


def d_fx_commodity(m, ctx):
    base, quote = m["fx"]
    score, parts = 0, []
    for ccy, sign in ((base, 1), (quote, -1)):
        if ccy not in M.FX_COMMODITY:
            continue
        sym, what = M.FX_COMMODITY[ccy]
        ch = _pct20(ctx, sym)
        eff = 1 if ch >= 5 else -1 if ch <= -5 else 0
        score += sign * eff
        parts.append("%s %+.1f%% in a month (%s)" % (what, ch, "helps the %s" % ccy if eff > 0 else
                                                       "hurts the %s" % ccy if eff < 0 else "no big move"))
    return max(-1, min(1, score)), "; ".join(parts)


STOCK_KIND = {"crude": ("US crude stocks", 2000), "gasoline": ("US gasoline stocks", 1500),
              "distillate": ("US diesel/heating oil stocks", 1500)}


def d_stocks(m, ctx, kind):
    import datetime as dt
    lv = ctx.get("eia:" + kind, lambda: M.eia_stocks(kind))
    label, big = STOCK_KIND[kind]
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
        raise DeskError("not enough %s history" % kind)
    pct = 100.0 * (lv[w] / (sum(lv_avg) / len(lv_avg)) - 1)
    surprise = (lv[w] - lv[prev]) - sum(ch_avg) / len(ch_avg)       # thousand barrels
    score, parts = 0, []
    if surprise <= -big:
        score += 1
        parts.append("fell %.1fM barrels more than usual for the week" % (-surprise / 1000))
    elif surprise >= big:
        score -= 1
        parts.append("rose %.1fM barrels more than usual for the week" % (surprise / 1000))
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
    return max(-2, min(2, score)), "%s (week to %s): %s" % (label, w, "; ".join(parts))


def d_crop(m, ctx, crop):
    month = ctx.now.month
    regions = [r for r in M.CROP_REGIONS if crop in r[2]]
    active = [r for r in regions if month in r[3] or month in r[4]]
    if not active:
        return 0, "no big %s region is in its weather-sensitive months right now" % crop
    score, parts = 0, []
    for r in active:
        o = ctx.get("crop:" + r[0], lambda r=r: M.crop_region_outlook(r, ctx.now))
        south = r[1][0][0] < 0
        summer = (month in (12, 1, 2)) if south else (month in (6, 7, 8))
        bit = "%s next 2 weeks: rain %s%% of normal, %+.1f C" % (
            r[0], "?" if o["rain_pct"] is None else "%.0f" % o["rain_pct"], o["temp_gap_c"])
        if month in r[3]:
            if o["rain_pct"] is not None and o["rain_pct"] <= 60:
                score += 1
                bit += " (dry: crop stress)"
            elif o["rain_pct"] is not None and o["rain_pct"] >= 150:
                score -= 1
                bit += " (wet: good for crops)"
            if summer and o["temp_gap_c"] >= 2.5:
                score += 1
                bit += " (heat stress)"
        if month in r[4] and o["temp_gap_c"] <= -2.5:
            score += 1
            bit += " (unusually cold: frost risk)"
        parts.append(bit)
    return max(-2, min(2, score)), "; ".join(parts)


DRIVERS = {"trend": d_trend, "real_yield": d_real_yield, "dollar": d_dollar, "rate_gap": d_rate_gap,
           "vix": d_vix, "yields": d_yields, "fed_path": d_fed_path, "inflation": d_inflation, "haven": d_haven,
           "feed": d_feed, "fx_risk": d_fx_risk, "fx_commodity": d_fx_commodity}
LABELS = {"trend": "Trend", "real_yield": "Real rates", "dollar": "Dollar", "rate_gap": "Rate gap", "vix": "Fear",
          "yields": "Yields", "stocks": "Stocks", "cot": "Funds", "crop": "Weather", "fed_path": "Fed path",
          "inflation": "Inflation", "haven": "Safe haven", "feed": "Feed cost", "fx_risk": "Risk mood",
          "fx_commodity": "Commodities"}


def crowding(rows):
    if len(rows) < 10:
        raise DeskError("not enough CFTC weeks")
    window = [r["net"] for r in rows[-LOOKBACK:]]
    lo, hi = min(window), max(window)
    idx = 50.0 if hi == lo else 100.0 * (rows[-1]["net"] - lo) / (hi - lo)
    return {"index": round(idx, 1), "net": rows[-1]["net"], "change": rows[-1]["net"] - rows[-2]["net"],
            "date": rows[-1]["date"], "weeks": len(window)}


def fx_crowding(m, cot):
    """Pair crowding from the two currencies' CFTC futures (each priced in dollars).
    Funds long the base currency or short the quote currency = long the pair."""
    base, quote = m["fx"]
    idx, bits, date = {}, [], None
    for ccy in (base, quote):
        if ccy in M.FX_COT:
            rows = cot.get(("tff", M.FX_COT[ccy][0])) or []
            cr = crowding(rows)
            idx[ccy] = cr["index"]
            date = cr["date"]
            bits.append("%s %.0f/100" % (ccy, cr["index"]))
    if base in idx and quote in idx:
        pair = 50.0 + (idx[base] - idx[quote]) / 2.0
    elif base in idx:
        pair = idx[base]
    elif quote in idx:
        pair = 100.0 - idx[quote]
    else:
        raise DeskError("no currency futures for this pair")
    return {"index": round(pair, 1), "date": date, "detail": "currency futures: " + ", ".join(bits)}


def _funds(m, cot, score):
    if "fx" in m:
        cr = fx_crowding(m, cot)
        who, extra = "funds", " (%s)" % cr["detail"]
    else:
        cr = crowding(cot.get((m["cot"][0], m["cot"][1])) or [])
        who = M.CFTC_SIDE[m["cot"][0]][2]
        extra = " (net %+.0f contracts)" % cr["net"]
    crowd = "crowded long" if cr["index"] >= CROWD_HIGH else "crowded short" if cr["index"] <= CROWD_LOW \
        else "not extreme"
    text = "%s %s vs their last 3 years, index %.0f/100%s as of %s" % (who, crowd, cr["index"], extra, cr["date"])
    s, warn = 0, None
    if crowd == "crowded short" and score > 0:
        s, text = 1, text + ": bullish clues + crowded shorts = squeeze fuel"
    elif crowd == "crowded long" and score < 0:
        s, text = -1, text + ": bearish clues + crowded longs = selling fuel"
    elif crowd == "crowded long" and score > 0:
        warn = "Funds already crowded long: take profits quicker, size smaller"
    elif crowd == "crowded short" and score < 0:
        warn = "Funds already crowded short: take profits quicker, size smaller"
    return s, text, warn, cr["index"]


def think(code, m, ctx, cot):
    drivers, score, warnings = [], 0, []
    for d in m["drivers"]:
        if d == "cot":
            continue
        key = d.split(":", 1)[0]
        try:
            if key == "crop":
                s, text = d_crop(m, ctx, d.split(":", 1)[1])
            elif key == "stocks":
                s, text = d_stocks(m, ctx, d.split(":", 1)[1])
            else:
                s, text = DRIVERS[d](m, ctx)
            drivers.append({"name": LABELS[key], "score": s, "text": text})
            score += s
        except (DeskError, KeyError, ValueError, IndexError, ZeroDivisionError) as e:
            drivers.append({"name": LABELS.get(key, key), "score": 0, "text": "no data (%s)" % str(e)[:90],
                            "error": True})
    if "cot" in m["drivers"]:
        try:
            s, text, warn, idx = _funds(m, cot, score)
            score += s
            drivers.append({"name": "Funds", "score": s, "text": text, "cot_index": idx})
            if warn:
                warnings.append(warn)
        except DeskError as e:
            drivers.append({"name": "Funds", "score": 0, "text": "no data (%s)" % e, "error": True})
    if "eia_pet" in m.get("events", []):
        et = to_et(ctx.now)
        if et.weekday() == 2 and 9 * 60 + 30 <= et.hour * 60 + et.minute <= 11 * 60:
            warnings.append("EIA petroleum report Wednesday 10:30 New York: no new trades 30 min either side")
    bias = "long" if score >= THRESHOLD else "short" if score <= -THRESHOLD else "none"
    ok = sum(1 for d in drivers if not d.get("error"))
    if ok < 2:
        bias = "none"
        warnings.append("Too few clues loaded to make a call")
    out = {"name": m["name"], "symbol": m["symbol"], "sector": m.get("sector"), "bias": bias, "score": score,
           "drivers": drivers, "warnings": warnings, "micro": m.get("micro"), "unit": m.get("unit"),
           "decimals": m.get("decimals", 2), "clues": len(m["drivers"])}
    if "fx" in m:
        try:
            out["usd_per_point"] = round(1000.0 * usd_value(ctx, m["fx"][1]), 4)
        except DeskError as e:
            warnings.append("dollar sizing unavailable: %s" % str(e)[:80])
    return out


def usd_value(ctx, ccy):
    """Dollars per one unit of a currency, from today's rate."""
    if ccy == "USD":
        return 1.0
    if ccy in M.FX_USD_IN:
        return ctx.daily(M.FX_USD_IN[ccy])[-1][1]
    return 1.0 / ctx.daily("USD%s=X" % ccy)[-1][1]


def run(only=None, now=None, quiet=False):
    now = now or utcnow()
    ctx = Ctx(now)
    todo = [(c, m) for c, m in M.MARKETS.items() if m.get("brain") != "gas" and (not only or c == only)]
    if not todo:
        raise DeskError("unknown market %r (choose from %s)" % (only, ", ".join(c for c in M.MARKETS if c != "NG")))
    by_report = {}
    for c, m in todo:
        if "cot" not in m["drivers"]:
            continue
        if "fx" in m:
            for ccy in m["fx"]:
                if ccy in M.FX_COT:
                    by_report.setdefault("tff", set()).add(M.FX_COT[ccy])
        else:
            by_report.setdefault(m["cot"][0], set()).add((m["cot"][1], m["cot"][2]))
    cot = {}
    for rep, codes in by_report.items():
        try:
            cot.update({(rep, k): v for k, v in M.cftc_positions(rep, sorted(codes), now).items()})
        except (DeskError, OSError) as e:
            print("  ! CFTC %s: %s" % (rep, e), file=sys.stderr)
    state = read_json(desk_path("brains.json"), {}) or {}
    out = state.get("markets", {})
    for c, m in todo:
        res = think(c, m, ctx, cot)
        res["updated_utc"] = iso(now)
        out[c] = res
        hpath = desk_path(M.state_file(c, "bias_history"))
        hist = read_json(hpath, []) or []
        if not hist or hist[-1].get("bias") != res["bias"] or hist[-1].get("score") != res["score"] or \
                (hours_since(hist[-1].get("generated_utc"), now) or 0) >= 1:
            hist.append({"generated_utc": iso(now), "bias": res["bias"], "score": res["score"]})
        write_json(hpath, hist[-3000:])
    out = {k: v for k, v in out.items() if k in M.MARKETS}
    write_json(desk_path("brains.json"), {"updated_utc": iso(now), "markets": out})
    if not quiet:
        report(out, [c for c, _ in todo])
    return out


def report(out, codes=None):
    word = {"long": "LONG ONLY", "short": "SHORT ONLY", "none": "STAND DOWN"}
    for c in codes or out:
        r = out[c]
        print("%-7s %-20s %-11s score %+d" % (c, r["name"], word[r["bias"]], r["score"]))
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
