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

def _fut(sector, name, symbol, unit, decimals, cot, micro, usd_pp, drivers, events=None):
    m = {"sector": sector, "name": name, "symbol": symbol, "unit": unit, "decimals": decimals,
         "micro": {"name": micro, "usd_per_point": usd_pp}, "drivers": drivers}
    if cot:
        m["cot"] = cot
    if events:
        m["events"] = events
    return m


D, T = "disagg", "tff"
PET = ["eia_pet"]          # no new trades 30 min either side of Wednesday's EIA petroleum report
MARKETS = {
    "NG": {"sector": "Energy", "name": "Natural gas", "symbol": "NG=F", "unit": "$/MMBtu", "decimals": 3,
           "micro": {"name": "MNG micro (1,000 MMBtu)", "usd_per_point": 1000.0}, "brain": "gas", "events": ["eia_gas"]},
    # Energy
    "CL": _fut("Energy", "Crude oil (WTI)", "CL=F", "$/barrel", 2, (D, "067651", "WTI"), "MCL micro (100 bbl)", 100.0,
               ["stocks:crude", "trend", "cot"], PET),
    "BZ": _fut("Energy", "Brent crude", "BZ=F", "$/barrel", 2, (D, "06765T", "BRENT"), "BZ (1,000 bbl)", 1000.0,
               ["stocks:crude", "trend", "cot"], PET),
    "HO": _fut("Energy", "Heating oil (diesel)", "HO=F", "$/gallon", 4, (D, "022651", "NY HARBOR ULSD"),
               "HO (42,000 gal)", 42000.0, ["stocks:distillate", "trend", "cot"], PET),
    "RB": _fut("Energy", "Gasoline (RBOB)", "RB=F", "$/gallon", 4, (D, "111659", "GASOLINE RBOB"),
               "RB (42,000 gal)", 42000.0, ["stocks:gasoline", "trend", "cot"], PET),
    # Metals
    "GC": _fut("Metals", "Gold", "GC=F", "$/oz", 1, (D, "088691", "GOLD"), "MGC micro (10 oz)", 10.0,
               ["real_yield", "dollar", "trend", "cot"]),
    "SI": _fut("Metals", "Silver", "SI=F", "$/oz", 3, (D, "084691", "SILVER"), "SIL micro (1,000 oz)", 1000.0,
               ["real_yield", "dollar", "trend", "cot"]),
    "HG": _fut("Metals", "Copper", "HG=F", "$/lb", 4, (D, "085692", "COPPER"), "MHG micro (2,500 lb)", 2500.0,
               ["dollar", "vix", "trend", "cot"]),
    "PL": _fut("Metals", "Platinum", "PL=F", "$/oz", 1, (D, "076651", "PLATINUM"), "PL (50 oz)", 50.0,
               ["real_yield", "dollar", "trend", "cot"]),
    "PA": _fut("Metals", "Palladium", "PA=F", "$/oz", 1, (D, "075651", "PALLADIUM"), "PA (100 oz)", 100.0,
               ["dollar", "trend", "cot"]),
    # Grains
    "ZC": _fut("Grains", "Corn", "ZC=F", "cents/bushel", 2, (D, "002602", "CORN"), "XC mini (1,000 bu)", 10.0,
               ["crop:corn", "trend", "cot"]),
    "ZS": _fut("Grains", "Soybeans", "ZS=F", "cents/bushel", 2, (D, "005602", "SOYBEANS"), "XK mini (1,000 bu)", 10.0,
               ["crop:soy", "trend", "cot"]),
    "ZW": _fut("Grains", "Wheat (Chicago)", "ZW=F", "cents/bushel", 2, (D, "001602", "WHEAT-SRW"),
               "XW mini (1,000 bu)", 10.0, ["crop:wheat", "trend", "cot"]),
    "KE": _fut("Grains", "Wheat (Kansas City)", "KE=F", "cents/bushel", 2, (D, "001612", "WHEAT-HRW"),
               "KE (5,000 bu)", 50.0, ["crop:wheat", "trend", "cot"]),
    "ZM": _fut("Grains", "Soybean meal", "ZM=F", "$/short ton", 1, (D, "026603", "SOYBEAN MEAL"), "ZM (100 tons)",
               100.0, ["crop:soy", "trend", "cot"]),
    "ZL": _fut("Grains", "Soybean oil", "ZL=F", "cents/lb", 2, (D, "007601", "SOYBEAN OIL"), "ZL (60,000 lb)", 600.0,
               ["crop:soy", "trend", "cot"]),
    # Softs
    "KC": _fut("Softs", "Coffee", "KC=F", "cents/lb", 2, (D, "083731", "COFFEE C"), "KC (37,500 lb)", 375.0,
               ["crop:coffee", "trend", "cot"]),
    "SB": _fut("Softs", "Sugar", "SB=F", "cents/lb", 2, (D, "080732", "SUGAR NO. 11"), "SB (112,000 lb)", 1120.0,
               ["crop:sugar", "trend", "cot"]),
    "CC": _fut("Softs", "Cocoa", "CC=F", "$/tonne", 0, (D, "073732", "COCOA"), "CC (10 tonnes)", 10.0,
               ["crop:cocoa", "trend", "cot"]),
    "CT": _fut("Softs", "Cotton", "CT=F", "cents/lb", 2, (D, "033661", "COTTON NO. 2"), "CT (50,000 lb)", 500.0,
               ["crop:cotton", "trend", "cot"]),
    # Livestock
    "LE": _fut("Livestock", "Live cattle", "LE=F", "cents/lb", 3, (D, "057642", "LIVE CATTLE"), "LE (40,000 lb)",
               400.0, ["trend", "cot"]),
    "GF": _fut("Livestock", "Feeder cattle", "GF=F", "cents/lb", 3, (D, "061641", "FEEDER CATTLE"), "GF (50,000 lb)",
               500.0, ["feed", "trend", "cot"]),
    "HE": _fut("Livestock", "Lean hogs", "HE=F", "cents/lb", 3, (D, "054642", "LEAN HOGS"), "HE (40,000 lb)", 400.0,
               ["feed", "trend", "cot"]),
    # Stock indices
    "ES": _fut("Indices", "S&P 500", "ES=F", "index points", 2, (T, "13874A", "E-MINI S&P 500"), "MES micro ($5 a point)",
               5.0, ["vix", "yields", "trend", "cot"]),
    "NQ": _fut("Indices", "Nasdaq 100", "NQ=F", "index points", 2, (T, "209742", "NASDAQ MINI"), "MNQ micro ($2 a point)",
               2.0, ["vix", "yields", "trend", "cot"]),
    "YM": _fut("Indices", "Dow Jones", "YM=F", "index points", 0, (T, "124603", "DJIA"), "MYM micro ($0.50 a point)",
               0.5, ["vix", "yields", "trend", "cot"]),
    "RTY": _fut("Indices", "Russell 2000", "RTY=F", "index points", 1, (T, "239742", "RUSSELL E-MINI"),
                "M2K micro ($5 a point)", 5.0, ["vix", "yields", "trend", "cot"]),
    # US government bonds (price goes up when yields fall)
    "ZB": _fut("Bonds", "30-year T-bond", "ZB=F", "points", 3, (T, "020601", "UST BOND"), "ZB ($1,000 a point)", 1000.0,
               ["fed_path", "inflation", "haven", "trend", "cot"]),
    "ZN": _fut("Bonds", "10-year T-note", "ZN=F", "points", 3, (T, "043602", "UST 10Y NOTE"), "ZN ($1,000 a point)",
               1000.0, ["fed_path", "inflation", "haven", "trend", "cot"]),
    "ZF": _fut("Bonds", "5-year T-note", "ZF=F", "points", 3, (T, "044601", "UST 5Y NOTE"), "ZF ($1,000 a point)",
               1000.0, ["fed_path", "inflation", "haven", "trend", "cot"]),
    "ZT": _fut("Bonds", "2-year T-note", "ZT=F", "points", 3, (T, "042601", "UST 2Y NOTE"), "ZT ($2,000 a point)",
               2000.0, ["fed_path", "inflation", "haven", "trend", "cot"]),
    # Crypto
    "BTC": _fut("Crypto", "Bitcoin (CME)", "BTC=F", "$", 0, (T, "133741", "BITCOIN"), "MBT micro (0.1 BTC)", 0.1,
                ["vix", "dollar", "trend", "cot"]),
}

# ─── Currencies ───────────────────────────────────────────────────────────────────
# CFTC futures per currency (all priced in dollars per unit of that currency)
FX_COT = {"EUR": ("099741", "EURO FX"), "GBP": ("096742", "BRITISH POUND"), "JPY": ("097741", "JAPANESE YEN"),
          "CHF": ("092741", "SWISS FRANC"), "CAD": ("090741", "CANADIAN DOLLAR"), "AUD": ("232741", "AUSTRALIAN DOLLAR"),
          "NZD": ("112741", "NZ DOLLAR"), "MXN": ("095741", "MEXICAN PESO"), "ZAR": ("122741", "SO AFRICAN RAND")}
FX_2Y = {"USD": "fred:DGS2", "EUR": "ecb", "CAD": "boc"}            # 2-year government yields we can read for free
# 5-year yields, for pairs without a free daily 2-year. The Bank of England's database (IUDSNZC, boe_5y below)
# refuses automated downloads (HTTP 403), so "GBP": "boe" stays off until there is a source it allows.
FX_5Y = {"USD": "fred:DGS5", "EUR": "ecb5"}
FX_HAVEN = {"JPY": 1, "CHF": 1, "AUD": -1, "NZD": -1, "CAD": -1, "MXN": -1, "ZAR": -1, "NGN": -1}
FX_COMMODITY = {"CAD": ("CL=F", "crude oil"), "NGN": ("CL=F", "crude oil"), "AUD": ("HG=F", "copper"),
                "ZAR": ("GC=F", "gold")}
FX_USD_IN = {"EUR": "EURUSD=X", "GBP": "GBPUSD=X", "AUD": "AUDUSD=X", "NZD": "NZDUSD=X"}   # else 1 / USDxxx=X
FX_PAIRS = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "NZDUSD", "EURGBP", "EURJPY", "GBPJPY",
            "AUDJPY", "EURCHF", "EURAUD", "GBPCHF", "CADJPY", "USDZAR", "USDMXN", "USDNGN"]


def _fx(pair):
    base, quote = pair[:3], pair[3:]
    drivers = []
    if (base in FX_2Y and quote in FX_2Y) or (base in FX_5Y and quote in FX_5Y):
        drivers.append("rate_gap")
    if FX_HAVEN.get(base, 0) != FX_HAVEN.get(quote, 0):
        drivers.append("fx_risk")
    if base in FX_COMMODITY or quote in FX_COMMODITY:
        drivers.append("fx_commodity")
    drivers.append("trend")
    if base in FX_COT or quote in FX_COT:
        drivers.append("cot")
    dec = 3 if "JPY" in pair else 2 if quote == "NGN" else 4 if quote in ("ZAR", "MXN") else 5
    return {"sector": "Forex", "name": "%s/%s" % (base, quote), "symbol": pair + "=X", "fx": (base, quote),
            "unit": "%s per %s" % (quote, base), "decimals": dec,
            "micro": {"name": "micro lot (1,000 %s)" % base, "usd_per_point": 1000.0}, "drivers": drivers}


for _p in FX_PAIRS:
    MARKETS[_p] = _fx(_p)

SECTORS = ["Forex", "Energy", "Metals", "Grains", "Softs", "Livestock", "Indices", "Bonds", "Crypto"]

# Growing regions: (name, [(lat, lon), ...], crops, months when rain there moves prices, months when frost does)
CROP_REGIONS = [
    ("US Corn Belt", [(41.59, -93.62), (40.12, -88.24), (40.81, -96.68), (39.77, -86.16)], ("corn", "soy"),
     (6, 7, 8), ()),
    ("Brazil soy belt", [(-12.55, -55.71), (-17.80, -50.93), (-24.96, -53.46)], ("soy",), (11, 12, 1, 2), ()),
    ("Argentina pampas", [(-32.95, -60.66), (-31.42, -64.18), (-33.89, -60.57)], ("soy", "corn"), (12, 1, 2, 3), ()),
    ("US Plains wheat", [(37.69, -97.34), (37.75, -100.02), (35.47, -97.52)], ("wheat",), (3, 4, 5), ()),
    ("Black Sea wheat", [(45.04, 38.98), (47.23, 39.72), (51.53, 46.03)], ("wheat",), (4, 5, 6), ()),
    ("Brazil coffee belt", [(-21.55, -45.43), (-18.94, -46.99), (-20.38, -40.40)], ("coffee",),
     (9, 10, 11, 12, 1, 2, 3), (6, 7, 8)),
    ("Brazil cane belt", [(-21.18, -47.81), (-22.32, -49.07), (-20.81, -49.38)], ("sugar",), (10, 11, 12, 1, 2, 3), ()),
    ("India cane belt", [(19.88, 75.34), (26.85, 80.95), (16.70, 74.24)], ("sugar",), (6, 7, 8, 9), ()),
    ("West Africa cocoa belt", [(6.82, -5.28), (5.84, -6.62), (6.69, -1.62), (6.20, -2.48)], ("cocoa",),
     (4, 5, 6, 7, 8, 9, 10), ()),
    ("West Texas cotton", [(33.58, -101.86), (32.45, -100.40), (31.99, -102.08)], ("cotton",), (6, 7, 8, 9), ()),
]


def state_file(market, base):
    """Per-market file names; natural gas keeps its original names."""
    return base + ".json" if market == "NG" else "%s_%s.json" % (base, market)


def usd_per_point(market, brains=None):
    """Dollars per 1.0 price move on the market's smallest contract. Forex uses today's rate, saved by brains.py."""
    m = MARKETS[market]
    if "fx" in m:
        b = (brains if brains is not None else (read_json(desk_path("brains.json")) or {}).get("markets", {}))
        v = (b.get(market) or {}).get("usd_per_point")
        if v:
            return float(v)
    return m["micro"]["usd_per_point"]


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


def ecb_2y(days=400, tenor="2Y"):
    start = (utcnow().date() - dt.timedelta(days=days)).isoformat()
    text = http_get(ECB_2Y.replace("SR_2Y", "SR_" + tenor) + "?" +
                    urllib.parse.urlencode({"format": "csvdata", "startPeriod": start}),
                    headers={"Accept": "text/csv"}, timeout=60)
    rows = list(csv.DictReader(io.StringIO(text)))
    out = []
    for r in rows:
        try:
            out.append((r["TIME_PERIOD"][:10], float(r["OBS_VALUE"])))
        except (KeyError, TypeError, ValueError):
            continue
    if len(out) < 20:
        raise DeskError("ECB %s yield returned too little data" % tenor)
    return sorted(out)


def ecb_5y(days=400):
    return ecb_2y(days, "5Y")


BOE_CSV = "https://www.bankofengland.co.uk/boeapps/database/_iadb-fromshowcolumns.asp"


def boe_5y(days=400):
    """UK 5-year nominal zero-coupon gilt yield, daily (Bank of England series IUDSNZC)."""
    start = utcnow().date() - dt.timedelta(days=days)
    q = {"csv.x": "yes", "Datefrom": start.strftime("%d/%b/%Y"), "Dateto": "now", "SeriesCodes": "IUDSNZC",
         "CSVF": "TN", "UsingCodes": "Y", "VPD": "Y", "VFD": "N"}
    text = http_get(BOE_CSV + "?" + urllib.parse.urlencode(q), headers={"Accept": "text/csv"}, timeout=60)
    out = []
    for r in csv.reader(io.StringIO(text)):
        if len(r) < 2:
            continue
        try:
            day = dt.datetime.strptime(r[0].strip(), "%d %b %Y").date()
            out.append((day.isoformat(), float(r[1])))
        except ValueError:
            continue
    if len(out) < 20:
        raise DeskError("Bank of England 5-year yield returned too little data")
    return sorted(out)


# ─── EIA weekly petroleum stocks (crude excluding the strategic reserve, gasoline, distillate) ─
EIA_SERIES = {"crude": "wcestus1", "gasoline": "wgtstus1", "distillate": "wdistus1"}
EIA_LEAF = "https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=pet&s=%s&f=w"


def eia_stocks(kind="crude"):
    import storage_forecast
    lv = storage_forecast.parse_history_html(http_get(EIA_LEAF % EIA_SERIES[kind], timeout=60))
    if len(lv) < 300:
        raise DeskError("EIA %s stocks history came back too short (%d weeks)" % (kind, len(lv)))
    return lv


def crude_stocks():
    return eia_stocks("crude")


# ─── Bank of Canada (Canada 2-year benchmark yield, Valet API, no key) ────────────
BOC_2Y = "https://www.bankofcanada.ca/valet/observations/BD.CDN.2YR.DQ.YLD/json"


def boc_2y(days=400):
    start = (utcnow().date() - dt.timedelta(days=days)).isoformat()
    doc = json.loads(http_get(BOC_2Y + "?" + urllib.parse.urlencode({"start_date": start}), timeout=60))
    out = []
    for o in doc.get("observations") or []:
        try:
            out.append((o["d"], float(o["BD.CDN.2YR.DQ.YLD"]["v"])))
        except (KeyError, TypeError, ValueError):
            continue
    if len(out) < 20:
        raise DeskError("Bank of Canada 2-year yield returned too little data")
    return sorted(out)


# ─── CFTC positioning for any contract ───────────────────────────────────────────
CFTC_FILES = {"disagg": "https://www.cftc.gov/files/dea/history/fut_disagg_txt_%d.zip",
              "tff": "https://www.cftc.gov/files/dea/history/fut_fin_txt_%d.zip"}
CFTC_SIDE = {"disagg": ("m_money_positions_long_all", "m_money_positions_short_all", "managed money"),
             "tff": ("lev_money_positions_long_all", "lev_money_positions_short_all", "leveraged funds")}


def _norm(k):
    return re.sub(r"[^a-z0-9]+", "_", str(k).strip().lower()).strip("_")


def _cftc_year(report, year, wanted):
    """Rows for the wanted contract codes from one CFTC yearly file. If a code isn't there,
    fall back to the first market whose name starts with the hint (CFTC renames and recodes now and then)."""
    blob = http_get(CFTC_FILES[report] % year, binary=True, timeout=120)
    longk, shortk, _ = CFTC_SIDE[report]
    by_code = {c: [] for c, _ in wanted}
    by_hint, hint_mkt = {c: [] for c, _ in wanted}, {}
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        for name in z.namelist():
            if not name.lower().endswith((".txt", ".csv")):
                continue
            for raw in csv.DictReader(io.StringIO(z.read(name).decode("utf-8", "replace"))):
                row = {_norm(k): (v or "").strip() for k, v in raw.items()}
                code = row.get("cftc_contract_market_code", "").strip('"').strip()
                mkt = row.get("market_and_exchange_names", "").upper()
                for c, hint in wanted:
                    hit = code == c
                    if not hit and hint and mkt.startswith(hint.upper()):
                        if hint_mkt.setdefault(c, mkt) != mkt:
                            continue
                    elif not hit:
                        continue
                    try:
                        rec = {"date": row["report_date_as_yyyy_mm_dd"][:10],
                               "long": float(row[longk].replace(",", "")),
                               "short": float(row[shortk].replace(",", ""))}
                    except (KeyError, ValueError):
                        continue
                    (by_code if hit else by_hint)[c].append(rec)
    return {c: (by_code[c] or by_hint[c]) for c, _ in wanted}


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
    name, points = region[0], region[1]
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
