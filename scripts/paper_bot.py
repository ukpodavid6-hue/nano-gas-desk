#!/usr/bin/env python3
"""Paper trading robot for natural gas. No human needed, no money involved.

Every time it runs, it walks through the new 5-minute candles since its last run,
in order, as if it had been watching live:
  - when an ICC continuation fires, it queues a paper trade that enters at the next
    candle's open, with the signal's stop and target (exactly like the backtest);
  - it closes trades itself when a candle touches the stop or the target, or after
    24 hours at the last price.

It keeps TWO ledgers side by side:
  filtered - only trades the desk's daily call allowed at that moment
             (right side, not "stand down", not within 30 min of the EIA report)
  all      - every ICC signal, no filter (the "shadow" ledger)
The difference between them answers the big question: does the weather / storage /
funds filter actually add an edge to ICC?

  python3 paper_bot.py run       # catch up on new candles (run it as often as you like)
  python3 paper_bot.py show      # the scoreboard
  python3 paper_bot.py reset     # start both ledgers again from now

Results: gas-desk/paper_bot.json. R = units of risk (+2R = twice what was risked).
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import icc  # noqa: E402
import markets as M  # noqa: E402
from desk_common import (DeskError, desk_path, et_to_utc, fmt_local, from_ts, iso, minutes_to_eia,  # noqa: E402
                         parse_iso, read_json, to_et, utcnow, write_json)

import datetime as _dt
WARMUP_BARS = 250          # candles the ICC engine needs before its signals are trusted
EIA_BLACKOUT = 30
KEEP = 600


def _minutes_to_weekly(now_utc, weekday, hh, mm):
    """Minutes to the nearest weekly New York event (e.g. Wednesday 10:30 for EIA petroleum)."""
    et = to_et(now_utc)
    base = _dt.datetime.combine(et.date() + _dt.timedelta(days=(weekday - et.weekday()) % 7), _dt.time(hh, mm))
    best = None
    for k in (-7, 0, 7):
        t = et_to_utc(base + _dt.timedelta(days=k))
        m = (t - now_utc).total_seconds() / 60.0
        best = m if best is None or abs(m) < abs(best) else best
    return best


def near_event(market, t_utc):
    ev = M.MARKETS[market].get("events", [])
    if "eia_gas" in ev and abs(minutes_to_eia(t_utc)) <= EIA_BLACKOUT:
        return True
    if "eia_pet" in ev and abs(_minutes_to_weekly(t_utc, 2, 10, 30)) <= EIA_BLACKOUT:
        return True
    return False


def _empty(now, market="NG"):
    return {"started_utc": iso(now), "last_bar_ts": 0, "symbol": M.MARKETS[market]["symbol"], "interval": "5m",
            "market": market,
            "ledgers": {"filtered": {"trades": [], "skipped": {}}, "all": {"trades": [], "skipped": {}}}}


def bias_at(hist, t_utc, max_age_hours=24):
    """The desk's call in force at time t (the latest one made before t, if under a day old)."""
    best = None
    for h in hist:
        ht = parse_iso(h.get("generated_utc"))
        if ht is None:
            continue
        if ht <= t_utc:
            best = (ht, h.get("bias"))
        else:
            break
    if best is None or (t_utc - best[0]).total_seconds() > max_age_hours * 3600:
        return None
    return best[1]


def _skip(ledger, why):
    ledger["skipped"][why] = ledger["skipped"].get(why, 0) + 1


def _step(trade, bar, max_hold, usd_per_point):
    """Advance one open or pending trade by one candle."""
    t, o, h, l, c = bar
    long_ = trade["side"] == "long"
    if trade["status"] == "pending":
        if (long_ and (o <= trade["stop"] or o >= trade["target"])) or \
                (not long_ and (o >= trade["stop"] or o <= trade["target"])):
            trade.update(status="skipped", note="gapped past stop/target before entry")
            return
        trade.update(status="open", entry=o, entry_utc=iso(from_ts(t)), bars=0)
    trade["bars"] += 1
    exit_ = None
    first = trade["bars"] == 1
    if long_:
        if l <= trade["stop"]:
            exit_ = (min(trade["stop"], o) if not first else trade["stop"], "stop")
        elif h >= trade["target"]:
            exit_ = (trade["target"], "target")
    else:
        if h >= trade["stop"]:
            exit_ = (max(trade["stop"], o) if not first else trade["stop"], "stop")
        elif l <= trade["target"]:
            exit_ = (trade["target"], "target")
    if exit_ is None and trade["bars"] >= max_hold:
        exit_ = (c, "time")
    if exit_:
        px, how = exit_
        risk = abs(trade["entry"] - trade["stop"])
        d = 1 if long_ else -1
        trade.update(status="closed", exit=px, exit_utc=iso(from_ts(t)), how=how,
                     r=round((px - trade["entry"]) * d / risk, 3) if risk else 0.0,
                     usd_per_micro=round((px - trade["entry"]) * d * usd_per_point, 2))


def ledger_stats(ledger):
    closed = [t for t in ledger["trades"] if t["status"] == "closed"]
    out = {"closed": len(closed), "open": sum(1 for t in ledger["trades"] if t["status"] in ("open", "pending")),
           "skipped": dict(ledger.get("skipped", {}))}
    if closed:
        rs = [t["r"] for t in closed]
        wins = [r for r in rs if r > 0]
        losses = [r for r in rs if r <= 0]
        eq, peak, dd, curve = 0.0, 0.0, 0.0, []
        for t in closed:
            eq += t["r"]
            peak, dd = max(peak, eq), max(dd, peak - eq)
            curve.append([t["exit_utc"], round(eq, 3)])
        out.update(win_rate=round(100.0 * len(wins) / len(rs), 1), avg_r=round(sum(rs) / len(rs), 3),
                   total_r=round(sum(rs), 2), max_dd_r=round(dd, 2),
                   profit_factor=round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None,
                   usd_per_micro=round(sum(t["usd_per_micro"] for t in closed), 2), curve=curve[-300:])
    return out


def setup_view(market, bars, signals, bear, bull, hist, now):
    """What the war room's Markets board shows: setup states and, if one just fired, the trade idea."""
    m = M.MARKETS[market]
    last = bars[-1]
    view = {"last_close": last[4], "last_candle_utc": iso(from_ts(last[0])),
            "long": icc._state_text(bull, "bullish"), "short": icc._state_text(bear, "bearish"), "idea": None}
    fresh = [s for s in signals if s["bar"] >= len(bars) - 2]
    if fresh:
        s = fresh[-1]
        call = bias_at(hist, from_ts(bars[s["bar"]][0]))
        risk = abs(s["price"] - s["stop"])
        view["idea"] = {"side": s["side"], "entry": s["price"], "stop": s["stop"], "target": s["target"],
                        "signal_utc": iso(from_ts(bars[s["bar"]][0])), "desk_call": call,
                        "agrees": call == s["side"], "near_event": near_event(market, from_ts(bars[s["bar"]][0])),
                        "risk_per_micro_usd": round(risk * M.usd_per_point(market), 2),
                        "micro": m["micro"]["name"]}
    return view


def run(offline=None, now=None, quiet=False, params=None, market="NG"):
    now = now or utcnow()
    p = params or icc.Params()
    sfile = M.state_file(market, "paper_bot")
    usd_pp = M.usd_per_point(market)
    state = read_json(desk_path(sfile)) or _empty(now, market)
    hist = read_json(desk_path(M.state_file(market, "bias_history")), []) or []
    bars, _ = icc.fetch_bars(state.get("symbol") or M.MARKETS[market]["symbol"], "5m", "5d", offline, now)
    signals, _, bear, bull = icc.run_icc(bars, p)
    state["setup"] = setup_view(market, bars, signals, bear, bull, hist, now)
    by_bar = {}
    for s in signals:
        by_bar.setdefault(s["bar"], []).append(s)
    last = state.get("last_bar_ts", 0)
    if last == 0:
        # first run: start the clock now. Only candles from here on count, so the record is truly forward.
        state["last_bar_ts"] = bars[-1][0]
        state["last_candle_utc"] = iso(from_ts(bars[-1][0]))
        state["updated_utc"] = iso(now)
        state["stats"] = {name: ledger_stats(state["ledgers"][name]) for name in state["ledgers"]}
        write_json(desk_path(sfile), state)
        if not quiet:
            print("Paper bot (%s) started. It paper-trades every new candle from %s on." % (
                market, fmt_local(from_ts(bars[-1][0]))))
        return state
    start = next((i for i, b in enumerate(bars) if b[0] > last), len(bars))
    if start < len(bars) and bars[start][0] - last > 3 * 24 * 3600:
        print("  ! the bot was off for %.1f days: trades in that gap were missed" % (
            (bars[start][0] - last) / 86400.0), file=sys.stderr)
    start = max(start, WARMUP_BARS)
    led = state["ledgers"]
    new_trades = 0
    for i in range(start, len(bars)):
        bar = bars[i]
        for name in ("filtered", "all"):
            for t in led[name]["trades"]:
                if t["status"] in ("open", "pending"):
                    _step(t, bar, p.max_hold, usd_pp)
        for s in by_bar.get(i, []):
            t_sig = from_ts(bar[0])
            bias = bias_at(hist, t_sig)
            near_eia = near_event(market, t_sig)
            for name in ("all", "filtered"):
                L = led[name]
                if any(t["status"] in ("open", "pending") for t in L["trades"]):
                    _skip(L, "already in a trade")
                    continue
                if name == "filtered":
                    if bias is None:
                        _skip(L, "no desk call yet")
                        continue
                    if bias == "none":
                        _skip(L, "desk said stand down")
                        continue
                    if bias != s["side"]:
                        _skip(L, "against the desk's call")
                        continue
                    if near_eia:
                        _skip(L, "report window")
                        continue
                ids = [t["id"] for t in L["trades"]]
                L["trades"].append({"id": (max(ids) + 1) if ids else 1, "side": s["side"],
                                    "signal_utc": iso(t_sig), "signal_price": round(s["price"], 4),
                                    "stop": round(s["stop"], 4), "target": round(s["target"], 4),
                                    "desk_call": bias, "status": "pending"})
                new_trades += 1
        state["last_bar_ts"] = bar[0]
    for name in led:
        led[name]["trades"] = led[name]["trades"][-KEEP:]
    state["updated_utc"] = iso(now)
    state["last_candle_utc"] = iso(from_ts(bars[-1][0])) if bars else None
    state["stats"] = {name: ledger_stats(led[name]) for name in led}
    write_json(desk_path(sfile), state)
    if not quiet:
        report(state, new_trades)
    return state


def run_all(now=None, quiet=True):
    """Every market's robot; one market failing doesn't stop the others."""
    errors = {}
    for code in M.MARKETS:
        try:
            run(now=now, quiet=quiet, market=code)
        except (DeskError, OSError, ValueError, KeyError) as e:
            errors[code] = str(e)[:160]
    if len(errors) == len(M.MARKETS):
        raise DeskError("every market failed: " + "; ".join("%s: %s" % kv for kv in errors.items()))
    return errors


def report(state, new_trades=None):
    st = state.get("stats") or {}
    print("PAPER BOT  %s 5m  since %s  (last candle %s)" % (
        state.get("symbol"), fmt_local(parse_iso(state["started_utc"])),
        fmt_local(parse_iso(state["last_candle_utc"])) if state.get("last_candle_utc") else "-"))
    if new_trades is not None:
        print("  New paper trades this run: %d" % new_trades)
    for name, label in (("filtered", "Desk-filtered"), ("all", "Every signal ")):
        s = st.get(name, {})
        if not s.get("closed"):
            print("  %s  no closed trades yet (%d open)" % (label, s.get("open", 0)))
        else:
            print("  %s  %3d trades  win %5.1f%%  avg %+.2fR  total %+.1fR  max DD %.1fR  ($%+.0f per micro)  open %d" % (
                label, s["closed"], s["win_rate"], s["avg_r"], s["total_r"], s["max_dd_r"], s["usd_per_micro"],
                s["open"]))
    f, a = st.get("filtered", {}), st.get("all", {})
    if f.get("closed", 0) >= 30 and a.get("closed", 0) >= 30:
        diff = f["avg_r"] - a["avg_r"]
        print("  Filter adds %+.2fR per trade. %s" % (diff, "The desk's call is helping." if diff > 0.05 else
                                                      "No clear help from the filter yet."))
    else:
        print("  Judge the filter once both ledgers have 30+ closed trades.")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Paper trading robot for natural gas")
    ap.add_argument("cmd", nargs="?", default="run", choices=["run", "show", "reset", "all"])
    ap.add_argument("--market", default="NG", help="NG (default), " + ", ".join(c for c in M.MARKETS if c != "NG"))
    ap.add_argument("--offline", help="saved Yahoo chart JSON (testing)")
    ap.add_argument("--now", help="pretend the time is this UTC ISO time (testing)")
    a = ap.parse_args(argv)
    try:
        now = parse_iso(a.now) or utcnow()
        mk = a.market.upper()
        if mk not in M.MARKETS:
            raise DeskError("unknown market %s" % a.market)
        if a.cmd == "all":
            errs = run_all(now, quiet=False)
            for k, v in errs.items():
                print("  ! %s: %s" % (k, v), file=sys.stderr)
            return 0
        if a.cmd == "show":
            st = read_json(desk_path(M.state_file(mk, "paper_bot")))
            if not st:
                raise DeskError("no paper trades yet: run 'paper_bot.py run'")
            report(st)
        elif a.cmd == "reset":
            write_json(desk_path(M.state_file(mk, "paper_bot")), _empty(now, mk))
            print("Paper bot reset: both ledgers start again from the next candles.")
        else:
            run(a.offline, now, market=mk)
    except (DeskError, OSError, ValueError) as e:
        print("paper_bot: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
