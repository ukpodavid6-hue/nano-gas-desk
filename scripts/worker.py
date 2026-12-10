#!/usr/bin/env python3
"""The worker: runs whatever is due, so the desk keeps itself up to date with nobody watching.

  python3 worker.py desk     # every ~30 min (GitHub Actions does this): data desks when due,
                             # brief, ICC scan, paper robot, war room page
  python3 worker.py scan     # nightly: ICC across ~550 markets
  python3 worker.py all      # everything right now (handy for a first run)

How often each part runs (from gas-desk/worker_state.json):
  weather 60 min · storage 60 min on Thursdays 10:00-14:00 New York, else 6 h · fund positioning 12 h
  storage forecast 12 h · news 60 min · market brains 2 h · brief whenever data changed
  ICC + the paper robots for every market: every run
The war room page is also written to docs/index.html, which GitHub Pages can publish.
"""
import argparse
import os
import shutil
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from desk_common import desk_path, hours_since, iso, parse_iso, read_json, to_et, utcnow, write_json  # noqa: E402

STATE = "worker_state.json"


def _due(state, key, hours, now):
    h = hours_since((state.get("last_ok") or {}).get(key), now)
    return h is None or h >= hours - 0.05


def _job(state, key, fn, now, log):
    t0 = time.time()
    try:
        fn()
        state.setdefault("last_ok", {})[key] = iso(now)
        state.setdefault("errors", {}).pop(key, None)
        log.append("%-16s ok (%.1fs)" % (key, time.time() - t0))
        print(log[-1], flush=True)
        return True
    except Exception as e:  # a worker must never die on one bad source
        state.setdefault("errors", {})[key] = {"at": iso(now), "error": str(e)[:300]}
        log.append("%-16s FAILED: %s" % (key, str(e)[:200]))
        print(log[-1], flush=True)
        if os.environ.get("GAS_DESK_DEBUG"):
            traceback.print_exc()
        return False


def storage_hours(now):
    et = to_et(now)
    return 1.0 if et.weekday() == 3 and 10 <= et.hour < 14 else 6.0


def desk(force=False, now=None, pages_dir=None):
    import brains
    import brief
    import cot
    import icc
    import news
    import paper_bot
    import storage
    import storage_forecast
    import warroom
    import weather
    now = now or utcnow()
    state = read_json(desk_path(STATE), {}) or {}
    log = []
    changed = False
    if os.path.exists(desk_path("normals.json")) and not (state.get("last_ok") or {}).get("normals"):
        built = (read_json(desk_path("normals.json")) or {}).get("built_utc")
        state.setdefault("last_ok", {})["normals"] = built or iso(now)   # already built: don't redo it
    if not os.path.exists(desk_path("normals.json")) or _due(state, "normals", 24 * 90, now):
        _job(state, "normals", lambda: weather.build_normals(10), now, log)
    plan = [("weather", 1.0, lambda: weather.run(quiet=True, now=now)),
            ("storage", storage_hours(now), lambda: storage.run(quiet=True, now=now)),
            ("positioning", 12.0, lambda: cot.run(quiet=True, now=now)),
            ("storage_forecast", 12.0, lambda: storage_forecast.run(quiet=True, now=now)),
            ("news", 1.0, lambda: news.run(quiet=True, now=now)),
            ("brains", 2.0, lambda: brains.run(now=now, quiet=True))]
    for key, hours, fn in plan:
        if force or _due(state, key, hours, now):
            ok = _job(state, key, fn, now, log)
            changed = changed or (ok and key != "news")
    if changed or force or _due(state, "brief", 6.0, now):
        _job(state, "brief", lambda: brief.build(now), now, log)
    _job(state, "icc", lambda: _quiet(icc.main, ["check", "--now", iso(now)]), now, log)
    _job(state, "paper_bot", lambda: _robots(paper_bot, now, state), now, log)
    if force or _due(state, "backtest", 24.0, now):
        _job(state, "backtest", lambda: _quiet(icc.main, ["backtest", "--now", iso(now)]), now, log)
    state["last_run_utc"] = iso(now)
    state["log"] = log
    write_json(desk_path(STATE), state)
    _job(state, "warroom", lambda: _pages(warroom, pages_dir, now), now, log)
    write_json(desk_path(STATE), state)
    return state


def _robots(paper_bot, now, state):
    errs = paper_bot.run_all(now=now)
    state["robot_errors"] = errs
    if errs:
        print("  robots with no data this run: " + ", ".join(sorted(errs)), flush=True)


def _quiet(fn, args):
    rc = fn(args)
    if rc:
        raise RuntimeError("%s exited with %s" % (args[0], rc))


def _pages(warroom, pages_dir, now):
    data = warroom.collect(now=now, mode="pages", refresh_seconds=300)
    path = warroom.build(data)
    if pages_dir:
        os.makedirs(pages_dir, exist_ok=True)
        shutil.copyfile(path, os.path.join(pages_dir, "index.html"))
        with open(os.path.join(pages_dir, ".nojekyll"), "w") as f:
            f.write("")
        with open(os.path.join(pages_dir, "calls.csv"), "w") as f:
            f.write(warroom.calls_csv(data.get("markets") or []))


def scan(now=None):
    import scan as scanner
    now = now or utcnow()
    state = read_json(desk_path(STATE), {}) or {}
    log = []
    _job(state, "scan", lambda: scanner.run(now=now, quiet=False), now, log)
    write_json(desk_path(STATE), state)
    return state


def main(argv=None):
    ap = argparse.ArgumentParser(description="Gas desk worker")
    ap.add_argument("cmd", choices=["desk", "scan", "all"])
    ap.add_argument("--pages", default=os.path.join(os.path.dirname(HERE), "docs"),
                    help="where to put the public war room page (default: docs/ next to scripts/)")
    ap.add_argument("--now", help="pretend the time is this UTC ISO time (testing)")
    ap.add_argument("--force", action="store_true", help="desk: refresh every desk now, not only what's due")
    a = ap.parse_args(argv)
    now = parse_iso(a.now) or utcnow()
    if a.cmd == "scan":
        scan(now)
    else:
        desk(force=(a.cmd == "all" or a.force), now=now, pages_dir=a.pages)
        if a.cmd == "all":
            scan(now)
            desk(now=now, pages_dir=a.pages)
    return 0


if __name__ == "__main__":
    sys.exit(main())
