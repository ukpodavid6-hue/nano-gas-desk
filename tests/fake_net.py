"""A pretend internet for tests: every URL the desk calls is answered from sample data."""
import datetime as dt
import gzip
import json
import os
import random
import urllib.parse
import zlib

import make_fixtures as mf

HERE = os.path.dirname(os.path.abspath(__file__))
F = os.path.join(HERE, "fixtures")
_cache = {}


def _archive(year, start=None, end=None):
    key = ("archive", year)
    if key not in _cache:
        mf.rng.seed(year)
        _cache[key] = mf.archive(year)
    res = _cache[key]
    if not start and not end:
        return res
    out = []
    for r in res:
        days, temps = r["daily"]["time"], r["daily"]["temperature_2m_mean"]
        keep = [i for i, d in enumerate(days) if (not start or d >= start) and (not end or d <= end)]
        out.append({"daily": {"time": [days[i] for i in keep], "temperature_2m_mean": [temps[i] for i in keep]}})
    return out


def _storage_html():
    import storage_forecast as sf
    import weather
    cities = weather.load_cities()
    days = {}
    for y in (2023, 2024, 2025, 2026):
        days.update(weather.weighted_series(cities, [weather._temp_series(r) for r in _archive(y)]))
    rng, lvl, fri, levels = random.Random(3), 3000.0, dt.date(2023, 1, 13), {}
    while fri <= dt.date(2026, 11, 27):
        wd = sf.week_dd(days, fri)
        if wd:
            lvl += 100 - 1.45 * wd[0] - 0.6 * wd[1] + rng.gauss(0, 9)
        levels[fri] = round(lvl)
        fri += dt.timedelta(days=7)
    rows = {}
    for d, v in sorted(levels.items()):
        rows.setdefault((d.year, d.month), []).append((d, v))
    mon = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    return "<table>" + "".join(
        '<tr><td class="B6">&nbsp;&nbsp;%d-%s</td>' % (y, mon[m - 1]) + "".join(
            '<td class="B5">%02d/%02d&nbsp;</td><td class="B3">%s&nbsp;</td>' % (x.month, x.day, "{:,}".format(v))
            for x, v in items) + "</tr>" for (y, m), items in sorted(rows.items())) + "</table>"


# ─── Extra markets (brains): daily prices, FRED, ECB, crude stocks, CFTC, crop weather ───
END = dt.date(2026, 12, 8)
BASE_PX = {"GC=F": 2650.0, "CL=F": 70.0, "EURUSD=X": 1.05, "NQ=F": 21000.0, "ZC=F": 440.0, "ZS=F": 1000.0,
           "ZW=F": 550.0, "DX-Y.NYB": 106.0, "^VIX": 15.0, "NG=F": 4.2}
FRED_BASE = {"DGS2": 4.1, "DGS10": 4.3, "DFII10": 2.0, "T10YIE": 2.3}


def _seed(text):
    return zlib.crc32(text.encode())


def _weekdays(n, end=END):
    out, d = [], end
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= dt.timedelta(days=1)
    return out[::-1]


def _walk(name, base, n, vol):
    r = random.Random(_seed(name))
    px, out = base, []
    for d in _weekdays(n):
        px *= 1 + r.gauss(0.0004, vol)
        out.append((d, px))
    return r, out


def _yahoo_daily(symbol):
    r, pts = _walk(symbol, BASE_PX.get(symbol, 100.0), 300, 0.011)
    ts, o_, h_, l_, c_ = [], [], [], [], []
    prev = pts[0][1]
    for d, c in pts:
        ts.append(int((dt.datetime.combine(d, dt.time(5, 0)) - dt.datetime(1970, 1, 1)).total_seconds()))
        o_.append(prev)
        h_.append(max(prev, c) * (1 + abs(r.gauss(0, 0.003))))
        l_.append(min(prev, c) * (1 - abs(r.gauss(0, 0.003))))
        c_.append(c)
        prev = c
    return json.dumps({"chart": {"result": [{"meta": {"symbol": symbol}, "timestamp": ts,
                                             "indicators": {"quote": [{"open": o_, "high": h_, "low": l_,
                                                                       "close": c_}]}}], "error": None}})


def _fred(series):
    r, pts = _walk(series, 1.0, 270, 0.01)
    base = FRED_BASE.get(series, 3.0)
    lines = ["observation_date," + series]
    for i, (d, v) in enumerate(pts):
        lines.append("%s,%s" % (d.isoformat(), "." if i == 40 else "%.2f" % (base * v)))   # FRED's "." gaps
    return "\n".join(lines) + "\n"


def _ecb():
    r, pts = _walk("ecb2y", 1.0, 270, 0.01)
    lines = ["KEY,FREQ,TIME_PERIOD,OBS_VALUE"]
    for d, v in pts:
        lines.append("YC.B.U2.EUR.4F.G_N_A.SV_C_YM.SR_2Y,B,%s,%.4f" % (d.isoformat(), 2.1 * v))
    return "\n".join(lines) + "\n"


def _duka(path):
    """A day of fake Dukascopy 1-minute BID candles, LZMA-packed like the real files."""
    import lzma, struct, dukascopy, markets
    _, _, inst, y, m, d, _ = path.split("/")
    day = dt.date(int(y), int(m) + 1, int(d))
    code = {v: k for k, v in dukascopy.INSTRUMENT.items()}[inst]
    if day.weekday() >= 5 and code != "BTC":
        return b""
    base = BASE_PX.get(markets.MARKETS[code]["symbol"], 100.0)
    pts = 10 ** 3 if base >= 20 else 10 ** 5
    r, px, buf = random.Random(_seed(inst + day.isoformat())), base, bytearray()
    for minute in range(1440):
        o = px
        px *= 1 + r.gauss(0, 0.0006)
        hi, lo = max(o, px) * (1 + abs(r.gauss(0, 0.0002))), min(o, px) * (1 - abs(r.gauss(0, 0.0002)))
        vol = 0.0 if minute % 97 == 0 else 1.5
        buf += struct.pack(">iiiiif", minute * 60, round(o * pts), round(px * pts), round(lo * pts), round(hi * pts), vol)
    return lzma.compress(bytes(buf), format=lzma.FORMAT_ALONE)


def _boe():
    r, pts = _walk("boe5y", 1.0, 270, 0.01)
    return "DATE,IUDSNZC\n" + "".join("%s,%.4f\n" % (d.strftime("%d %b %Y"), 3.9 * v) for d, v in pts)


def _boc():
    r, pts = _walk("boc2y", 1.0, 270, 0.01)
    return json.dumps({"observations": [{"d": d.isoformat(), "BD.CDN.2YR.DQ.YLD": {"v": "%.2f" % (2.8 * v)}}
                                        for d, v in pts]})


def _crude_html():
    rng, lvl, fri, levels = random.Random(11), 440000.0, dt.date(2019, 1, 4), {}
    while fri <= dt.date(2026, 12, 4):
        lvl += 3000 * __import__("math").sin(fri.timetuple().tm_yday / 58.0) + rng.gauss(0, 2500)
        levels[fri] = round(lvl)
        fri += dt.timedelta(days=7)
    rows = {}
    for d, v in sorted(levels.items()):
        rows.setdefault((d.year, d.month), []).append((d, v))
    mon = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    return "<table>" + "".join(
        '<tr><td class="B6">&nbsp;&nbsp;%d-%s</td>' % (y, mon[m - 1]) + "".join(
            '<td class="B5">%02d/%02d&nbsp;</td><td class="B3">%s&nbsp;</td>' % (x.month, x.day, "{:,}".format(v))
            for x, v in items) + "</tr>" for (y, m), items in sorted(rows.items())) + "</table>"


def _cftc_extra():
    """Every contract the brains ask for, with a made-up CFTC history."""
    import markets as M
    out = {"disagg": {}, "tff": {}}
    for code, m in M.MARKETS.items():
        if "cot" in m:
            out[m["cot"][0]][m["cot"][1]] = m["cot"][2] + " - SOME EXCHANGE"
    for ccy, (c, hint) in M.FX_COT.items():
        out["tff"][c] = hint + " - CHICAGO MERCANTILE EXCHANGE"
    out["disagg"].pop("023651", None)                   # natural gas comes from the gas desk's fixture
    return out


def _cftc_zip(report):
    import csv
    import io
    import zipfile
    side = "M_Money" if report == "disagg" else "Lev_Money"
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Market_and_Exchange_Names", "Report_Date_as_YYYY-MM-DD", "CFTC_Contract_Market_Code",
                "Open_Interest_All", side + "_Positions_Long_All", side + "_Positions_Short_All"])
    if report == "disagg":
        with open(os.path.join(F, "run1", "cot.json")) as f:
            for row in json.load(f):
                w.writerow([row["market_and_exchange_names"], row["report_date_as_yyyy_mm_dd"][:10],
                            row["cftc_contract_market_code"], row["open_interest_all"],
                            row["m_money_positions_long_all"], row["m_money_positions_short_all"]])
    for code, name in sorted(_cftc_extra()[report].items()):
        r, net = random.Random(_seed(code)), 0
        for i in range(160):
            net = max(-90000, min(90000, net + r.randint(-8000, 8000)))
            w.writerow([name, (dt.date(2026, 12, 1) - dt.timedelta(weeks=159 - i)).isoformat(), code, "500000",
                        str(150000 + max(net, 0)), str(150000 - min(net, 0))])
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("f_year.txt", buf.getvalue())
    return out.getvalue()


def _crop(q):
    """Open-Meteo answer with temperature (C) and rain for every requested point."""
    lats = q["latitude"].split(",")
    if "start_date" in q:
        d0, d1 = dt.date.fromisoformat(q["start_date"]), dt.date.fromisoformat(q["end_date"])
    else:
        d0 = dt.date(2026, 12, 9)
        d1 = d0 + dt.timedelta(days=int(q.get("forecast_days", 16)) - 1)
    days = [(d0 + dt.timedelta(days=i)) for i in range((d1 - d0).days + 1)]
    out = []
    for k, lat in enumerate(lats):
        r = random.Random(_seed(q["latitude"] + str(k) + q.get("start_date", "fc")))
        south = float(lat) < 0
        temps, rain = [], []
        for d in days:
            season = __import__("math").cos((d.timetuple().tm_yday - 200) / 365.0 * 6.283)
            temps.append(round(12 + 12 * (-season if south else season) + r.gauss(0, 3), 1))
            rain.append(round(max(0.0, r.gauss(2.0, 4.0)), 1))
        out.append({"daily": {"time": [d.isoformat() for d in days], "temperature_2m_mean": temps,
                              "precipitation_sum": rain}})
    return json.dumps(out if len(out) > 1 else out[0])


RSS = ('<?xml version="1.0"?><rss><channel>'
       '<item><title>Natural gas futures climb on colder forecasts - Reuters</title>'
       '<link>https://news.google.com/rss/articles/a1</link><pubDate>Wed, 09 Dec 2026 15:10:00 GMT</pubDate>'
       '<source url="https://www.reuters.com">Reuters</source></item>'
       '<item><title>LNG feedgas near record - Bloomberg</title><link>https://news.google.com/rss/articles/a2</link>'
       '<pubDate>Wed, 09 Dec 2026 12:00:00 GMT</pubDate><source url="https://b.com">Bloomberg</source></item>'
       '</channel></rss>')


def answer(url, binary=False, **kw):
    u = urllib.parse.urlparse(url)
    q = dict(urllib.parse.parse_qsl(u.query))
    if "open-meteo.com" in u.netloc and "precipitation_sum" in q.get("daily", ""):
        return _crop(q)
    if u.netloc == "fred.stlouisfed.org":
        return _fred(q["id"])
    if u.netloc == "www.bankofcanada.ca":
        return _boc()
    if u.netloc == "data-api.ecb.europa.eu":
        return _ecb()
    if u.netloc == "www.bankofengland.co.uk":
        return _boe()
    if u.netloc == "datafeed.dukascopy.com":
        return _duka(u.path)
    if "eia.gov" in u.netloc and "/dnav/pet/" in u.path:
        return _crude_html()
    if "finance.yahoo.com" in u.netloc and q.get("interval") == "1d":
        return _yahoo_daily(urllib.parse.unquote(u.path.rsplit("/", 1)[1]))
    if "cftc.gov" in u.netloc and "fut_fin_txt" in u.path:
        return _cftc_zip("tff")
    if u.netloc == "api.open-meteo.com":
        if "models" in q:
            key = "ecmwf" if q["models"].startswith("ecmwf") else "gfs"
            with open(os.path.join(F, "run2", "openmeteo_%s.json" % key)) as f:
                return f.read()
        return json.dumps(_archive(2026, "2026-11-18", "2026-12-19"))
    if "archive-api.open-meteo.com" in u.netloc:
        y = int(q["start_date"][:4])
        return json.dumps(_archive(y, q["start_date"], q["end_date"]))
    if "ir.eia.gov" in u.netloc:
        with open(os.path.join(F, "run2", "wngsr.json")) as f:
            return "﻿" + f.read()                         # EIA really sends a BOM
    if "eia.gov" in u.netloc and "dnav" in u.path:
        return _storage_html()
    if "eia.gov" in u.netloc and u.path.endswith(".xml"):
        return RSS
    if "news.google.com" in u.netloc:
        return RSS
    if "cftc.gov" in u.netloc:
        if "cot" not in _cache:
            _cache["cot"] = _cftc_zip("disagg")
        return _cache["cot"]
    if "finance.yahoo.com" in u.netloc:
        if "yahoo" not in _cache:
            with gzip.open(os.path.join(F, "yahoo_ng_5m.json.gz"), "rt") as f:
                _cache["yahoo"] = f.read()
        return _cache["yahoo"]
    if "wikipedia.org" in u.netloc:
        return "<html>no table here</html>"
    raise AssertionError("unexpected URL in test: " + url)


def install(modules):
    for m in modules:
        if hasattr(m, "http_get"):
            m.http_get = answer
