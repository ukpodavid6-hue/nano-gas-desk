#!/usr/bin/env python3
"""Our own forecast of Thursday's EIA storage number, built from the weather.

The funds pay for analyst surveys of what the storage report "should" say. The
biggest driver of that number is the weather during the week it covers: cold weeks
burn gas (big withdrawals), mild weeks don't, hot weeks burn gas in power plants.
So this fits the last ~3 years of weekly storage changes against that week's
heating and cooling degree days (the same 20-city weighting as the weather desk):

    weekly change (bcf) = a + b x heating degree days + c x cooling degree days

and applies it to the week the next report will cover. The error band is how far
the fit missed over the last year. When the real number lands, the storage desk
compares it with this forecast: less gas than forecast is a bullish surprise, more
is bearish.

  python3 storage_forecast.py run
  python3 storage_forecast.py show

Data: EIA weekly storage history (eia.gov; with a free EIA API key in the
EIA_API_KEY environment variable it uses the official API, otherwise the public
history table), and Open-Meteo weather history/forecasts (CC BY 4.0).
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import weather  # noqa: E402
from desk_common import (DeskError, desk_path, et_to_utc, fmt_et, fmt_local, http_get, iso,  # noqa: E402
                         next_eia_release, parse_iso, read_json, read_text, to_et, utcnow, write_json)

HIST_URL = "https://www.eia.gov/dnav/ng/hist/nw2_epg0_swo_r48_bcfw.htm"
API_URL = ("https://api.eia.gov/v2/natural-gas/stor/wkly/data/?api_key=%s&frequency=weekly&data[0]=value"
           "&facets[series][]=NW2_EPG0_SWO_R48_BCF&sort[0][column]=period&sort[0][direction]=desc&length=400")
MONTHS = {m: i for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), 1)}
FIT_WEEKS = 156


# ─── Storage history ─────────────────────────────────────────────────────────────
def parse_history_html(html):
    """EIA's history table: rows of 'YYYY-Mon' followed by (MM/DD, value) pairs."""
    text = re.sub(r"<[^>]+>", " ", html).replace("&nbsp;", " ")
    toks = text.split()
    out, year, mon = {}, None, None
    for i, tok in enumerate(toks):
        m = re.fullmatch(r"(\d{4})-([A-Z][a-z]{2})", tok)
        if m and m.group(2) in MONTHS:
            year, mon = int(m.group(1)), MONTHS[m.group(2)]
            continue
        d = re.fullmatch(r"(\d{2})/(\d{2})", tok)
        if d and year and i + 1 < len(toks):
            val = toks[i + 1].replace(",", "")
            if not re.fullmatch(r"\d+(\.\d+)?", val):
                continue
            mm, dd = int(d.group(1)), int(d.group(2))
            y = year + 1 if (mon == 12 and mm == 1) else year - 1 if (mon == 1 and mm == 12) else year
            try:
                out[dt.date(y, mm, dd).isoformat()] = float(val)
            except ValueError:
                continue
    return out


def parse_api(text):
    doc = json.loads(text)
    rows = ((doc.get("response") or {}).get("data")) or []
    out = {}
    for r in rows:
        try:
            out[str(r["period"])[:10]] = float(r["value"])
        except (KeyError, TypeError, ValueError):
            continue
    return out


def storage_levels(offline=None):
    if offline:
        text = read_text(offline)
        return parse_api(text) if text.lstrip().startswith("{") else parse_history_html(text)
    key = os.environ.get("EIA_API_KEY", "").strip()
    if key:
        try:
            lv = parse_api(http_get(API_URL % urllib.parse.quote(key), timeout=60))
            if len(lv) > 60:
                return lv
        except (DeskError, ValueError) as e:
            print("  ! EIA API: %s; using the public history table" % e, file=sys.stderr)
    return parse_history_html(http_get(HIST_URL, timeout=60))


# ─── Weather history (daily weighted degree days, cached) ────────────────────────
def daily_degree_days(offline_dir=None, years=3, now=None):
    now = now or utcnow()
    cache_path = desk_path("dd_history.json")
    cache = read_json(cache_path, {}) or {}
    days = cache.get("days", {})
    cities = weather.load_cities()
    if offline_dir:
        for f in sorted(os.listdir(offline_dir)):
            if f.startswith("archive_") or f.startswith("recent"):
                res = weather._as_list(json.loads(read_text(os.path.join(offline_dir, f))))
                days.update(weather.weighted_series(cities, [weather._temp_series(r) for r in res]))
    else:
        loc = {"latitude": ",".join("%.2f" % c["lat"] for c in cities),
               "longitude": ",".join("%.2f" % c["lon"] for c in cities),
               "daily": "temperature_2m_mean", "temperature_unit": "fahrenheit", "timezone": "America/New_York"}
        this_year = now.year
        for y in range(this_year - years, this_year):          # finished years: fetch once, keep
            if not any(d.startswith("%d-12-" % y) for d in days):
                q = dict(loc, start_date="%d-01-01" % y, end_date="%d-12-31" % y)
                res = weather._as_list(json.loads(http_get(
                    "https://archive-api.open-meteo.com/v1/archive?" + urllib.parse.urlencode(q), timeout=120)))
                days.update(weather.weighted_series(cities, [weather._temp_series(r) for r in res]))
                time.sleep(1.0)
        # this year to ~a week ago from the archive, refreshed once a week
        if (parse_iso(cache.get("archive_utc")) is None or
                (now - parse_iso(cache.get("archive_utc"))).days >= 7):
            end = (now - dt.timedelta(days=6)).date()
            if end >= dt.date(this_year, 1, 2):
                q = dict(loc, start_date="%d-01-01" % this_year, end_date=end.isoformat())
                res = weather._as_list(json.loads(http_get(
                    "https://archive-api.open-meteo.com/v1/archive?" + urllib.parse.urlencode(q), timeout=120)))
                days.update(weather.weighted_series(cities, [weather._temp_series(r) for r in res]))
                cache["archive_utc"] = iso(now)
        # the last 3 weeks and the next 2 from the forecast service (recent past + forecast)
        q = dict(loc, past_days="21", forecast_days="10")
        res = weather._as_list(json.loads(http_get(
            "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(q), timeout=60)))
        recent = weather.weighted_series(cities, [weather._temp_series(r) for r in res])
        today = to_et(now).date().isoformat()
        for d, v in recent.items():
            v = dict(v, forecast=d >= today)
            days[d] = v
    cutoff = (now.date() - dt.timedelta(days=366 * (years + 1))).isoformat()
    days = {d: v for d, v in days.items() if d >= cutoff}
    cache.update(days=days, updated_utc=iso(now))
    write_json(cache_path, cache)
    return days


def week_dd(days, friday):
    """Sum of degree days Saturday..Friday for the EIA week ending on `friday`."""
    h = c = 0.0
    fc = 0
    for k in range(7):
        d = (friday - dt.timedelta(days=6 - k)).isoformat()
        if d not in days:
            return None
        h += days[d]["hdd"]
        c += days[d]["cdd"]
        fc += 1 if days[d].get("forecast") else 0
    return h, c, fc


# ─── The fit ─────────────────────────────────────────────────────────────────────
def solve3(A, b):
    """Solve a 3x3 linear system (Gaussian elimination, partial pivoting)."""
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for col in range(3):
        piv = max(range(col, 3), key=lambda r: abs(M[r][col]))
        if abs(M[piv][col]) < 1e-12:
            raise DeskError("the weather/storage fit is degenerate")
        M[col], M[piv] = M[piv], M[col]
        for r in range(3):
            if r != col:
                f = M[r][col] / M[col][col]
                for k in range(col, 4):
                    M[r][k] -= f * M[col][k]
    return [M[i][3] / M[i][i] for i in range(3)]


def fit(levels, days):
    weeks = sorted(levels)
    pts = []
    for prev, cur in zip(weeks, weeks[1:]):
        fri = dt.date.fromisoformat(cur)
        if (fri - dt.date.fromisoformat(prev)).days != 7:
            continue
        wd = week_dd(days, fri)
        if wd is None or wd[2]:
            continue
        pts.append((cur, wd[0], wd[1], levels[cur] - levels[prev]))
    pts = pts[-FIT_WEEKS:]
    if len(pts) < 40:
        raise DeskError("only %d weeks with both storage and weather history (need 40+)" % len(pts))
    ata = [[0.0] * 3 for _ in range(3)]
    atb = [0.0] * 3
    for k, (_, h, c, y) in enumerate(pts):
        w = 2.0 if k >= len(pts) - 52 else 1.0           # the last year counts double
        x = (1.0, h, c)
        for i in range(3):
            atb[i] += w * x[i] * y
            for j in range(3):
                ata[i][j] += w * x[i] * x[j]
    a, b, c = solve3(ata, atb)
    recent = pts[-52:]
    res = [y - (a + b * h + c * cc) for _, h, cc, y in recent]
    rmse = (sum(r * r for r in res) / len(res)) ** 0.5
    return {"a": a, "b": b, "c": c, "rmse": rmse, "weeks": len(pts), "first": pts[0][0], "last": pts[-1][0]}


def run(offline_levels=None, offline_weather=None, now=None, quiet=False):
    now = now or utcnow()
    levels = storage_levels(offline_levels)
    if len(levels) < 60:
        raise DeskError("EIA storage history came back too short (%d weeks)" % len(levels))
    days = daily_degree_days(offline_weather, now=now)
    model = fit(levels, days)
    rel = next_eia_release(now)
    fri = to_et(rel).date() - dt.timedelta(days=6)
    latest_known = max(levels)
    if fri.isoformat() <= latest_known:
        fri = dt.date.fromisoformat(latest_known) + dt.timedelta(days=7)
        rel = et_to_utc(dt.datetime.combine(fri + dt.timedelta(days=6), dt.time(10, 30)))
    wd = week_dd(days, fri)
    state = read_json(desk_path("storage_forecast.json"), {}) or {}
    hist = state.get("history", [])
    # score earlier forecasts against what was actually reported
    for h in hist:
        if h.get("actual") is None and h["week_ending"] in levels:
            prev = (dt.date.fromisoformat(h["week_ending"]) - dt.timedelta(days=7)).isoformat()
            if prev in levels:
                h["actual"] = round(levels[h["week_ending"]] - levels[prev], 1)
                h["miss"] = round(h["actual"] - h["forecast"], 1)
    out = {"made_utc": iso(now), "model": {k: round(v, 4) if isinstance(v, float) else v for k, v in model.items()},
           "history": hist}
    if wd is None:
        out["next"] = None
        out["note"] = "weather for the week ending %s isn't available yet" % fri.isoformat()
    else:
        h, c, fc = wd
        f = model["a"] + model["b"] * h + model["c"] * c
        out["next"] = {"week_ending": fri.isoformat(), "release_utc": iso(rel), "forecast_bcf": round(f, 1),
                       "error_bcf": round(model["rmse"], 1), "hdd": round(h, 1), "cdd": round(c, 1),
                       "forecast_days": fc}
        if not any(x["week_ending"] == fri.isoformat() for x in hist):
            hist.append({"week_ending": fri.isoformat(), "forecast": round(f, 1), "error": round(model["rmse"], 1),
                         "actual": None, "made_utc": iso(now)})
        else:
            for x in hist:
                if x["week_ending"] == fri.isoformat() and x.get("actual") is None:
                    x.update(forecast=round(f, 1), error=round(model["rmse"], 1), made_utc=iso(now))
    scored = [x for x in hist if x.get("miss") is not None]
    if scored:
        out["track_record"] = {"weeks": len(scored),
                               "avg_abs_miss": round(sum(abs(x["miss"]) for x in scored) / len(scored), 1)}
    out["history"] = hist[-104:]
    write_json(desk_path("storage_forecast.json"), out)
    if not quiet:
        report(out)
    return out


def report(out):
    m = out["model"]
    print("STORAGE FORECAST  (fit on %d weeks, %s .. %s)" % (m["weeks"], m["first"], m["last"]))
    print("  change = %+.1f %+.2f x HDD %+.2f x CDD   (typical miss over the last year: +/-%.0f bcf)" % (
        m["a"], m["b"], m["c"], m["rmse"]))
    n = out.get("next")
    if n:
        sign = "injection" if n["forecast_bcf"] > 0 else "withdrawal"
        print("  Week ending %s: %+.0f bcf %s, +/-%.0f  (heat %.0f DD, cool %.0f DD%s)" % (
            n["week_ending"], n["forecast_bcf"], sign, n["error_bcf"], n["hdd"], n["cdd"],
            ", %d forecast days in it" % n["forecast_days"] if n["forecast_days"] else ""))
        rel = parse_iso(n["release_utc"])
        print("  Report out: %s (%s)" % (fmt_local(rel), fmt_et(rel)))
    else:
        print("  " + out.get("note", ""))
    tr = out.get("track_record")
    if tr:
        print("  Track record: %d weeks scored, average miss %.0f bcf" % (tr["weeks"], tr["avg_abs_miss"]))


def main(argv=None):
    ap = argparse.ArgumentParser(description="Our own EIA storage forecast")
    ap.add_argument("cmd", nargs="?", default="run", choices=["run", "show"])
    ap.add_argument("--offline-levels", help="saved EIA history (HTML table or API JSON) (testing)")
    ap.add_argument("--offline-weather", help="folder of saved archive/recent weather JSON (testing)")
    ap.add_argument("--now")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "show":
            out = read_json(desk_path("storage_forecast.json"))
            if not out:
                raise DeskError("no forecast yet: run 'storage_forecast.py run'")
            report(out)
        else:
            run(a.offline_levels, a.offline_weather, parse_iso(a.now))
    except (DeskError, OSError, ValueError, KeyError) as e:
        print("storage_forecast: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
