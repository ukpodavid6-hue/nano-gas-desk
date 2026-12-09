#!/usr/bin/env python3
"""Weather desk: how much heating and cooling the big US gas-burning cities will need.

The idea the funds trade: natural gas demand follows temperature. Cold days need
heating (HDD), hot days need air-conditioning, which burns gas in power plants
(CDD). Both use 65 F as the base. The market prices in the forecast, so what moves
gas is the forecast CHANGING: a run that comes in colder (winter) or hotter (summer)
than the last one is bullish, warmer/milder is bearish.

  python3 weather.py run                 # ECMWF + GFS, 15 days, compare with the last run
  python3 weather.py run --models ecmwf  # one model
  python3 weather.py run --source nws    # US National Weather Service (public domain, 7 days)
  python3 weather.py normals --years 10  # one-time: build "normal" demand from past weather
  python3 weather.py show                # print the last saved result

Data: Open-Meteo (https://open-meteo.com, CC BY 4.0, free for non-commercial use,
up to 10,000 calls a day) serving ECMWF IFS and NOAA GFS. Weather data by Open-Meteo.com.
For use that earns money, check Open-Meteo's terms or use --source nws.
Weights are rough metro populations: edit gas-desk/cities.json to change them.
"""
import argparse
import json
import os
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk_common import (DeskError, desk_path, fmt_local, hours_since, http_get, iso,  # noqa: E402
                         parse_iso, read_json, read_text, utcnow, write_json, sign)

BASE_F = 65.0
MODELS = {"ecmwf": "ecmwf_ifs025", "gfs": "gfs_seamless"}
DELTA_THRESHOLD = 5.0      # change in 14-day weighted degree days vs last run that counts as a real shift
ANOMALY_THRESHOLD = 15.0   # 14-day degree days above/below normal that counts as a real backdrop
KEEP_RUNS = 30

# name, latitude, longitude, weight (rough metro population, millions)
DEFAULT_CITIES = [
    ("New York", 40.71, -74.01, 19.5), ("Chicago", 41.88, -87.63, 9.4),
    ("Philadelphia", 39.95, -75.17, 6.2), ("Boston", 42.36, -71.06, 4.9),
    ("Washington", 38.91, -77.04, 6.3), ("Detroit", 42.33, -83.05, 4.3),
    ("Minneapolis", 44.98, -93.27, 3.7), ("Cleveland", 41.50, -81.69, 2.1),
    ("Pittsburgh", 40.44, -79.99, 2.4), ("Columbus", 39.96, -83.00, 2.2),
    ("Milwaukee", 43.04, -87.91, 1.6), ("St. Louis", 38.63, -90.20, 2.8),
    ("Kansas City", 39.10, -94.58, 2.2), ("Denver", 39.74, -104.99, 3.0),
    ("Atlanta", 33.75, -84.39, 6.3), ("Dallas", 32.78, -96.80, 8.1),
    ("Houston", 29.76, -95.37, 7.5), ("Los Angeles", 34.05, -118.24, 12.8),
    ("Seattle", 47.61, -122.33, 4.1), ("Phoenix", 33.45, -112.07, 5.1),
]


def load_cities():
    path = desk_path("cities.json")
    custom = read_json(path)
    if custom is None:
        cities = [{"name": n, "lat": a, "lon": o, "weight": w} for n, a, o, w in DEFAULT_CITIES]
        write_json(path, cities)
        return cities
    try:
        cities = [{"name": str(c["name"]), "lat": float(c["lat"]), "lon": float(c["lon"]),
                   "weight": float(c["weight"])} for c in custom]
    except (KeyError, TypeError, ValueError):
        raise DeskError("%s: each city needs name, lat, lon and weight" % path)
    if not cities:
        raise DeskError("%s has no cities" % path)
    return cities


def degree_days(temp_f):
    return max(0.0, BASE_F - temp_f), max(0.0, temp_f - BASE_F)


# ─── Fetching ────────────────────────────────────────────────────────────────────
def _as_list(obj):
    if isinstance(obj, dict) and obj.get("error"):
        raise DeskError("Open-Meteo: %s" % obj.get("reason", "error"))
    return obj if isinstance(obj, list) else [obj]


def _temp_series(result):
    daily = result.get("daily") or {}
    for k, v in daily.items():
        if k.startswith("temperature_2m_mean"):
            return daily.get("time") or [], v
    raise DeskError("Open-Meteo answer has no daily temperature_2m_mean")


def fetch_openmeteo(cities, model, days, offline_dir=None):
    if offline_dir:
        text = read_text(os.path.join(offline_dir, "openmeteo_%s.json" % model))
    else:
        q = {"latitude": ",".join("%.2f" % c["lat"] for c in cities),
             "longitude": ",".join("%.2f" % c["lon"] for c in cities),
             "daily": "temperature_2m_mean", "temperature_unit": "fahrenheit",
             "timezone": "America/New_York", "forecast_days": str(days), "models": MODELS[model]}
        text = http_get("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(q), timeout=60)
    results = _as_list(json.loads(text))
    if len(results) != len(cities):
        raise DeskError("Open-Meteo returned %d locations for %d cities" % (len(results), len(cities)))
    return [_temp_series(r) for r in results]


def fetch_nws(cities):
    """National Weather Service point forecasts (US only, about 7 days, public domain)."""
    out = []
    hdr = {"Accept": "application/geo+json"}
    for c in cities:
        try:
            pts = json.loads(http_get("https://api.weather.gov/points/%.4f,%.4f" % (c["lat"], c["lon"]), hdr))
            fc = json.loads(http_get(pts["properties"]["forecast"], hdr))
            by_day = {}
            for p in fc["properties"]["periods"]:
                t = float(p["temperature"])
                if str(p.get("temperatureUnit", "F")).upper() == "C":
                    t = t * 9 / 5 + 32
                day = str(p["startTime"])[:10]      # a night period counts for the day it starts on
                by_day.setdefault(day, []).append(t)
            days = sorted(d for d, v in by_day.items() if len(v) >= 2)
            out.append((days, [sum(by_day[d]) / len(by_day[d]) for d in days]))
        except (DeskError, KeyError, ValueError, TypeError) as e:
            print("  ! NWS skipped %s: %s" % (c["name"], e), file=sys.stderr)
            out.append(([], []))
        time.sleep(0.3)
    return out


def weighted_series(cities, series, coverage=0.7):
    """{date: {'hdd':..,'cdd':..,'tdd':..}} weighted across cities with data that day."""
    total_w = sum(c["weight"] for c in cities)
    dates = sorted({d for days, _ in series for d in days})
    out = {}
    for d in dates:
        hw = cw = ws = 0.0
        for c, (days, temps) in zip(cities, series):
            try:
                t = temps[days.index(d)]
            except ValueError:
                continue
            if t is None:
                continue
            h, k = degree_days(float(t))
            hw += c["weight"] * h
            cw += c["weight"] * k
            ws += c["weight"]
        if ws >= coverage * total_w:
            out[d] = {"hdd": round(hw / ws, 2), "cdd": round(cw / ws, 2), "tdd": round((hw + cw) / ws, 2)}
    return out


# ─── Comparing ───────────────────────────────────────────────────────────────────
def compare(series, prev_series, normals):
    days = sorted(series)[1:]          # drop today: half observed already
    w1, w2 = days[:7], days[7:14]
    res = {"days": len(days), "first_day": days[0] if days else None, "last_day": days[-1] if days else None,
           "week1_tdd": round(sum(series[d]["tdd"] for d in w1), 1),
           "week2_tdd": round(sum(series[d]["tdd"] for d in w2), 1) if w2 else None,
           "week1_hdd": round(sum(series[d]["hdd"] for d in w1), 1),
           "week1_cdd": round(sum(series[d]["cdd"] for d in w1), 1)}
    if prev_series:
        common = [d for d in days[:14] if d in prev_series]
        res["delta_vs_last_run"] = round(sum(series[d]["tdd"] - prev_series[d]["tdd"] for d in common), 1)
        res["delta_days_compared"] = len(common)
    if normals:
        norm = normals.get("by_mmdd", {})
        anom = [series[d]["tdd"] - norm[d[5:]]["tdd"] for d in days[:14] if d[5:] in norm]
        if anom:
            res["anomaly_vs_normal"] = round(sum(anom), 1)
            res["normal_years"] = normals.get("years")
    return res


def classify(delta, anomaly):
    parts, score = [], 0
    s = sign(delta, DELTA_THRESHOLD)
    if delta is None:
        parts.append("no new forecast run since the first check; the change shows once the next model run lands")
    elif s > 0:
        parts.append("forecast needs MORE gas than the last run (+%.1f degree days): bullish shift" % delta)
    elif s < 0:
        parts.append("forecast needs LESS gas than the last run (%.1f degree days): bearish shift" % delta)
    else:
        parts.append("little change vs the last run (%+.1f)" % delta)
    score += 2 * s
    a = sign(anomaly, ANOMALY_THRESHOLD)
    if anomaly is not None:
        if a > 0:
            parts.append("next 2 weeks above normal demand (+%.1f): supportive" % anomaly)
        elif a < 0:
            parts.append("next 2 weeks below normal demand (%.1f): heavy" % anomaly)
        else:
            parts.append("demand near normal (%+.1f)" % anomaly)
    score += a
    label = "bullish" if score >= 2 else "bearish" if score <= -2 else "lean bullish" if score == 1 \
        else "lean bearish" if score == -1 else "neutral"
    return label, score, parts


# ─── Commands ────────────────────────────────────────────────────────────────────
def _same(a, b):
    common = [d for d in a if d in b]
    return bool(common) and all(abs(a[d]["tdd"] - b[d]["tdd"]) < 1e-9 for d in common)


def pick_previous(runs, series):
    """The newest saved run that holds a DIFFERENT forecast (an older model run).
    Checks that come back with the same model run are skipped, so the change always
    compares one model run with the one before it."""
    for r in reversed(runs or []):
        if not _same(series, r.get("series") or {}):
            return r
    return None


def run(models=("ecmwf", "gfs"), source="openmeteo", days=16, offline_dir=None, now=None, quiet=False):
    now = now or utcnow()
    cities = load_cities()
    state = read_json(desk_path("weather.json"), {}) or {}
    runs_all = state.get("runs", {})
    normals = read_json(desk_path("normals.json"))
    per_model = {}
    keys = ["nws"] if source == "nws" else list(models)
    for m in keys:
        try:
            series_raw = fetch_nws(cities) if m == "nws" else fetch_openmeteo(cities, m, days, offline_dir)
        except DeskError as e:
            print("  ! %s: %s" % (m, e), file=sys.stderr)
            continue
        series = weighted_series(cities, series_raw)
        if len(series) < 3:
            print("  ! %s: too few days with data" % m, file=sys.stderr)
            continue
        runs = runs_all.get(m, [])
        prev = pick_previous(runs, series)
        res = compare(series, prev["series"] if prev else None, normals)
        if prev:
            res["compared_with_run_from"] = prev["fetched_utc"]
        per_model[m] = res
        runs.append({"fetched_utc": iso(now), "series": series})
        runs_all[m] = runs[-KEEP_RUNS:]
    if not per_model:
        raise DeskError("no weather data came back")
    deltas = [r["delta_vs_last_run"] for r in per_model.values() if "delta_vs_last_run" in r]
    anoms = [r["anomaly_vs_normal"] for r in per_model.values() if "anomaly_vs_normal" in r]
    delta = round(sum(deltas) / len(deltas), 1) if deltas else None
    anomaly = round(sum(anoms) / len(anoms), 1) if anoms else None
    label, score, reasons = classify(delta, anomaly)
    latest = {"fetched_utc": iso(now), "source": source, "models": per_model, "delta": delta,
              "anomaly": anomaly, "signal": label, "score": score, "reasons": reasons,
              "has_normals": bool(normals)}
    write_json(desk_path("weather.json"), {"latest": latest, "runs": runs_all})
    if not quiet:
        report(latest)
    return latest


def report(latest):
    print("WEATHER DESK  (%s)" % fmt_local(parse_iso(latest["fetched_utc"])))
    for m, r in latest["models"].items():
        line = "  %-6s days %s..%s  week1 demand %.1f DD (heat %.1f / cool %.1f)" % (
            m.upper(), r["first_day"], r["last_day"], r["week1_tdd"], r["week1_hdd"], r["week1_cdd"])
        if r.get("week2_tdd") is not None:
            line += "  week2 %.1f" % r["week2_tdd"]
        print(line)
        extra = []
        if "delta_vs_last_run" in r:
            extra.append("vs last run %+.1f over %d days" % (r["delta_vs_last_run"], r["delta_days_compared"]))
        if "anomaly_vs_normal" in r:
            extra.append("vs normal %+.1f" % r["anomaly_vs_normal"])
        if extra:
            print("         " + ", ".join(extra))
    print("  Signal: %s" % latest["signal"].upper())
    for p in latest["reasons"]:
        print("   - " + p)
    if not latest.get("has_normals"):
        print("  Tip: run 'weather.py normals' once to add the vs-normal comparison.")


def build_normals(years=10, offline_dir=None):
    cities = load_cities()
    end_year = utcnow().year - 1
    if offline_dir:
        files = sorted(f for f in os.listdir(offline_dir) if f.startswith("archive_"))
        yrs = [int(f[8:12]) for f in files]
    else:
        yrs = list(range(end_year - years + 1, end_year + 1))
    sums = {}
    for y in yrs:
        if offline_dir:
            text = read_text(os.path.join(offline_dir, "archive_%d.json" % y))
        else:
            q = {"latitude": ",".join("%.2f" % c["lat"] for c in cities),
                 "longitude": ",".join("%.2f" % c["lon"] for c in cities),
                 "start_date": "%d-01-01" % y, "end_date": "%d-12-31" % y,
                 "daily": "temperature_2m_mean", "temperature_unit": "fahrenheit",
                 "timezone": "America/New_York"}
            print("  fetching %d ..." % y)
            text = http_get("https://archive-api.open-meteo.com/v1/archive?" + urllib.parse.urlencode(q), timeout=120)
            time.sleep(1.0)
        series = weighted_series(cities, [_temp_series(r) for r in _as_list(json.loads(text))])
        for d, v in series.items():
            s = sums.setdefault(d[5:], [0.0, 0.0, 0])
            s[0] += v["hdd"]
            s[1] += v["cdd"]
            s[2] += 1
    if not sums:
        raise DeskError("no history came back")
    by = {k: {"hdd": round(h / n, 2), "cdd": round(c / n, 2), "tdd": round((h + c) / n, 2)}
          for k, (h, c, n) in sorted(sums.items())}
    out = {"years": "%d-%d" % (min(yrs), max(yrs)), "built_utc": iso(utcnow()), "by_mmdd": by}
    write_json(desk_path("normals.json"), out)
    print("Saved normals for %d calendar days from %s." % (len(by), out["years"]))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="Weather desk for natural gas")
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run", help="fetch forecasts and compare with the last run")
    r.add_argument("--models", default="ecmwf,gfs", help="ecmwf, gfs or both (default)")
    r.add_argument("--source", choices=["openmeteo", "nws"], default="openmeteo")
    r.add_argument("--days", type=int, default=16)
    r.add_argument("--offline", help="folder with saved openmeteo_<model>.json files (testing)")
    r.add_argument("--now", help="pretend the time is this UTC ISO time (testing)")
    n = sub.add_parser("normals", help="one-time: build normal demand from past weather")
    n.add_argument("--years", type=int, default=10)
    n.add_argument("--offline", help="folder with saved archive_<year>.json files (testing)")
    sub.add_parser("show", help="print the last saved result")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "normals":
            build_normals(a.years, a.offline)
        elif a.cmd == "show":
            st = read_json(desk_path("weather.json"))
            if not st:
                raise DeskError("nothing saved yet: run 'weather.py run' first")
            report(st["latest"])
        else:
            models = [m.strip() for m in getattr(a, "models", "ecmwf,gfs").split(",") if m.strip()]
            bad = [m for m in models if m not in MODELS]
            if bad:
                raise DeskError("unknown model(s): %s (use ecmwf, gfs)" % ", ".join(bad))
            run(models, getattr(a, "source", "openmeteo"), getattr(a, "days", 16),
                getattr(a, "offline", None), parse_iso(getattr(a, "now", None)))
    except (DeskError, OSError, ValueError) as e:
        print("weather: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
