#!/usr/bin/env python3
"""War room: every desk on one dark screen, in your browser.

  python3 warroom.py              # build the screen from what's saved and open it
  python3 warroom.py --refresh    # refresh every desk first (weather, storage, funds, brief, ICC)
  python3 warroom.py --live       # keep it running: ICC every 5 min, weather + storage hourly,
                                  # fund positioning every 6 hours; the page reloads itself every minute
                                  # (Ctrl+C to stop)

The page is one self-contained file, gas-desk/warroom.html: no internet needed to view it.
Clocks, the market open/closed light and the EIA countdown tick live in the page.
"""
import argparse
import json
import os
import sys
import time
import webbrowser

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk_common import (DeskError, desk_path, iso, next_eia_release, parse_iso, read_json,  # noqa: E402
                         utcnow, hours_since)

HERE = os.path.dirname(os.path.abspath(__file__))


def _weather_chart(w_state, normals):
    """14 days: this run (average of the models), the run before, and normal. Degree days per day."""
    runs = (w_state or {}).get("runs") or {}
    cur, prev = {}, {}
    for model, rs in runs.items():
        if not rs:
            continue
        latest = rs[-1]
        cur[model] = latest["series"]
        before = None
        for r in reversed(rs[:-1]):
            common = [d for d in latest["series"] if d in r["series"]]
            if common and any(abs(latest["series"][d]["tdd"] - r["series"][d]["tdd"]) > 1e-9 for d in common):
                before = r
                break
        if before:
            prev[model] = before["series"]
    if not cur:
        return []
    dates = sorted(set().union(*[set(s) for s in cur.values()]))[1:15]
    norm = (normals or {}).get("by_mmdd", {})
    rows = []
    for d in dates:
        c = [s[d]["tdd"] for s in cur.values() if d in s]
        p = [s[d]["tdd"] for s in prev.values() if d in s]
        rows.append({"date": d, "cur": round(sum(c) / len(c), 2) if c else None,
                     "prev": round(sum(p) / len(p), 2) if p else None,
                     "normal": norm.get(d[5:], {}).get("tdd")})
    return rows


def _journal_stats(trades):
    closed = [t for t in trades if t.get("status") == "closed"]
    if not closed:
        return {"trades": 0, "open": sum(1 for t in trades if t.get("status") == "open")}
    rs = [t.get("r") or 0 for t in closed]
    return {"trades": len(closed), "wins": sum(1 for r in rs if r > 0), "avg_r": round(sum(rs) / len(rs), 2),
            "total_r": round(sum(rs), 2), "pnl_usd": round(sum(t.get("pnl_usd", 0) for t in closed), 2),
            "open": sum(1 for t in trades if t.get("status") == "open")}


def _scan_summary():
    sc = read_json(desk_path("scan.json"))
    if not sc:
        return None
    hist = read_json(desk_path("scan_history.json"), []) or []
    recent = hist[-5:]
    counts = {}
    for h in recent:
        for s in h.get("passed", []):
            counts[s] = counts.get(s, 0) + 1
    keep = ("symbol", "name", "group", "trades", "win_rate", "avg_r", "pf", "disc", "conf", "pass")
    return {"run_utc": sc.get("run_utc"), "tested": sc.get("tested"), "failed": sc.get("failed"),
            "passed": sc.get("passed"), "luck_passed": sc.get("luck_passed"), "rules": sc.get("rules"),
            "top": [{k: r.get(k) for k in keep} for r in sc.get("rows", []) if r.get("pass")][:15],
            "repeat": sorted([[s, c] for s, c in counts.items() if c >= 3], key=lambda x: -x[1]),
            "scans_counted": len(recent),
            "history": [{"run_utc": h["run_utc"], "passed": len(h.get("passed", [])), "luck": h.get("luck_passed"),
                         "tested": h.get("tested")} for h in hist[-30:]]}


def _paper_bot():
    pb = read_json(desk_path("paper_bot.json"))
    if not pb:
        return None
    out = {k: pb.get(k) for k in ("started_utc", "updated_utc", "last_candle_utc", "symbol", "stats")}
    out["open"] = [dict(t, ledger=name) for name in ("filtered", "all") for t in pb["ledgers"][name]["trades"]
                   if t["status"] in ("open", "pending")]
    out["recent"] = {name: pb["ledgers"][name]["trades"][-8:] for name in ("filtered", "all")}
    return out


def calls_csv(markets):
    """The daily calls in a tiny format other tools can read (the MT5 alert add-on uses it)."""
    lines = ["# Nano gas desk: each market's daily call. long = only buy setups, short = only sell setups, none = stand down.",
             "code,bias,score,updated_utc"]
    for r in markets:
        if r.get("bias") in ("long", "short", "none"):
            lines.append("%s,%s,%s,%s" % (r["code"], r["bias"], r.get("score") if r.get("score") is not None else 0,
                                          r.get("updated_utc") or ""))
    return "\n".join(lines) + "\n"


def _markets():
    import markets as M
    brains = (read_json(desk_path("brains.json")) or {}).get("markets", {})
    gas = read_json(desk_path("bias.json")) or {}
    out = []
    for code, m in M.MARKETS.items():
        pb = read_json(desk_path(M.state_file(code, "paper_bot"))) or {}
        if code == "NG":
            drivers = []
            for w in gas.get("why", []):
                head, _, text = w.partition(":")
                drivers.append({"name": head.strip(), "text": text.strip(), "score": None})
            row = {"bias": gas.get("bias"), "score": gas.get("score"), "drivers": drivers,
                   "warnings": gas.get("warnings", []), "updated_utc": gas.get("generated_utc")}
        else:
            b = brains.get(code) or {}
            row = {k: b.get(k) for k in ("bias", "score", "drivers", "warnings", "updated_utc")}
        st = pb.get("stats") or {}
        row.update(code=code, name=m["name"], symbol=m["symbol"], decimals=m.get("decimals", 2),
                   sector=m.get("sector"), clues=len(m.get("drivers") or []) or 4,
                   micro=m["micro"]["name"], setup=pb.get("setup"),
                   paper={k: {x: (st.get(k) or {}).get(x) for x in ("closed", "avg_r", "total_r", "win_rate", "open")}
                          for k in ("filtered", "all")}, robot_since=pb.get("started_utc"))
        out.append(row)
    return out


def collect(live=False, refresh_seconds=60, now=None, mode=None):
    now = now or utcnow()
    w_state = read_json(desk_path("weather.json"))
    s_state = read_json(desk_path("storage.json")) or {}
    c_state = read_json(desk_path("cot.json")) or {}
    journal = read_json(desk_path("journal.json"), {"trades": []}) or {"trades": []}
    cfg = read_json(desk_path("config.json")) or {}
    return {
        "generated_utc": iso(now), "live": live, "refresh_seconds": refresh_seconds, "mode": mode,
        "next_eia_utc": iso(next_eia_release(now)),
        "bias": read_json(desk_path("bias.json")),
        "weather": (w_state or {}).get("latest"),
        "weather_chart": _weather_chart(w_state, read_json(desk_path("normals.json"))),
        "storage": s_state.get("latest"), "storage_history": s_state.get("history", [])[-52:],
        "cot": c_state.get("latest"), "cot_history": c_state.get("history", []),
        "icc": read_json(desk_path("icc_state.json")),
        "plan": read_json(desk_path("plan.json")), "ticket": read_json(desk_path("ticket.json")),
        "journal": journal.get("trades", [])[-60:], "journal_stats": _journal_stats(journal.get("trades", [])),
        "backtest": read_json(desk_path("backtest.json")),
        "config": {k: cfg.get(k) for k in ("account_usd", "max_loss_usd", "contract", "daily_loss_limit_usd")},
        "paper_bot": _paper_bot(),
        "markets": _markets(),
        "scan": _scan_summary(),
        "storage_forecast": read_json(desk_path("storage_forecast.json")),
        "news": (read_json(desk_path("news.json")) or {}).get("items", [])[:14],
        "news_fetched_utc": (read_json(desk_path("news.json")) or {}).get("fetched_utc"),
        "worker": {k: (read_json(desk_path("worker_state.json")) or {}).get(k) for k in ("last_run_utc", "errors")},
    }


def build(data, out=None):
    with open(os.path.join(HERE, "warroom_template.html"), "r", encoding="utf-8") as f:
        page = f.read()
    blob = json.dumps(data, separators=(",", ":")).replace("<", "\\u003c").replace(">", "\\u003e")
    page = page.replace("__DESK_DATA__", blob)
    meta = '<meta http-equiv="refresh" content="%d">' % data["refresh_seconds"] \
        if (data.get("live") or data.get("mode") == "pages") else ""
    page = page.replace("<!--__REFRESH__-->", meta)
    out = out or desk_path("warroom.html")
    tmp = out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(page)
    os.replace(tmp, out)
    return out


def _safe(name, fn):
    try:
        fn()
    except (DeskError, OSError, ValueError, KeyError) as e:
        print("  ! %s: %s" % (name, e), file=sys.stderr)


def refresh_all(interval, offline=None, now=None):
    import brief
    import icc
    brief.refresh(offline, now)
    _safe("brief", lambda: brief.build(now))
    args = ["check", "--interval", interval]
    if offline:
        args += ["--offline", os.path.join(offline, "yahoo_ng_5m.json.gz")]
    if now:
        args += ["--now", iso(now)]
    _safe("icc", lambda: icc.main(args))


def live(interval, open_browser=True):
    import brief
    import cot
    import icc
    import storage
    import weather
    every = {"weather": 3600, "storage": 3600, "cot": 6 * 3600}
    jobs = {"weather": lambda: weather.run(quiet=True), "storage": lambda: storage.run(quiet=True),
            "cot": lambda: cot.run(quiet=True)}
    last = {k: 0.0 for k in every}
    opened = False
    print("War room LIVE. Ctrl+C to stop.")
    while True:
        t0 = time.time()
        changed = False
        for k, secs in every.items():
            if t0 - last[k] >= secs:
                _safe(k, jobs[k])
                last[k] = t0
                changed = True
        if changed:
            _safe("brief", lambda: brief.build())
        _safe("icc", lambda: icc.main(["check", "--interval", interval]))
        path = build(collect(live=True))
        stamp = time.strftime("%H:%M:%S")
        print("[%s] war room updated: %s" % (stamp, path))
        if open_browser and not opened:
            webbrowser.open("file://" + os.path.abspath(path))
            opened = True
        # wake 20 seconds after the next 5-minute mark, once the candle has closed
        wait = 300 - (time.time() % 300) + 20
        time.sleep(max(30, wait))


def main(argv=None):
    ap = argparse.ArgumentParser(description="Natural gas war room")
    ap.add_argument("--refresh", action="store_true", help="refresh every desk first")
    ap.add_argument("--live", action="store_true", help="keep refreshing until Ctrl+C")
    ap.add_argument("--interval", default="5m", choices=["5m", "15m"])
    ap.add_argument("--no-open", action="store_true", help="don't open the browser")
    ap.add_argument("--out", help="where to write the page (default gas-desk/warroom.html)")
    ap.add_argument("--offline", help="fixtures folder (testing)")
    ap.add_argument("--now", help="pretend the time is this UTC ISO time (testing)")
    a = ap.parse_args(argv)
    try:
        if a.live:
            live(a.interval, not a.no_open)
            return 0
        now = parse_iso(a.now)
        if a.refresh:
            refresh_all(a.interval, a.offline, now)
        path = build(collect(now=now), a.out)
        print("War room: %s" % path)
        if not a.no_open:
            webbrowser.open("file://" + os.path.abspath(path))
    except KeyboardInterrupt:
        print("\nWar room stopped.")
    except (DeskError, OSError, ValueError) as e:
        print("warroom: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
