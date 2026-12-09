"""A pretend internet for tests: every URL the desk calls is answered from sample data."""
import datetime as dt
import gzip
import json
import os
import random
import urllib.parse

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
        import io
        import zipfile
        if "cot" not in _cache:
            with open(os.path.join(F, "run1", "cot.json")) as f:
                rows = json.load(f)
            buf = os.path.join(os.environ.get("TMPDIR", "/tmp"), "fake_cot.zip")
            mf.cot_zip(rows, buf)
            with open(buf, "rb") as f:
                _cache["cot"] = f.read()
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
