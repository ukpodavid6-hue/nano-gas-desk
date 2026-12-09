#!/usr/bin/env python3
"""The markets the desk has a brain for, and the free data feeds those brains read.

Each market lists: the Yahoo symbol traded on paper, its CFTC report and contract code
(fund positioning), its smallest common contract (so risk can be shown in dollars),
and the clues ("drivers") its brain uses. Natural gas keeps its own, richer brain
(weather.py + storage.py + cot.py -> brief.py); the rest are built in brains.py.
"""
import csv
import datetime as dt
import io
import json
import os
import re
import sys
import time
import urllib.parse
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk_common import DeskError, desk_path, http_get, iso, read_json, utcnow, write_json  # noqa: E402

MARKETS = {
    "NG": {"name": "Natural gas", "symbol": "NG=F", "unit": "$/MMBtu", "decimals": 3,
           "micro": {"name": "MNG micro (1,000 MMBtu)", "usd_per_point": 1000.0}, "brain": "gas"},
    "CL": {"name": "Crude oil (WTI)", "symbol": "CL=F", "unit": "$/barrel", "decimals": 2,
           "cot": ("disagg", "067651", "WTI"), "micro": {"name": "MCL micro (100 bbl)", "usd_per_point": 100.0},
           "drivers": ["crude_stocks", "trend", "cot"]},
    "GC": {"name": "Gold", "symbol": "GC=F", "unit": "$/oz", "decimals": 1,
           "cot": ("disagg", "088691", "GOLD"), "micro": {"name": "MGC micro (10 oz)", "usd_per_point": 10.0},
           "drivers": ["real_yield", "dollar", "trend", "cot"]},
    "EURUSD": {"name": "EUR/USD", "symbol": "EURUSD=X", "unit": "dollars per euro", "decimals": 5,
               "cot": ("tff", "099741", "EURO FX"), "micro": {"name": "micro lot (1,000 EUR)", "usd_per_point": 1000.0},
               "drivers": ["rate_gap", "trend", "cot"]},
    "NQ": {"name": "Nasdaq 100", "symbol": "NQ=F", "unit": "index points", "decimals": 2,
           "cot": ("tff", "209742", "NASDAQ"), "micro": {"name": "MNQ micro ($2 a point)", "usd_per_point": 2.0},
           "drivers": ["vix", "yields", "trend", "cot"]},
    "ZC": {"name": "Corn", "symbol": "ZC=F", "unit": "cents/bushel", "decimals": 2,
           "cot": ("disagg", "002602", "CORN"), "micro": {"name": "XC mini (1,000 bu)", "usd_per_point": 10.0},
           "drivers": ["crop:corn", "trend", "cot"]},
    "ZS": {"name": "Soybeans", "symbol": "ZS=F", "unit": "cents/bushel", "decimals": 2,
           "cot": ("disagg", "005602", "SOYBEANS"), "micro": {"name": "XK mini (1,000 bu)", "usd_per_point": 10.0},
           "drivers": ["crop:soy", "trend", "cot"]},
    "ZW": {"name": "Wheat", "symbol": "ZW=F", "unit": "cents/bushel", "decimals": 2,
           "cot": ("disagg", "001602", "WHEAT-SRW"), "micro": {"name": "XW mini (1,000 bu)", "usd_per_point": 10.0},
           "drivers": ["crop:wheat", "trend", "cot"]},
}

# Growing regions: (name, [(lat, lon), ...], crops, months when weather there moves prices)
CROP_REGIONS = [
    ("US Corn Belt", [(41.59, -93.62), (40.12, -88.24), (40.81, -96.68), (39.77, -86.16)], ("corn", "soy"), (6, 7, 8)),
    ("Brazil soy belt", [(-12.55, -55.71), (-17.80, -50.93), (-24.96, -53.46)], ("soy",), (11, 12, 1, 2)),
    ("Argentina pampas", [(-32.95, -60.66), (-31.42, -64.18), (-33.89, -60.57)], ("soy", "corn"), (12, 1, 2, 3)),
    ("US Plains wheat", [(37.69, -97.34), (37.75, -100.02), (35.47, -97.52)], ("wheat",), (3, 4, 5)),
    ("Black Sea wheat", [(45.04, 38.98), (47.23, 39.72), (51.53, 46.03)], ("wheat",), (4, 5, 6)),
]


def state_file(market, base):
    """Per-market file names; natural gas keeps its original names."""
    return base + ".json" if market == "NG" else "%s_%s.json" % (base, market)


# ─── Daily prices (Yahoo) ────────────────────────────────────────────────────────
def daily_closes(symbol, rng="1y"):
    import icc
    bars, meta = icc.fetch_bars(symbol, "1d", rng, None, None, min_bars=60)
    return [(icc.from_ts(b[0]).date().isoformat(), b[4]) for b in bars], meta


# ─── FRED (US Federal Reserve data, CSV, no key) ─────────────────────────────────
def fred(series, days=400):
    start = (utcnow().date() - dt.timedelta(days=days)).isoformat()
    text = http_get("https://fred.stlouisfed.org/graph/fredgraph.csv?" +
                    urllib.parse.urlencode({"id": series, "cosd": start}), timeout=60)
    out = []
    for row in csv.reader(io.StringIO(text)):
        if len(row) >= 2 and re.match(r"\d{4}-\d{2}-\d{2}$", row[0]):
            try:
                out.append((row[0], float(row[1])))
            except ValueError:
                continue                                   # FRED writes "." for missing days
    if len(out) < 20:
        raise DeskError("FRED %s returned too little data" % series)
    return out


# ─── ECB (euro area 2-year government yield, AAA curve) ──────────────────────────
ECB_2Y = "https://data-api.ecb.europa.eu/service/data/YC/B.U2.EUR.4F.G_N_A.SV_C_YM.SR_2Y"


def ecb_2y(days=400):
    start = (utcnow().date() - dt.timedelta(days=days)).isoformat()
    text = http_get(ECB_2Y + "?" + urllib.parse.urlencode({"format": "csvdata", "startPeriod": start}),
                    headers={"Accept": "text/csv"}, timeout=60)
    rows = list(csv.DictReader(io.StringIO(text)))
    out = []
    for r in rows:
        try:
            out.append((r["TIME_PERIOD"][:10], float(r["OBS_VALUE"])))
        except (KeyError, TypeError, ValueError):
            continue
    if len(out) < 20:
        raise DeskError("ECB 2-year yield returned too little data")
    return sorted(out)


# ─── EIA weekly crude oil stocks (excluding the strategic reserve) ───────────────
EIA_CRUDE = "https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=pet&s=wcestus1&f=w"


def crude_stocks():
    import storage_forecast
    lv = storage_forecast.parse_history_html(http_get(EIA_CRUDE, timeout=60))
    if len(lv) < 300:
        raise DeskError("EIA crude stocks history came back too short (%d weeks)" % len(lv))
    return lv


# ─── CFTC positioning for any contract ───────────────────────────────────────────
CFTC_FILES = {"disagg": "https://www.cftc.gov/files/dea/history/fut_disagg_txt_%d.zip",
              "tff": "https://www.cftc.gov/files/dea/history/fut_fin_txt_%d.zip"}
CFTC_SIDE = {"disagg": ("m_money_positions_long_all", "m_money_positions_short_all", "managed money"),
             "tff": ("lev_money_positions_long_all", "lev_money_positions_short_all", "leveraged funds")}


def _norm(k):
    return re.sub(r"[^a-z0-9]+", "_", str(k).strip().lower()).strip("_")


def _cftc_year(report, year, wanted):
    """Rows for the wanted contract codes from one CFTC yearly file."""
    blob = http_get(CFTC_FILES[report] % year, binary=True, timeout=120)
    longk, shortk, _ = CFTC_SIDE[report]
    out = {c: [] for c, _ in wanted}
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        for name in z.namelist():
            if not name.lower().endswith((".txt", ".csv")):
                continue
            for raw in csv.DictReader(io.StringIO(z.read(name).decode("utf-8", "replace"))):
                row = {_norm(k): (v or "").strip() for k, v in raw.items()}
                code = row.get("cftc_contract_market_code", "").strip('"')
                mkt = row.get("market_and_exchange_names", "").upper()
                for c, name_hint in wanted:
                    if code == c or (not code and name_hint and mkt.startswith(name_hint)):
                        try:
                            out[c].append({"date": row["report_date_as_yyyy_mm_dd"][:10],
                                           "long": float(row[longk].replace(",", "")),
                                           "short": float(row[shortk].replace(",", ""))})
                        except (KeyError, ValueError):
                            pass
    return out


def cftc_positions(report, codes, now=None):
    """{code: [{date, long, short, net}]} for 3+ years. Finished years are cached."""
    now = now or utcnow()
    cache_path = desk_path("cftc_cache_%s.json" % report)
    cache = read_json(cache_path, {}) or {}
    years = [now.year - 3, now.year - 2, now.year - 1, now.year]
    result = {c: {} for c, _ in codes}
    for y in years:
        need = [(c, h) for c, h in codes if not (y < now.year and "%s:%d" % (c, y) in cache)]
        got = {}
        if need:
            try:
                got = _cftc_year(report, y, need)
            except (DeskError, zipfile.BadZipFile) as e:
                print("  ! CFTC %s %d: %s" % (report, y, e), file=sys.stderr)
            time.sleep(0.5)
        for c, _ in codes:
            key = "%s:%d" % (c, y)
            rows = got.get(c) if c in got else cache.get(key, [])
            if y < now.year and c in got and got[c]:
                cache[key] = got[c]
            for r in rows or []:
                result[c][r["date"]] = r
    write_json(cache_path, cache)
    out = {}
    for c in result:
        rows = [result[c][d] for d in sorted(result[c])]
        for r in rows:
            r["net"] = r["long"] - r["short"]
        out[c] = rows
    return out


# ─── Crop-region weather (Open-Meteo) ────────────────────────────────────────────
def _om_points(points, extra, archive=False):
    q = {"latitude": ",".join("%.2f" % p[0] for p in points), "longitude": ",".join("%.2f" % p[1] for p in points),
         "daily": "temperature_2m_mean,precipitation_sum", "timezone": "UTC"}
    q.update(extra)
    host = "https://archive-api.open-meteo.com/v1/archive?" if archive else "https://api.open-meteo.com/v1/forecast?"
    res = json.loads(http_get(host + urllib.parse.urlencode(q), timeout=120))
    return res if isinstance(res, list) else [res]


def _avg_by_day(results):
    """Average temperature and precipitation across a region's points, by date."""
    acc = {}
    for r in results:
        d = r.get("daily") or {}
        for i, day in enumerate(d.get("time") or []):
            t = (d.get("temperature_2m_mean") or [None])[i] if i < len(d.get("temperature_2m_mean") or []) else None
            p = (d.get("precipitation_sum") or [None])[i] if i < len(d.get("precipitation_sum") or []) else None
            if t is None or p is None:
                continue
            a = acc.setdefault(day, [0.0, 0.0, 0])
            a[0] += t
            a[1] += p
            a[2] += 1
    return {d: {"t": a[0] / a[2], "p": a[1] / a[2]} for d, a in acc.items() if a[2]}


def crop_region_outlook(region, now=None, years=5):
    """Next 14 days vs the same dates in the last `years` years: % of normal rain, temperature gap (C)."""
    name, points, _, _ = region
    now = now or utcnow()
    cache_path = desk_path("crop_normals.json")
    cache = read_json(cache_path, {}) or {}
    norm = cache.get(name)
    if not norm or (now - dt.datetime.fromisoformat(norm["built_utc"].rstrip("Z"))).days > 180:
        end = dt.date(now.year - 1, 12, 31)
        start = dt.date(end.year - years + 1, 1, 1)
        days = _avg_by_day(_om_points(points, {"start_date": start.isoformat(), "end_date": end.isoformat()},
                                      archive=True))
        by = {}
        for d, v in days.items():
            b = by.setdefault(d[5:], [0.0, 0.0, 0])
            b[0] += v["t"]
            b[1] += v["p"]
            b[2] += 1
        norm = {"built_utc": iso(now), "by_mmdd": {k: [round(t / n, 2), round(p / n, 2)] for k, (t, p, n) in by.items()}}
        cache[name] = norm
        write_json(cache_path, cache)
    fc = _avg_by_day(_om_points(points, {"forecast_days": "16"}))
    days = sorted(fc)[1:15]
    if len(days) < 7:
        raise DeskError("too few forecast days for %s" % name)
    rain = sum(fc[d]["p"] for d in days)
    rain_n = sum(norm["by_mmdd"].get(d[5:], [0, 0])[1] for d in days)
    temp_gap = sum(fc[d]["t"] - norm["by_mmdd"].get(d[5:], [fc[d]["t"], 0])[0] for d in days) / len(days)
    return {"region": name, "days": len(days), "rain_mm": round(rain, 1), "normal_rain_mm": round(rain_n, 1),
            "rain_pct": round(100.0 * rain / rain_n, 0) if rain_n > 0.5 else None, "temp_gap_c": round(temp_gap, 1)}
