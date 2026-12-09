#!/usr/bin/env python3
"""Builds synthetic sample data in the same shapes the real sources return, so every
command can be tested without the internet. The numbers are made up."""
import csv
import gzip
import datetime as dt
import io
import json
import math
import os
import random
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "fixtures")
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
from weather import DEFAULT_CITIES  # noqa: E402
from desk_common import et_to_utc  # noqa: E402

rng = random.Random(7)


def write(name, obj, folder=OUT):
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, name), "w") as f:
        json.dump(obj, f)


def openmeteo(start, shift):
    res = []
    for name, lat, lon, w in DEFAULT_CITIES:
        base = 70 - (lat - 30) * 1.6            # colder further north
        days = [(start + dt.timedelta(days=i)).isoformat() for i in range(16)]
        temps = [round(base + 4 * math.sin(i / 3.0) + shift + rng.uniform(-2, 2), 1) for i in range(16)]
        temps[-1] = None                         # models often stop short of day 16
        res.append({"latitude": lat, "longitude": lon, "daily_units": {"temperature_2m_mean": "F"},
                    "daily": {"time": days, "temperature_2m_mean": temps}})
    return res


def archive(year):
    res = []
    d0 = dt.date(year, 1, 1)
    n = (dt.date(year + 1, 1, 1) - d0).days
    for name, lat, lon, w in DEFAULT_CITIES:
        base = 70 - (lat - 30) * 1.6
        days = [(d0 + dt.timedelta(days=i)).isoformat() for i in range(n)]
        temps = [round(base + 6 - 22 * math.cos(2 * math.pi * (i - 15) / 365.0) + rng.uniform(-6, 6), 1)
                 for i in range(n)]
        res.append({"daily": {"time": days, "temperature_2m_mean": temps}})
    return res


def wngsr(cur_week, level, prev, year_ago, five):
    cw = dt.date.fromisoformat(cur_week)
    return {"release_name": "Weekly Natural Gas Storage Report", "release_date": "2026-Dec-04 00:00:00",
            "current_week": cur_week, "week_ago": (cw - dt.timedelta(days=7)).isoformat(),
            "year_ago": (cw - dt.timedelta(days=364)).isoformat(), "5yr_avg": "5-year (2021-25) average",
            "series": [
                {"series_id": "png.nw2_epg0_swo_r31_bcf.w", "name": "east region", "data": [[cur_week, 800]]},
                {"series_id": "png.nw2_epg0_swo_r48_bcf.w", "name": "total lower 48 states",
                 "units": "billion cubic feet",
                 "calculated": {"5yr-avg": {"value": five, "revision_flag": False},
                                "net_change": {"value": level - prev, "revision_flag": False},
                                "pct-chg_5yr-avg": {"value": round(100.0 * (level - five) / five, 1)}},
                 "data": [[cur_week, level], [(cw - dt.timedelta(days=7)).isoformat(), prev],
                          [(cw - dt.timedelta(days=364)).isoformat(), year_ago]]}]}


def cot_rows(n=160):
    rows, net = [], -40000
    d = dt.date(2026, 12, 1)
    for i in range(n):
        net += rng.randint(-9000, 9000)
        net = max(-150000, min(120000, net))
        lng = 180000 + max(net, 0)
        sht = 180000 - min(net, 0)
        rows.append({"market_and_exchange_names": "NAT GAS NYME - NEW YORK MERCANTILE EXCHANGE",
                     "report_date_as_yyyy_mm_dd": (d - dt.timedelta(weeks=i)).isoformat() + "T00:00:00.000",
                     "cftc_contract_market_code": "023651", "open_interest_all": "1500000",
                     "m_money_positions_long_all": str(lng), "m_money_positions_short_all": str(sht),
                     "pct_of_oi_m_money_long_all": "12.0"})
        rows.append(dict(rows[-1], cftc_contract_market_code="03565B",
                         market_and_exchange_names="HENRY HUB - NEW YORK MERCANTILE EXCHANGE",
                         m_money_positions_long_all="1", m_money_positions_short_all="2"))
    return rows


def cot_zip(rows, path):
    buf = io.StringIO()
    cols = ["Market_and_Exchange_Names", "Report_Date_as_YYYY-MM-DD", "CFTC_Contract_Market_Code",
            "Open_Interest_All", "M_Money_Positions_Long_All", "M_Money_Positions_Short_All",
            "Pct_of_Open_Interest_All"]
    w = csv.writer(buf)
    w.writerow(cols)
    for r in rows:
        w.writerow([r["market_and_exchange_names"], r["report_date_as_yyyy_mm_dd"][:10],
                    r["cftc_contract_market_code"], r["open_interest_all"], r["m_money_positions_long_all"],
                    r["m_money_positions_short_all"], "100.0"])
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("f_year.txt", buf.getvalue())


def yahoo(end_et_date, days=60):
    """5-minute NG-like candles: trending legs with pullbacks, CME hours, no weekends."""
    ts, o_, h_, l_, c_ = [], [], [], [], []
    px, drift, left = 4.20, 0.0, 0
    d = end_et_date - dt.timedelta(days=days)
    while d <= end_et_date:
        for k in range(288):
            et = dt.datetime.combine(d, dt.time(0, 0)) + dt.timedelta(minutes=5 * k)
            wd, t = et.weekday(), et.hour * 60 + et.minute
            if wd == 5 or (wd == 6 and t < 18 * 60) or (wd == 4 and t >= 17 * 60) or (17 * 60 <= t < 18 * 60):
                continue
            if left <= 0:
                drift = rng.choice([-1, 1]) * rng.uniform(0.00005, 0.0003)
                left = rng.randint(40, 160)
            left -= 1
            vol = 0.0022 if 9 * 60 <= t < 14 * 60 + 30 else 0.0011
            o = px
            c = max(1.0, o * (1 + drift + rng.gauss(0, vol)))
            h = max(o, c) * (1 + abs(rng.gauss(0, vol / 2)))
            low = min(o, c) * (1 - abs(rng.gauss(0, vol / 2)))
            u = et_to_utc(et)
            ts.append(int((u - dt.datetime(1970, 1, 1)).total_seconds()))
            o_.append(round(o, 3))
            h_.append(round(h, 3))
            l_.append(round(low, 3))
            c_.append(round(c, 3))
            px = c
        d += dt.timedelta(days=1)
    # Yahoo sometimes returns empty slots as nulls
    o_[5] = h_[5] = l_[5] = c_[5] = None
    return {"chart": {"result": [{"meta": {"symbol": "NG=F", "exchangeTimezoneName": "America/New_York",
                                           "gmtoffset": -18000},
                                  "timestamp": ts,
                                  "indicators": {"quote": [{"open": o_, "high": h_, "low": l_, "close": c_,
                                                            "volume": [100] * len(ts)}]}}], "error": None}}


def main():
    run1 = os.path.join(OUT, "run1")
    run2 = os.path.join(OUT, "run2")
    start = dt.date(2026, 12, 9)
    for m in ("ecmwf_ifs025", "gfs_seamless"):
        key = "ecmwf" if m.startswith("ecmwf") else "gfs"
        write("openmeteo_%s.json" % key, openmeteo(start, 0.0), run1)
        write("openmeteo_%s.json" % key, openmeteo(start, -3.0), run2)    # second run comes in colder
    for y in (2024, 2025):
        write("archive_%d.json" % y, archive(y), os.path.join(OUT, "archive"))
    write("wngsr.json", wngsr("2026-11-27", 3910, 3922, 3950, 3860), run1)
    write("wngsr.json", wngsr("2026-12-04", 3790, 3910, 3870, 3800), run2)
    rows = cot_rows()
    write("cot.json", rows, run1)
    write("cot.json", rows, run2)
    with gzip.open(os.path.join(OUT, "yahoo_ng_5m.json.gz"), "wt") as f:
        json.dump(yahoo(dt.date(2026, 12, 9)), f)
    print("fixtures written to %s" % OUT)


if __name__ == "__main__":
    main()
