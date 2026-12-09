#!/usr/bin/env python3
"""Market scanner: runs the ICC rules on ~550 markets and ranks where they work.

Markets: ~30 futures (energy, metals, grains, softs, meats, indices, bonds, bitcoin),
~18 currency pairs (including USD/NGN), and the S&P 500 stocks (the list is read from
Wikipedia each night; a built-in list of the 100 biggest is the fallback).

Testing thousands of things guarantees some look great by luck. So each market's last
60 days of 5-minute candles are split in two:
  discovery    - the older two thirds: where the rules must make money first
  confirmation - the newest third: data that "discovery" never saw, and that must agree
A market PASSES only if both halves made money (at least +0.15R per trade in discovery,
+0.10R in confirmation, with enough trades in each).

The luck check: the same signals are traded again in a RANDOM direction (coin flip) with
the same stop and target distances. However many markets pass with random direction is
roughly how many passes to expect from luck alone. ICC is only interesting where it
beats that.

  python3 scan.py run                    # the whole universe (about 10 minutes)
  python3 scan.py run --only futures     # futures | forex | stocks
  python3 scan.py run --symbols NG=F,CL=F,GC=F
  python3 scan.py show

Results: gas-desk/scan.json, and gas-desk/scan_history.json (one line per night, so
markets that pass night after night stand out from one-night wonders).
"""
import argparse
import os
import random
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import icc  # noqa: E402
from desk_common import DeskError, desk_path, http_get, iso, read_json, utcnow, write_json  # noqa: E402

FUTURES = [
    ("NG=F", "Natural gas"), ("CL=F", "Crude oil WTI"), ("BZ=F", "Brent crude"), ("HO=F", "Heating oil"),
    ("RB=F", "Gasoline"), ("GC=F", "Gold"), ("SI=F", "Silver"), ("HG=F", "Copper"), ("PL=F", "Platinum"),
    ("PA=F", "Palladium"), ("ZC=F", "Corn"), ("ZW=F", "Wheat"), ("KE=F", "KC wheat"), ("ZS=F", "Soybeans"),
    ("ZM=F", "Soybean meal"), ("ZL=F", "Soybean oil"), ("LE=F", "Live cattle"), ("HE=F", "Lean hogs"),
    ("GF=F", "Feeder cattle"), ("CC=F", "Cocoa"), ("KC=F", "Coffee"), ("SB=F", "Sugar"), ("CT=F", "Cotton"),
    ("ES=F", "S&P 500 e-mini"), ("NQ=F", "Nasdaq 100 e-mini"), ("YM=F", "Dow e-mini"), ("RTY=F", "Russell 2000"),
    ("ZB=F", "30-year bond"), ("ZN=F", "10-year note"), ("ZF=F", "5-year note"), ("ZT=F", "2-year note"),
    ("BTC=F", "Bitcoin (CME)"),
]
FOREX = [
    ("EURUSD=X", "EUR/USD"), ("GBPUSD=X", "GBP/USD"), ("USDJPY=X", "USD/JPY"), ("AUDUSD=X", "AUD/USD"),
    ("USDCAD=X", "USD/CAD"), ("USDCHF=X", "USD/CHF"), ("NZDUSD=X", "NZD/USD"), ("EURGBP=X", "EUR/GBP"),
    ("EURJPY=X", "EUR/JPY"), ("GBPJPY=X", "GBP/JPY"), ("AUDJPY=X", "AUD/JPY"), ("EURCHF=X", "EUR/CHF"),
    ("EURAUD=X", "EUR/AUD"), ("GBPCHF=X", "GBP/CHF"), ("CADJPY=X", "CAD/JPY"), ("USDZAR=X", "USD/ZAR"),
    ("USDMXN=X", "USD/MXN"), ("USDNGN=X", "USD/NGN"),
]
# Fallback: large US companies, used only if the S&P 500 list can't be read
BIG_STOCKS = (
    "AAPL MSFT NVDA AMZN GOOGL GOOG META BRK-B AVGO TSLA LLY JPM V UNH XOM MA JNJ PG HD COST ABBV MRK CVX "
    "WMT KO PEP BAC ADBE CRM NFLX AMD TMO ORCL MCD CSCO ACN ABT LIN DHR WFC DIS INTC TXN VZ CMCSA PM NKE "
    "AMGN NEE IBM QCOM HON UNP INTU CAT GE LOW SPGI BA AMAT GS RTX ISRG ELV PLD SBUX BLK MDT DE BKNG T "
    "MS LMT GILD SYK ADP MDLZ AXP TJX CVS MMC VRTX ADI REGN C SCHW CB MO ZTS PGR CI LRCX SO BSX DUK BMY "
    "EOG SLB COP OXY UPS FDX MU PANW").split()
SP500_URL = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
MIN_DISC, MIN_CONF = 10, 5
PASS_DISC, PASS_CONF = 0.15, 0.10


def sp500():
    try:
        html = http_get(SP500_URL, timeout=30)
        seg = html.split('id="constituents"', 1)[1].split("</table>", 1)[0]
        out = []
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", seg, flags=re.S)[1:]:
            cell = re.search(r"<td[^>]*>(.*?)</td>", row, flags=re.S)
            if not cell:
                continue
            sym = re.sub(r"<[^>]+>", "", cell.group(1)).strip().replace(".", "-")
            if re.fullmatch(r"[A-Z][A-Z0-9\-]{0,6}", sym):
                out.append(sym)
        if len(out) >= 400:
            return [(s, "") for s in out]
        print("  ! S&P 500 list looked wrong (%d names); using the built-in big-company list" % len(out),
              file=sys.stderr)
    except (DeskError, IndexError, ValueError) as e:
        print("  ! could not read the S&P 500 list (%s); using the built-in big-company list" % e, file=sys.stderr)
    return [(s, "") for s in BIG_STOCKS]


def universe(only=None):
    groups = []
    if only in (None, "futures"):
        groups += [(s, n, "futures") for s, n in FUTURES]
    if only in (None, "forex"):
        groups += [(s, n, "forex") for s, n in FOREX]
    if only in (None, "stocks"):
        groups += [(s, n, "stock") for s, n in sp500()]
    seen, out = set(), []
    for s, n, g in groups:
        if s not in seen:
            seen.add(s)
            out.append((s, n, g))
    return out


def _r_stats(trades):
    if not trades:
        return {"n": 0, "avg": None, "total": 0.0}
    rs = [t["r"] for t in trades]
    return {"n": len(rs), "avg": round(sum(rs) / len(rs), 3), "total": round(sum(rs), 2)}


def _passes(d, c):
    return (d["n"] >= MIN_DISC and c["n"] >= MIN_CONF and d["avg"] is not None and c["avg"] is not None
            and d["avg"] >= PASS_DISC and c["avg"] >= PASS_CONF)


def coin_flip(signals, seed):
    """Same entries and the same stop/target distances, but a random direction."""
    rng = random.Random(seed)
    out = []
    for s in signals:
        risk = abs(s["price"] - s["stop"])
        reward = abs(s["target"] - s["price"])
        side = rng.choice(["long", "short"])
        d = 1 if side == "long" else -1
        out.append(dict(s, side=side, stop=s["price"] - d * risk, target=s["price"] + d * reward))
    return out


def test_market(bars, p):
    signals, _, _, _ = icc.run_icc(bars, p)
    cut = bars[0][0] + (bars[-1][0] - bars[0][0]) * 2 // 3
    trades = icc.simulate(bars, [dict(s) for s in signals], p, ("long", "short"), None, 0)
    seed = sum(ord(ch) for ch in str(bars[-1][0]))
    rnd = icc.simulate(bars, coin_flip(signals, seed), p, ("long", "short"), None, 0)
    d = _r_stats([t for t in trades if t["entry_time"] < cut])
    c = _r_stats([t for t in trades if t["entry_time"] >= cut])
    rd = _r_stats([t for t in rnd if t["entry_time"] < cut])
    rc = _r_stats([t for t in rnd if t["entry_time"] >= cut])
    allst = icc.stats(trades)
    return {"trades": allst.get("trades", 0), "win_rate": allst.get("win_rate"), "avg_r": allst.get("avg_r"),
            "total_r": allst.get("total_r"), "pf": allst.get("profit_factor"), "max_dd": allst.get("max_drawdown_r"),
            "disc": d, "conf": c, "pass": _passes(d, c), "luck_pass": _passes(rd, rc),
            "split_utc": iso(icc.from_ts(cut))}


def run(only=None, symbols=None, offline_dir=None, pause=0.6, now=None, quiet=False, p=None):
    now = now or utcnow()
    p = p or icc.Params()
    if symbols:
        uni = [(s.strip(), "", "custom") for s in symbols.split(",") if s.strip()]
    elif offline_dir:
        uni = [(f[:-8].replace("_", "="), "", "test") for f in sorted(os.listdir(offline_dir)) if f.endswith(".json.gz")]
    else:
        uni = universe(only)
    rows, failed = [], []
    t0 = time.time()
    for k, (sym, name, group) in enumerate(uni):
        try:
            path = os.path.join(offline_dir, sym.replace("=", "_") + ".json.gz") if offline_dir else None
            bars, meta = icc.fetch_bars(sym, "5m", "60d", path, now)
            res = test_market(bars, p)
            res.update(symbol=sym, name=name or meta.get("shortName") or meta.get("longName") or "", group=group,
                       candles=len(bars), last_price=bars[-1][4])
            rows.append(res)
        except (DeskError, ValueError, KeyError, IndexError, OSError) as e:
            failed.append({"symbol": sym, "why": str(e)[:120]})
        if not quiet and (k + 1) % 50 == 0:
            print("  ... %d / %d markets (%.0fs)" % (k + 1, len(uni), time.time() - t0))
        if not offline_dir and pause:
            time.sleep(pause)
    passed = sorted([r for r in rows if r["pass"]], key=lambda r: -r["conf"]["avg"])
    luck = sum(1 for r in rows if r["luck_pass"])
    out = {"run_utc": iso(now), "tested": len(rows), "failed": len(failed), "failed_list": failed[:80],
           "passed": len(passed), "luck_passed": luck,
           "rules": {"swing": p.swing, "minor": p.minor, "correction": p.corr, "rr": p.rr, "interval": "5m"},
           "thresholds": {"discovery_avg_r": PASS_DISC, "confirmation_avg_r": PASS_CONF,
                          "min_discovery_trades": MIN_DISC, "min_confirmation_trades": MIN_CONF},
           "rows": sorted(rows, key=lambda r: -(r["conf"]["avg"] if r["conf"]["avg"] is not None else -99))}
    write_json(desk_path("scan.json"), out)
    hist = read_json(desk_path("scan_history.json"), []) or []
    hist.append({"run_utc": iso(now), "tested": len(rows), "passed": [r["symbol"] for r in passed], "luck_passed": luck})
    write_json(desk_path("scan_history.json"), hist[-120:])
    if not quiet:
        report(out, hist)
    return out


def repeat_winners(hist, last_n=5, min_hits=3):
    recent = hist[-last_n:]
    counts = {}
    for h in recent:
        for s in h.get("passed", []):
            counts[s] = counts.get(s, 0) + 1
    return sorted([(s, c) for s, c in counts.items() if c >= min_hits], key=lambda x: -x[1]), len(recent)


def report(out, hist=None):
    print("MARKET SCAN  %d markets tested (%d had no data)  rules: ICC 5m, %.0fR target" % (
        out["tested"], out["failed"], out["rules"]["rr"]))
    print("  Passed discovery AND confirmation: %d    random-direction passes (luck level): %d" % (
        out["passed"], out["luck_passed"]))
    top = [r for r in out["rows"] if r["pass"]][:15]
    if top:
        print("  %-10s %-22s %7s %9s %9s %7s" % ("Market", "Name", "Trades", "Disc avg", "Conf avg", "PF"))
        for r in top:
            print("  %-10s %-22s %7d %+8.2fR %+8.2fR %7s" % (r["symbol"], (r["name"] or "")[:22], r["trades"],
                                                         r["disc"]["avg"], r["conf"]["avg"],
                                                         "%.2f" % r["pf"] if r["pf"] else "-"))
    if out["passed"] <= max(1, out["luck_passed"]) * 1.5:
        print("  Verdict: about as many passes as luck would give. Treat every name above with suspicion.")
    else:
        print("  Verdict: more passes than luck alone would give. Watch which names keep passing night after night.")
    if hist:
        rw, n = repeat_winners(hist)
        if rw:
            print("  Passed in 3+ of the last %d scans: %s" % (n, ", ".join("%s (%d)" % x for x in rw)))


def main(argv=None):
    ap = argparse.ArgumentParser(description="ICC market scanner")
    ap.add_argument("cmd", nargs="?", default="run", choices=["run", "show"])
    ap.add_argument("--only", choices=["futures", "forex", "stocks"])
    ap.add_argument("--symbols", help="comma-separated Yahoo symbols instead of the universe")
    ap.add_argument("--pause", type=float, default=0.6, help="seconds between markets (be polite to Yahoo)")
    ap.add_argument("--offline", help="folder of saved <symbol>.json.gz charts (testing)")
    ap.add_argument("--now")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "show":
            out = read_json(desk_path("scan.json"))
            if not out:
                raise DeskError("no scan yet: run 'scan.py run'")
            report(out, read_json(desk_path("scan_history.json"), []))
        else:
            from desk_common import parse_iso
            run(a.only, a.symbols, a.offline, a.pause, parse_iso(a.now))
    except (DeskError, OSError, ValueError) as e:
        print("scan: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
