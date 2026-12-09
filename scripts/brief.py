#!/usr/bin/env python3
"""Morning brief: weather + storage + positioning -> today's bias for natural gas.

  python3 brief.py             # use what the other desks saved
  python3 brief.py --refresh   # run weather, storage and positioning first, then the brief

Writes gas-desk/bias.json, which icc.py and risk.py read:
  "long"  -> only take long ICC setups today
  "short" -> only take short ICC setups today
  "none"  -> no clear edge: sit out or paper trade only
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk_common import (DeskError, desk_path, fmt_et, fmt_local, hours_since, iso,  # noqa: E402
                         minutes_to_eia, next_eia_release, ng_market_open, parse_iso, read_json,
                         utcnow, write_json)

STALE_HOURS = {"weather": 14, "storage": 24 * 8, "cot": 24 * 10}
BIAS_THRESHOLD = 2


def refresh(offline_dir=None, now=None):
    import cot
    import storage
    import weather
    jobs = [("weather", lambda: weather.run(offline_dir=offline_dir, now=now, quiet=True)),
            ("storage", lambda: storage.run(offline=os.path.join(offline_dir, "wngsr.json") if offline_dir else None,
                                            now=now, quiet=True)),
            ("positioning", lambda: cot.run(offline=os.path.join(offline_dir, "cot.json") if offline_dir else None,
                                            now=now, quiet=True))]
    for name, job in jobs:
        try:
            job()
        except (DeskError, ValueError, OSError) as e:
            print("  ! %s failed: %s" % (name, e), file=sys.stderr)


def _latest(name):
    st = read_json(desk_path(name + ".json")) or {}
    return st.get("latest")


def build(now=None):
    now = now or utcnow()
    w, s, c = _latest("weather"), _latest("storage"), _latest("cot")
    score, why, warn = 0, [], []
    for key, label, doc in (("weather", "Weather", w), ("storage", "Storage", s)):
        if not doc:
            warn.append("%s: no data yet" % label)
            continue
        age = hours_since(doc.get("fetched_utc"), now)
        if age is not None and age > STALE_HOURS[key]:
            warn.append("%s data is %.0f hours old: refresh it" % (label, age))
        score += int(doc.get("score", 0))
        why.extend("%s: %s" % (label, r) for r in doc.get("reasons", []))
    if c:
        crowd = c.get("crowding")
        if crowd == "crowded short" and score > 0:
            score += 1
            why.append("Positioning: funds crowded SHORT while the data turns bullish = squeeze fuel")
        elif crowd == "crowded long" and score < 0:
            score -= 1
            why.append("Positioning: funds crowded LONG while the data turns bearish = selling fuel")
        elif crowd == "crowded long" and score > 0:
            warn.append("Funds are already crowded long: take profits quicker, size smaller")
        elif crowd == "crowded short" and score < 0:
            warn.append("Funds are already crowded short: take profits quicker, size smaller")
        else:
            why.append("Positioning: %s" % "; ".join(c.get("notes", [])[:1]))
    else:
        warn.append("Positioning: no data yet")
    bias = "long" if score >= BIAS_THRESHOLD else "short" if score <= -BIAS_THRESHOLD else "none"
    m = minutes_to_eia(now)
    if -30 <= m <= 90:
        warn.append("EIA storage report %s: expect a jump, no new trades 30 min either side" %
                    ("in %d min" % m if m >= 0 else "was %d min ago" % -m))
    if not ng_market_open(now):
        warn.append("Natural gas futures are closed right now (weekend or the daily 5-6 pm New York break)")
    out = {"generated_utc": iso(now), "bias": bias, "score": score, "why": why, "warnings": warn,
           "next_eia_utc": iso(next_eia_release(now))}
    write_json(desk_path("bias.json"), out)
    # keep every call, so the paper trader can ask "what did the desk say at that moment?"
    hist = read_json(desk_path("bias_history.json"), []) or []
    if not hist or hist[-1].get("bias") != bias or hist[-1].get("score") != score or \
            (hours_since(hist[-1].get("generated_utc"), now) or 0) >= 1:
        hist.append({"generated_utc": iso(now), "bias": bias, "score": score})
    write_json(desk_path("bias_history.json"), hist[-3000:])
    return out


def report(b):
    now = parse_iso(b["generated_utc"])
    print("NANO GAS DESK - brief for %s" % fmt_local(now))
    label = {"long": "LONG SETUPS ONLY", "short": "SHORT SETUPS ONLY", "none": "NO CLEAR EDGE - sit out or paper only"}
    print("  Bias: %s   (score %+d, needs %+d either way)" % (label[b["bias"]], b["score"], BIAS_THRESHOLD))
    if b["why"]:
        print("  Why:")
        for r in b["why"]:
            print("   - " + r)
    if b["warnings"]:
        print("  Watch out:")
        for r in b["warnings"]:
            print("   ! " + r)
    nxt = parse_iso(b["next_eia_utc"])
    print("  Next EIA storage report: %s (%s)" % (fmt_local(nxt), fmt_et(nxt)))
    if b["bias"] == "long":
        print("  On TradingView: ICC strategy -> turn 'Take short setups' OFF.")
    elif b["bias"] == "short":
        print("  On TradingView: ICC strategy -> turn 'Take long setups' OFF.")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Natural gas morning brief")
    ap.add_argument("--refresh", action="store_true", help="run weather, storage and positioning first")
    ap.add_argument("--offline", help="fixtures folder for --refresh (testing)")
    ap.add_argument("--now", help="pretend the time is this UTC ISO time (testing)")
    a = ap.parse_args(argv)
    now = parse_iso(a.now) or utcnow()
    try:
        if a.refresh:
            refresh(a.offline, now)
        report(build(now))
    except (DeskError, OSError, ValueError) as e:
        print("brief: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
