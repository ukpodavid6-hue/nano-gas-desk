#!/usr/bin/env python3
"""Risk desk: size the trade in contracts, check it against your rules, keep a paper journal.

  python3 risk.py init                 # create gas-desk/config.json (edit it once)
  python3 risk.py check                # PASS or BLOCK the saved plan, with the reasons
  python3 risk.py journal add          # record the PASSed ticket as a paper trade
  python3 risk.py journal close 3 --exit 4.312
  python3 risk.py journal list
  python3 risk.py journal stats

This never places an order. Paper trading only: you place real orders yourself,
at your broker, if and when your paper results earn it.
"""
import argparse
import datetime as dt
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk_common import (CONTRACTS, DeskError, desk_path, fmt_local, hours_since, iso, minutes_to_eia,  # noqa: E402
                         ng_market_open, parse_iso, read_json, utcnow, write_json)

DEFAULT_CONFIG = {
    "account_usd": 1000,
    "max_loss_usd": 20,
    "contract": "MNG",
    "point_value": None,
    "max_contracts": 2,
    "daily_loss_limit_usd": 40,
    "min_rr": 1.5,
    "eia_blackout_minutes": 30,
    "require_bias": True,
    "plan_max_age_minutes": 60,
    "_help": {
        "contract": "MNG = micro ($1 per 0.001 move, $1,000 per $1.00), QG = e-mini, NG = full size, or CFD",
        "point_value": "only for contract CFD: dollars your broker pays per $1.00 move for 1 lot",
        "max_loss_usd": "the most you will lose on one trade if the stop fills at its price",
        "require_bias": "true = only trade in the direction of today's brief"
    }
}


def load_config():
    path = desk_path("config.json")
    cfg = read_json(path)
    if cfg is None:
        write_json(path, DEFAULT_CONFIG)
        cfg = dict(DEFAULT_CONFIG)
        print("(created %s with starter settings: edit it to match your account)" % path)
    merged = dict(DEFAULT_CONFIG)
    merged.update(cfg)
    return merged


def point_value(cfg):
    c = str(cfg.get("contract", "MNG")).upper()
    if c in CONTRACTS:
        return CONTRACTS[c]["point_value"], CONTRACTS[c]["name"]
    if c == "CFD":
        pv = cfg.get("point_value")
        if not pv:
            raise DeskError("config: contract CFD needs point_value (your broker's dollars per $1.00 move per lot)")
        return float(pv), "CFD (point value %s)" % pv
    raise DeskError("config: unknown contract %r (use MNG, QG, NG or CFD)" % c)


def size(plan, cfg):
    pv, name = point_value(cfg)
    risk_unit = abs(float(plan["entry"]) - float(plan["stop"]))
    reward_unit = abs(float(plan["target"]) - float(plan["entry"]))
    per_contract = risk_unit * pv
    n = int(math.floor(float(cfg["max_loss_usd"]) / per_contract)) if per_contract > 0 else 0
    n = min(n, int(cfg["max_contracts"]))
    return {"contract": name, "point_value": pv, "risk_per_contract_usd": round(per_contract, 2),
            "contracts": n, "risk_usd": round(n * per_contract, 2), "reward_usd": round(n * reward_unit * pv, 2),
            "rr": round(reward_unit / risk_unit, 2) if risk_unit else None}


def today_losses(journal, now):
    today = now.replace(tzinfo=dt.timezone.utc).astimezone().date()
    total = 0.0
    for t in journal.get("trades", []):
        if t.get("status") == "closed" and t.get("pnl_usd", 0) < 0:
            closed = parse_iso(t.get("closed_utc"))
            if closed and closed.replace(tzinfo=dt.timezone.utc).astimezone().date() == today:
                total += t["pnl_usd"]
    return total


def check(now=None, quiet=False):
    now = now or utcnow()
    cfg = load_config()
    plan = read_json(desk_path("plan.json"))
    if not plan:
        raise DeskError("no plan saved: run 'icc.py check' when a setup fires")
    s = size(plan, cfg)
    block, ok = [], []
    side, entry, stop, target = plan["side"], float(plan["entry"]), float(plan["stop"]), float(plan["target"])
    if (side == "long" and not stop < entry < target) or (side == "short" and not target < entry < stop):
        block.append("stop/target are on the wrong side of the entry")
    age_min = (hours_since(plan.get("signal_time_utc") or plan.get("created_utc"), now) or 0) * 60
    if age_min > float(cfg["plan_max_age_minutes"]):
        block.append("the signal is %.0f minutes old: price has moved on, wait for the next one" % age_min)
    if s["rr"] is not None and s["rr"] < float(cfg["min_rr"]):
        block.append("reward:risk %.2f is below your minimum %.2f" % (s["rr"], float(cfg["min_rr"])))
    else:
        ok.append("reward:risk %.2f" % s["rr"])
    if s["contracts"] < 1:
        block.append("even 1 contract risks $%.2f, more than your max loss $%.2f: skip it or use a smaller contract" % (
            s["risk_per_contract_usd"], float(cfg["max_loss_usd"])))
    else:
        ok.append("%d contract(s) risk $%.2f (max $%.2f)" % (s["contracts"], s["risk_usd"], float(cfg["max_loss_usd"])))
    if cfg.get("require_bias"):
        b = read_json(desk_path("bias.json"))
        age = hours_since(b.get("generated_utc"), now) if b else None
        if not b or age is None or age > 24:
            block.append("no fresh desk bias: run brief.py first")
        elif b["bias"] == "none":
            block.append("today's brief says NO CLEAR EDGE: sit this one out")
        elif b["bias"] != side:
            block.append("today's brief says %s only, this is a %s" % (b["bias"].upper(), side))
        else:
            ok.append("matches today's %s bias" % b["bias"])
    m = minutes_to_eia(now)
    if abs(m) <= float(cfg["eia_blackout_minutes"]):
        block.append("EIA storage report %s: no new trades within %d minutes of it" % (
            "in %d min" % m if m >= 0 else "%d min ago" % -m, int(cfg["eia_blackout_minutes"])))
    if not ng_market_open(now):
        block.append("natural gas futures are closed right now")
    journal = read_json(desk_path("journal.json"), {"trades": []})
    lost = today_losses(journal, now)
    if lost <= -float(cfg["daily_loss_limit_usd"]):
        block.append("you've lost $%.2f today, at your daily limit $%.2f: done for today" % (
            -lost, float(cfg["daily_loss_limit_usd"])))
    if any(t.get("status") == "open" for t in journal.get("trades", [])):
        block.append("a paper trade is still open: one at a time")
    verdict = "BLOCK" if block else "PASS"
    ticket = {"checked_utc": iso(now), "verdict": verdict, "side": side, "entry": entry, "stop": stop,
              "target": target, "sizing": s, "blocks": block, "passes": ok, "symbol": plan.get("symbol"),
              "replay": plan.get("replay")}
    write_json(desk_path("ticket.json"), ticket)
    if not quiet:
        print("RISK CHECK  %s %s  entry %.3f  stop %.3f  target %.3f" % (verdict, side.upper(), entry, stop, target))
        print("  Size: %d x %s  ->  risk $%.2f, reward $%.2f" % (s["contracts"], s["contract"], s["risk_usd"],
                                                               s["reward_usd"]))
        for r in ok:
            print("   + " + r)
        for r in block:
            print("   x " + r)
        if plan.get("replay"):
            rp = plan["replay"]
            print("  Time machine: target first %.1f%%, stop first %.1f%%, expected %+.2fR" % (
                rp["target_first_pct"], rp["stop_first_pct"], rp["expected_r"]))
        if verdict == "PASS":
            print("  PASS. Record it with 'risk.py journal add'. Paper first: this places no order.")
    return ticket


def journal_cmd(a, now):
    path = desk_path("journal.json")
    j = read_json(path, {"trades": []})
    trades = j.setdefault("trades", [])
    if a.action == "add":
        t = read_json(desk_path("ticket.json"))
        if not t or t.get("verdict") != "PASS":
            raise DeskError("no PASSed ticket: run 'risk.py check' first")
        if any(x.get("status") == "open" for x in trades):
            raise DeskError("a paper trade is already open: close it first")
        new = {"id": (max([x["id"] for x in trades]) + 1) if trades else 1, "opened_utc": iso(now),
               "side": t["side"], "entry": t["entry"], "stop": t["stop"], "target": t["target"],
               "contracts": t["sizing"]["contracts"], "point_value": t["sizing"]["point_value"],
               "risk_usd": t["sizing"]["risk_usd"], "status": "open"}
        trades.append(new)
        write_json(path, j)
        print("Paper trade #%d opened: %s %d @ %.3f, stop %.3f, target %.3f" % (
            new["id"], new["side"].upper(), new["contracts"], new["entry"], new["stop"], new["target"]))
    elif a.action == "close":
        if a.id is None or a.exit is None:
            raise DeskError("usage: journal close <id> --exit <price>")
        t = next((x for x in trades if x["id"] == a.id), None)
        if not t or t["status"] != "open":
            raise DeskError("no open paper trade #%s" % a.id)
        d = 1 if t["side"] == "long" else -1
        pnl = (a.exit - t["entry"]) * d * t["contracts"] * t["point_value"]
        risk = abs(t["entry"] - t["stop"])
        t.update(status="closed", exit=a.exit, closed_utc=iso(now), pnl_usd=round(pnl, 2),
                 r=round((a.exit - t["entry"]) * d / risk, 2) if risk else None)
        write_json(path, j)
        print("Paper trade #%d closed at %.3f: %+.2f USD (%+.2fR)" % (t["id"], a.exit, t["pnl_usd"], t["r"] or 0))
    elif a.action == "list":
        if not trades:
            print("No paper trades yet.")
        for t in trades[-20:]:
            opened = parse_iso(t["opened_utc"])
            res = ("%+.2f USD (%+.2fR)" % (t["pnl_usd"], t["r"] or 0)) if t["status"] == "closed" else "OPEN"
            print("  #%-3d %s  %-5s %d @ %.3f  stop %.3f  target %.3f  %s" % (
                t["id"], fmt_local(opened), t["side"], t["contracts"], t["entry"], t["stop"], t["target"], res))
    else:
        closed = [t for t in trades if t["status"] == "closed"]
        if not closed:
            print("No closed paper trades yet.")
            return
        rs = [t["r"] or 0 for t in closed]
        pnl = sum(t["pnl_usd"] for t in closed)
        wins = sum(1 for r in rs if r > 0)
        print("PAPER RESULTS: %d trades, %d wins (%.0f%%), avg %+.2fR, total %+.2f USD" % (
            len(closed), wins, 100.0 * wins / len(closed), sum(rs) / len(rs), pnl))
        if len(closed) < 30:
            print("  Under 30 trades: keep going before you judge it.")
        elif sum(rs) / len(rs) > 0.1:
            print("  Positive so far. Keep the same rules a while longer before any real money.")
        else:
            print("  Not positive yet. Don't go live; adjust or keep paper trading.")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Risk desk for natural gas")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("init")
    c = sub.add_parser("check")
    c.add_argument("--now")
    j = sub.add_parser("journal")
    j.add_argument("action", choices=["add", "close", "list", "stats"])
    j.add_argument("id", nargs="?", type=int)
    j.add_argument("--exit", type=float)
    j.add_argument("--now")
    a = ap.parse_args(argv)
    try:
        now = parse_iso(getattr(a, "now", None)) or utcnow()
        if a.cmd == "init":
            cfg = load_config()
            print("Config: %s" % desk_path("config.json"))
            for k, v in cfg.items():
                if not k.startswith("_"):
                    print("  %-22s %s" % (k, v))
        elif a.cmd == "journal":
            journal_cmd(a, now)
        else:
            check(now)
    except (DeskError, OSError, ValueError, KeyError) as e:
        print("risk: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
