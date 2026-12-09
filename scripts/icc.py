#!/usr/bin/env python3
"""ICC on natural gas futures: Indication, Correction, Continuation.

The same rules as the ICC Pine Script (method popularised by Trades by Sci):
  1. INDICATION   - a candle CLOSES through a key swing low (bearish) or high (bullish).
  2. CORRECTION   - price pulls back to the broken level (or a Fib of the move). No trade.
  3. CONTINUATION - a candle CLOSES through the latest small swing inside the pullback.
     Entry there, stop beyond the correction's extreme, target = reward:risk.

  python3 icc.py check                    # where the setups are now; writes a plan if one just fired
  python3 icc.py backtest                 # how the rules did on the last 60 days
  python3 icc.py replay                   # 10,000 simulated paths for the current plan
  python3 icc.py replay --side long --entry 4.25 --stop 4.18 --target 4.39

Prices: Yahoo Finance's free chart data for NG=F (front-month NYMEX natural gas;
MNG micro futures track the same price). Unofficial: it can lag or change, so
check prices against your broker before acting.

The replay ("time machine") method - rebuilding the rest of the session from the
market's own candles at the same time of day - is adapted from Jake Schincariol's
day-trader-skill (MIT), github.com/Jakeschincariol/day-trader-skill.
"""
import argparse
import json
import os
import random
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk_common import (DeskError, desk_path, fmt_et, fmt_local, from_ts, hours_since,  # noqa: E402
                         http_get, iso, minutes_to_eia, parse_iso, read_json, read_text, to_et, utcnow,
                         write_json)

SYMBOL = "NG=F"
INTERVAL_SECONDS = {"1m": 60, "2m": 120, "5m": 300, "15m": 900, "30m": 1800, "60m": 3600, "1h": 3600, "1d": 86400}


class Params(object):
    def __init__(self, swing=10, minor=3, corr="retest", retest_tol=0.5, max_bars=150, sl_buf=0.2, rr=2.0,
                 max_hold=288):
        self.swing, self.minor, self.corr, self.retest_tol = swing, minor, corr, retest_tol
        self.max_bars, self.sl_buf, self.rr, self.max_hold = max_bars, sl_buf, rr, max_hold
        self.fib = {"fib236": 0.236, "fib382": 0.382, "fib50": 0.5}.get(corr, 0.5)


# ─── Data ────────────────────────────────────────────────────────────────────────
def fetch_bars(symbol=SYMBOL, interval="5m", rng="60d", offline=None, now=None, min_bars=100):
    if offline:
        text = read_text(offline)
    else:
        q = urllib.parse.urlencode({"range": rng, "interval": interval, "includePrePost": "true"})
        text, last = None, DeskError("Yahoo: no answer")
        for host in ("query2", "query1"):
            try:
                text = http_get("https://%s.finance.yahoo.com/v8/finance/chart/%s?%s" % (
                    host, urllib.parse.quote(symbol), q), headers={"Accept": "application/json"})
                break
            except DeskError as e:
                last = e
        if text is None:
            raise last
    doc = json.loads(text)
    chart = doc.get("chart") or {}
    if not chart.get("result"):
        raise DeskError("Yahoo: %s" % ((chart.get("error") or {}).get("description") or "no data for " + symbol))
    r = chart["result"][0]
    q = (r.get("indicators") or {}).get("quote", [{}])[0]
    seen, bars = set(), []
    for i, t in enumerate(r.get("timestamp") or []):
        try:
            o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
        except (KeyError, IndexError):
            continue
        if None in (o, h, l, c) or t in seen:
            continue
        seen.add(t)
        bars.append((int(t), float(o), float(h), float(l), float(c)))
    bars.sort()
    secs = INTERVAL_SECONDS.get(interval, 300)
    now_ts = int(((now or utcnow()) - from_ts(0)).total_seconds())
    if bars and bars[-1][0] + secs > now_ts:
        bars.pop()                       # the newest candle is still forming
    if len(bars) < min_bars:
        raise DeskError("only %d candles for %s %s: too few" % (len(bars), symbol, interval))
    return bars, r.get("meta") or {}


# ─── The ICC engine (mirrors the Pine Script) ────────────────────────────────────
def atr_series(bars, n=14):
    out, prev_c, rma, trs = [None] * len(bars), None, None, []
    for i, (_, o, h, l, c) in enumerate(bars):
        tr = h - l if prev_c is None else max(h - l, abs(h - prev_c), abs(l - prev_c))
        if rma is None:
            trs.append(tr)
            if len(trs) == n:
                rma = sum(trs) / n
        else:
            rma = (rma * (n - 1) + tr) / n
        out[i], prev_c = rma, c
    return out


def _is_ph(H, j, k):
    return j - k >= 0 and j + k < len(H) and H[j] > max(H[j - k:j]) and H[j] >= max(H[j + 1:j + k + 1])


def _is_pl(L, j, k):
    return j - k >= 0 and j + k < len(L) and L[j] < min(L[j - k:j]) and L[j] <= min(L[j + 1:j + k + 1])


def _setup(**kw):
    s = {"state": 0, "level": None, "ind_bar": None, "inval": None, "leg": None, "leg_bar": None,
         "corr": None, "trig": None, "trig_bar": None}
    s.update(kw)
    return s


def run_icc(bars, p):
    """Walk the candles once. Returns (signals, indications, bear_setup, bull_setup)."""
    H = [b[2] for b in bars]
    L = [b[3] for b in bars]
    C = [b[4] for b in bars]
    atr = atr_series(bars)
    swing_hi = swing_hi_bar = swing_lo = swing_lo_bar = None
    bear, bull = _setup(), _setup()
    signals, inds = [], []
    for i in range(len(bars)):
        a = atr[i] or 0.0
        j = i - p.swing
        if j >= p.swing:
            if _is_ph(H, j, p.swing):
                swing_hi, swing_hi_bar = H[j], j
            if _is_pl(L, j, p.swing):
                swing_lo, swing_lo_bar = L[j], j
        jm = i - p.minor
        mph = H[jm] if jm >= p.minor and _is_ph(H, jm, p.minor) else None
        mpl = L[jm] if jm >= p.minor and _is_pl(L, jm, p.minor) else None
        lo_i = max(0, i - 2 * p.swing + 1)
        hi_back, lo_back = max(H[lo_i:i + 1]), min(L[lo_i:i + 1])

        # short side
        if bear["state"] > 0:
            if C[i] > bear["inval"] or i - bear["ind_bar"] > p.max_bars:
                bear["state"] = 0
            elif bear["state"] == 2 and bear["trig"] is not None and C[i] < bear["trig"]:
                sl = bear["corr"] + p.sl_buf * a
                risk = sl - C[i]
                if risk > 0:
                    signals.append({"bar": i, "side": "short", "price": C[i], "stop": sl,
                                    "target": C[i] - p.rr * risk, "level": bear["level"],
                                    "corr": bear["corr"], "trigger": bear["trig"]})
                bear["state"] = 0
            else:
                if L[i] < bear["leg"]:
                    bear.update(leg=L[i], leg_bar=i, corr=None, trig=None, state=1)
                else:
                    bear["corr"] = H[i] if bear["corr"] is None else max(bear["corr"], H[i])
                if mpl is not None and jm > bear["leg_bar"]:
                    bear["trig"], bear["trig_bar"] = mpl, jm
                if bear["state"] == 1 and bear["corr"] is not None:
                    tgt = bear["level"] - p.retest_tol * a if p.corr == "retest" \
                        else bear["leg"] + p.fib * (bear["inval"] - bear["leg"])
                    if bear["corr"] >= tgt:
                        bear["state"] = 2
        # long side
        if bull["state"] > 0:
            if C[i] < bull["inval"] or i - bull["ind_bar"] > p.max_bars:
                bull["state"] = 0
            elif bull["state"] == 2 and bull["trig"] is not None and C[i] > bull["trig"]:
                sl = bull["corr"] - p.sl_buf * a
                risk = C[i] - sl
                if risk > 0:
                    signals.append({"bar": i, "side": "long", "price": C[i], "stop": sl,
                                    "target": C[i] + p.rr * risk, "level": bull["level"],
                                    "corr": bull["corr"], "trigger": bull["trig"]})
                bull["state"] = 0
            else:
                if H[i] > bull["leg"]:
                    bull.update(leg=H[i], leg_bar=i, corr=None, trig=None, state=1)
                else:
                    bull["corr"] = L[i] if bull["corr"] is None else min(bull["corr"], L[i])
                if mph is not None and jm > bull["leg_bar"]:
                    bull["trig"], bull["trig_bar"] = mph, jm
                if bull["state"] == 1 and bull["corr"] is not None:
                    tgt = bull["level"] + p.retest_tol * a if p.corr == "retest" \
                        else bull["leg"] - p.fib * (bull["leg"] - bull["inval"])
                    if bull["corr"] <= tgt:
                        bull["state"] = 2
        # new indications
        if swing_lo is not None and C[i] < swing_lo:
            inds.append({"bar": i, "side": "bearish", "level": swing_lo, "from_bar": swing_lo_bar})
            bear = _setup(state=1, level=swing_lo, ind_bar=i, inval=swing_hi if swing_hi is not None else hi_back,
                          leg=L[i], leg_bar=i)
            swing_lo = None
        if swing_hi is not None and C[i] > swing_hi:
            inds.append({"bar": i, "side": "bullish", "level": swing_hi, "from_bar": swing_hi_bar})
            bull = _setup(state=1, level=swing_hi, ind_bar=i, inval=swing_lo if swing_lo is not None else lo_back,
                          leg=H[i], leg_bar=i)
            swing_hi = None
    return signals, inds, bear, bull


# ─── Filters and backtest ────────────────────────────────────────────────────────
def in_session(ts, session):
    if not session:
        return True
    a, b = session.split("-")
    ah, am = [int(x) for x in a.split(":")]
    bh, bm = [int(x) for x in b.split(":")]
    et = to_et(from_ts(ts))
    t, s, e = et.hour * 60 + et.minute, ah * 60 + am, bh * 60 + bm
    return s <= t < e if s <= e else (t >= s or t < e)


def simulate(bars, signals, p, sides=("long", "short"), session=None, eia_blackout=0):
    O = [b[1] for b in bars]
    H = [b[2] for b in bars]
    L = [b[3] for b in bars]
    C = [b[4] for b in bars]
    trades, busy = [], -1
    for s in signals:
        i = s["bar"]
        why = None
        if i <= busy:
            why = "already in a trade"
        elif s["side"] not in sides:
            why = "against the chosen side"
        elif not in_session(bars[i][0], session):
            why = "outside session"
        elif eia_blackout and abs(minutes_to_eia(from_ts(bars[i][0]))) <= eia_blackout:
            why = "EIA report window"
        if why:
            s["skipped"] = why
            continue
        k = i + 1
        if k >= len(bars):
            s["skipped"] = "fired on the last candle (no fill yet)"
            continue
        long_ = s["side"] == "long"
        entry, stop, target = O[k], s["stop"], s["target"]
        if (long_ and (entry <= stop or entry >= target)) or (not long_ and (entry >= stop or entry <= target)):
            s["skipped"] = "gapped past stop/target"
            continue
        risk = abs(entry - stop)
        exit_ = None
        end = min(len(bars), k + p.max_hold)
        for m in range(k, end):
            if long_:
                if L[m] <= stop:
                    exit_ = (m, min(stop, O[m]) if m > k else stop, "stop")
                    break
                if H[m] >= target:
                    exit_ = (m, target, "target")
                    break
            else:
                if H[m] >= stop:
                    exit_ = (m, max(stop, O[m]) if m > k else stop, "stop")
                    break
                if L[m] <= target:
                    exit_ = (m, target, "target")
                    break
        if exit_ is None:
            if end - k >= p.max_hold:
                exit_ = (end - 1, C[end - 1], "time")
            else:
                s["skipped"] = "still open at the end of the data"
                continue
        m, px, how = exit_
        r = (px - entry) / risk * (1 if long_ else -1)
        trades.append({"signal_bar": i, "side": s["side"], "entry_time": bars[k][0], "entry": entry,
                       "stop": stop, "target": target, "exit_time": bars[m][0], "exit": px, "how": how,
                       "r": round(r, 3)})
        busy = m
    return trades


def stats(trades):
    if not trades:
        return {"trades": 0}
    rs = [t["r"] for t in trades]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    eq = peak = dd = 0.0
    for r in rs:
        eq += r
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    pf = (sum(wins) / -sum(losses)) if losses and sum(losses) < 0 else None
    return {"trades": len(rs), "win_rate": round(100.0 * len(wins) / len(rs), 1), "avg_r": round(sum(rs) / len(rs), 3),
            "total_r": round(sum(rs), 2), "profit_factor": round(pf, 2) if pf else None, "max_drawdown_r": round(dd, 2),
            "targets": sum(1 for t in trades if t["how"] == "target"), "stops": sum(1 for t in trades if t["how"] == "stop"),
            "timeouts": sum(1 for t in trades if t["how"] == "time")}


def desk_bias(now, max_age_hours=24):
    b = read_json(desk_path("bias.json"))
    if not b:
        return None, "no bias yet (run brief.py)"
    age = hours_since(b.get("generated_utc"), now)
    if age is None or age > max_age_hours:
        return None, "bias is %s old (run brief.py)" % ("?" if age is None else "%.0fh" % age)
    return b.get("bias"), None


# ─── Commands ────────────────────────────────────────────────────────────────────
def _state_text(s, side):
    if s["state"] == 0:
        return "waiting for a %s indication" % side
    if s["state"] == 1:
        return "indication at %.3f - waiting for the pullback" % s["level"]
    trig = (" - continuation if a candle closes %s %.3f" % ("below" if side == "bearish" else "above", s["trig"])) \
        if s["trig"] is not None else " - waiting for a small swing to form"
    return "pullback reached (extreme %.3f)%s" % (s["corr"], trig)


def cmd_check(a, p):
    now = parse_iso(a.now) or utcnow()
    bars, meta = fetch_bars(a.symbol, a.interval, a.range, a.offline, now)
    signals, inds, bear, bull = run_icc(bars, p)
    last_t, last_c = bars[-1][0], bars[-1][4]
    print("ICC CHECK  %s %s  last candle %s (%s)  close %.3f" % (
        a.symbol, a.interval, fmt_local(from_ts(last_t)), fmt_et(from_ts(last_t)), last_c))
    print("  Long side : " + _state_text(bull, "bullish"))
    print("  Short side: " + _state_text(bear, "bearish"))
    for ind in inds[-3:]:
        print("  - %s indication %s at %.3f" % (ind["side"], fmt_et(from_ts(bars[ind["bar"]][0])), ind["level"]))
    bias, bias_note = desk_bias(now)
    fresh = [s for s in signals if s["bar"] >= len(bars) - a.fresh]

    def side_state(s, side):
        return {"state": s["state"], "text": _state_text(s, side), "level": s["level"], "corr": s["corr"],
                "trigger": s["trig"]}
    write_json(desk_path("icc_state.json"), {
        "updated_utc": iso(now), "symbol": a.symbol, "interval": a.interval,
        "last_time_utc": iso(from_ts(last_t)), "last_close": last_c,
        "long": side_state(bull, "bullish"), "short": side_state(bear, "bearish"),
        "indications": [{"time_utc": iso(from_ts(bars[x["bar"]][0])), "side": x["side"], "level": x["level"]}
                        for x in inds[-6:]],
        "signals": [{"time_utc": iso(from_ts(bars[x["bar"]][0])), "side": x["side"], "price": x["price"],
                     "stop": x["stop"], "target": x["target"]} for x in signals[-6:]],
        "closes": [[iso(from_ts(b[0])), b[4]] for b in bars[-144:]],
        "fresh_signal": bool(fresh)})
    if not fresh:
        print("  No continuation on the last %d candle(s). Nothing to do yet." % a.fresh)
        if signals:
            s = signals[-1]
            print("  Last signal: %s at %.3f (%s)" % (s["side"].upper(), s["price"], fmt_et(from_ts(bars[s["bar"]][0]))))
        return 0
    s = fresh[-1]
    agrees = bias is None or bias == s["side"]
    rr = abs(s["target"] - s["price"]) / abs(s["price"] - s["stop"])
    plan = {"created_utc": iso(now), "symbol": a.symbol, "interval": a.interval, "side": s["side"],
            "signal_time_utc": iso(from_ts(bars[s["bar"]][0])), "entry": round(s["price"], 4),
            "stop": round(s["stop"], 4), "target": round(s["target"], 4), "rr": round(rr, 2),
            "indication_level": round(s["level"], 4), "source": "icc", "desk_bias": bias,
            "bias_agrees": bias is not None and bias == s["side"]}
    write_json(desk_path("plan.json"), plan)
    print("  >>> %s CONTINUATION fired: entry ~%.3f  stop %.3f  target %.3f  (R:R %.1f)" % (
        s["side"].upper(), plan["entry"], plan["stop"], plan["target"], rr))
    if bias_note:
        print("  Desk bias: %s" % bias_note)
    elif bias == "none":
        print("  Desk bias: NO CLEAR EDGE today -> paper trade only")
    elif not agrees:
        print("  Desk bias is %s -> this %s goes AGAINST the data. Skip it." % (bias.upper(), s["side"]))
    else:
        print("  Desk bias is %s -> agrees." % bias.upper())
    print("  Saved the plan. Next: icc.py replay, then risk.py check.")
    return 0


def cmd_backtest(a, p):
    now = parse_iso(a.now) or utcnow()
    bars, _ = fetch_bars(a.symbol, a.interval, a.range, a.offline, now)
    signals, inds, _, _ = run_icc(bars, p)
    print("ICC BACKTEST  %s %s  %s .. %s  (%d candles, %d indications, %d continuation signals)" % (
        a.symbol, a.interval, fmt_et(from_ts(bars[0][0])), fmt_et(from_ts(bars[-1][0])), len(bars), len(inds),
        len(signals)))
    print("  Rules: swing %d, correction swing %d, correction=%s, stop buffer %.2f ATR, target %.1fR%s%s" % (
        p.swing, p.minor, p.corr, p.sl_buf, p.rr, ", session " + a.session if a.session else "",
        ", skip EIA +/-%d min" % a.eia_blackout if a.eia_blackout else ""))
    rows = []
    for label, sides in (("Both sides", ("long", "short")), ("Longs only", ("long",)), ("Shorts only", ("short",))):
        trades = simulate(bars, [dict(s) for s in signals], p, sides, a.session, a.eia_blackout)
        st = stats(trades)
        rows.append((label, st))
        if st["trades"] == 0:
            print("  %-11s no trades" % label)
            continue
        print("  %-11s %3d trades  win %5.1f%%  avg %+.2fR  total %+.1fR  PF %s  max DD %.1fR  (T%d/S%d/time %d)" % (
            label, st["trades"], st["win_rate"], st["avg_r"], st["total_r"],
            "%.2f" % st["profit_factor"] if st["profit_factor"] else "n/a", st["max_drawdown_r"],
            st["targets"], st["stops"], st["timeouts"]))
    both = rows[0][1]
    if both["trades"] == 0:
        print("  No trades on this window.")
    else:
        avg = both["avg_r"]
        if avg > 0.1:
            print("  Made money on this window (before fees and slippage). Past results don't promise future ones.")
        elif avg >= -0.1:
            print("  About break-even on this window: fees and slippage would likely tip it negative.")
        else:
            print("  Lost money on this window.")
        if both["trades"] < 30:
            print("  Fewer than 30 trades: too small a sample to trust either way.")
    write_json(desk_path("backtest.json"), {"run_utc": iso(now), "symbol": a.symbol, "interval": a.interval,
                                            "params": vars(p), "results": {k: v for k, v in rows}})
    return 0


def _slot(ts, minutes):
    et = to_et(from_ts(ts))
    return (et.hour * 60 + et.minute) // minutes


def build_pool(bars, interval_min):
    pool = {}
    for prev, cur in zip(bars, bars[1:]):
        if cur[0] - prev[0] > 3 * 3600:
            continue                     # skip the weekend gap
        pc = prev[4]
        pool.setdefault(_slot(cur[0], interval_min), []).append(
            (cur[1] / pc - 1.0, cur[2] / pc - 1.0, cur[3] / pc - 1.0, cur[4] / pc - 1.0))
    return pool


def replay(pool, start_slot, slots_per_day, side, entry, stop, target, steps, n=10000, seed=19, window=2):
    rng = random.Random(seed)
    long_ = side == "long"
    risk = abs(entry - stop)
    choices = []
    for k in range(steps):
        sl = (start_slot + k) % slots_per_day
        if not pool.get(sl):
            choices.append(None)         # market closed in this slot
            continue
        cand = []
        for d in range(-window, window + 1):
            cand.extend(pool.get((sl + d) % slots_per_day, []))
        choices.append(cand)
    tgt = stp = 0
    open_r = []
    for _ in range(n):
        px = entry
        done = False
        for cand in choices:
            if cand is None:
                continue
            ro, rh, rl, rc = cand[rng.randrange(len(cand))]
            o, h, l, c = px * (1 + ro), px * (1 + rh), px * (1 + rl), px * (1 + rc)
            if long_:
                if l <= stop:
                    stp += 1
                    done = True
                    break
                if h >= target:
                    tgt += 1
                    done = True
                    break
            else:
                if h >= stop:
                    stp += 1
                    done = True
                    break
                if l <= target:
                    tgt += 1
                    done = True
                    break
            px = c
        if not done:
            open_r.append((px - entry) / risk * (1 if long_ else -1))
    rr = abs(target - entry) / risk
    ev = (tgt * rr - stp + sum(open_r)) / n
    return {"replays": n, "target_first_pct": round(100.0 * tgt / n, 1), "stop_first_pct": round(100.0 * stp / n, 1),
            "still_open_pct": round(100.0 * len(open_r) / n, 1),
            "avg_open_r": round(sum(open_r) / len(open_r), 2) if open_r else None, "expected_r": round(ev, 3),
            "seed": seed}


def cmd_replay(a, p):
    now = parse_iso(a.now) or utcnow()
    if a.entry is not None:
        if a.stop is None or a.target is None or a.side is None:
            raise DeskError("give --side, --entry, --stop and --target together")
        plan = {"side": a.side, "entry": a.entry, "stop": a.stop, "target": a.target, "symbol": a.symbol,
                "interval": "5m"}
    else:
        plan = read_json(desk_path("plan.json"))
        if not plan:
            raise DeskError("no plan saved: run 'icc.py check' when a setup fires, or pass --entry/--stop/--target")
    side, entry, stop, target = plan["side"], float(plan["entry"]), float(plan["stop"]), float(plan["target"])
    if (side == "long" and not stop < entry < target) or (side == "short" and not target < entry < stop):
        raise DeskError("stop and target are on the wrong sides of the entry for a %s" % side)
    bars, _ = fetch_bars(plan.get("symbol") or a.symbol, "5m", "60d", a.offline, now)
    pool = build_pool(bars, 5)
    start = _slot(bars[-1][0], 5) + 1
    steps = int(a.hours * 12)
    res = replay(pool, start, 288, side, entry, stop, target, steps, a.replays, a.seed, a.window)
    signals, _, _, _ = run_icc(bars, p)
    hist = stats(simulate(bars, [dict(s) for s in signals], p, (side,)))
    print("TIME MACHINE  %s %s  entry %.3f  stop %.3f  target %.3f  next %.0f hours" % (
        side.upper(), plan.get("symbol") or a.symbol, entry, stop, target, a.hours))
    print("  %d replays built from NG's own 5-minute candles at the same time of day (last 60 days, seed %d):" % (
        res["replays"], res["seed"]))
    print("    target first %5.1f%%   stop first %5.1f%%   neither by then %5.1f%%" % (
        res["target_first_pct"], res["stop_first_pct"], res["still_open_pct"]))
    print("    expected result per trade: %+.2fR" % res["expected_r"])
    if hist["trades"]:
        print("  Same rule, real history (%s ICC trades): %d trades, win %.1f%%, avg %+.2fR" % (
            side, hist["trades"], hist["win_rate"], hist["avg_r"]))
    ev = res["expected_r"]
    verdict = "odds look in your favour" if ev > 0.15 else "odds look against you" if ev < -0.15 \
        else "close to a coin flip"
    print("  Verdict: %s. A simulation, not a prediction: news and the EIA report can do things the last 60 days didn't."
          % verdict)
    plan_path = desk_path("plan.json")
    saved = read_json(plan_path)
    if saved and a.entry is None:
        saved["replay"] = res
        write_json(plan_path, saved)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="ICC on natural gas futures")
    ap.add_argument("cmd", nargs="?", default="check", choices=["check", "backtest", "replay"])
    ap.add_argument("--symbol", default=SYMBOL)
    ap.add_argument("--interval", default="5m", choices=["1m", "2m", "5m", "15m", "30m", "60m", "1h"])
    ap.add_argument("--range", default="60d")
    ap.add_argument("--swing", type=int, default=10)
    ap.add_argument("--minor", type=int, default=3)
    ap.add_argument("--correction", default="retest", choices=["retest", "fib236", "fib382", "fib50"])
    ap.add_argument("--retest-tol", type=float, default=0.5)
    ap.add_argument("--max-bars", type=int, default=150)
    ap.add_argument("--stop-buffer", type=float, default=0.2)
    ap.add_argument("--rr", type=float, default=2.0)
    ap.add_argument("--max-hold", type=int, default=288, help="candles before a trade is closed at market")
    ap.add_argument("--session", help="only signals in this New York time window, e.g. 08:00-14:30")
    ap.add_argument("--eia-blackout", type=int, default=30, help="skip signals this many minutes around EIA (0 = off)")
    ap.add_argument("--fresh", type=int, default=2, help="check: how many recent candles count as 'just fired'")
    ap.add_argument("--side", choices=["long", "short"])
    ap.add_argument("--entry", type=float)
    ap.add_argument("--stop", type=float)
    ap.add_argument("--target", type=float)
    ap.add_argument("--hours", type=float, default=8.0, help="replay: how far ahead to simulate")
    ap.add_argument("--replays", type=int, default=10000)
    ap.add_argument("--seed", type=int, default=19)
    ap.add_argument("--window", type=int, default=2, help="replay: neighbouring 5-min slots to borrow candles from")
    ap.add_argument("--offline", help="a saved Yahoo chart JSON (testing)")
    ap.add_argument("--now", help="pretend the time is this UTC ISO time (testing)")
    a = ap.parse_args(argv)
    p = Params(a.swing, a.minor, a.correction, a.retest_tol, a.max_bars, a.stop_buffer, a.rr, a.max_hold)
    try:
        return {"check": cmd_check, "backtest": cmd_backtest, "replay": cmd_replay}[a.cmd](a, p)
    except (DeskError, OSError, ValueError) as e:
        print("icc: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
