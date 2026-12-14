#!/usr/bin/env python3
"""Free 1-minute history from Dukascopy's public data feed, rolled up to 5-minute candles.

Dukascopy keeps one LZMA-compressed file of 1-minute BID candles per instrument per day:
  https://datafeed.dukascopy.com/datafeed/EURUSD/2026/00/05/BID_candles_min_1.bi5   (month counts from 00)
Each record is 24 bytes, big-endian: seconds after midnight UTC, open, close, low, high (integers in
points) and volume (float). Minutes with no trading come with volume 0 and are dropped.
Prices are spot/CFD prices, the same kind your MT5 shows, not futures.

  python3 dukascopy.py EURUSD 10        # last 10 days, prints a few 5-minute candles
"""
import datetime as dt
import lzma
import math
import os
import struct
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from desk_common import DeskError, http_get, utcnow

FEED = "https://datafeed.dukascopy.com/datafeed/%s/%04d/%02d/%02d/BID_candles_min_1.bi5"
# Desk market code -> Dukascopy instrument (only the markets on your MT5 watch list).
INSTRUMENT = {"GC": "XAUUSD", "SI": "XAGUSD", "CL": "LIGHTCMDUSD", "BZ": "BRENTCMDUSD", "NG": "GASCMDUSD",
              "NQ": "USATECHIDXUSD", "ES": "USA500IDXUSD", "YM": "USA30IDXUSD", "BTC": "BTCUSD"}
for _p in ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "NZDUSD", "EURGBP", "EURJPY", "GBPJPY",
           "AUDJPY", "EURCHF", "EURAUD", "GBPCHF", "CADJPY", "USDZAR", "USDMXN"]:
    INSTRUMENT[_p] = _p
REC = struct.Struct(">iiiiif")
CACHE = os.environ.get("DUKA_CACHE") or os.path.join(os.path.expanduser("~"), "duka-cache")
GAP = float(os.environ.get("DUKA_GAP", "0.3"))       # seconds between requests: Dukascopy answers 429 if rushed
_lock, _last = threading.Lock(), [0.0]


class Unavailable(Exception):
    pass


def _polite_get(url):
    """One request at a time with a gap; on 429/5xx wait longer and try again."""
    for attempt in range(7):
        with _lock:
            wait = _last[0] + GAP - time.time()
            if wait > 0:
                time.sleep(wait)
            _last[0] = time.time()
        try:
            return http_get(url, binary=True, timeout=40, retries=0)
        except DeskError as e:
            msg = str(e)
            if "HTTP 404" in msg:
                return b""
            if attempt == 6:
                raise Unavailable(msg)
            time.sleep((20 if "HTTP 429" in msg else 5) * (attempt + 1))


def _day_raw(inst, day):
    """The day's file bytes (cached on disk once the day is over), b"" if Dukascopy has none."""
    path = os.path.join(CACHE, inst, day.isoformat() + ".bi5")
    if os.path.exists(path):
        with open(path, "rb") as f:
            return f.read()
    data = _polite_get(FEED % (inst, day.year, day.month - 1, day.day))
    if day < utcnow().date() - dt.timedelta(days=1):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".part", "wb") as f:
            f.write(data)
        os.replace(path + ".part", path)
    return data


def _day_minutes(inst, day):
    if day.weekday() == 5 and inst != "BTCUSD":      # markets shut all Saturday
        return []
    try:
        raw = _day_raw(inst, day)
    except Unavailable:
        return None
    if not raw:
        return []
    try:
        buf = lzma.decompress(raw)
    except lzma.LZMAError:
        return []
    base = int((dt.datetime.combine(day, dt.time()) - dt.datetime(1970, 1, 1)).total_seconds())
    out = []
    for i in range(0, len(buf) - len(buf) % REC.size, REC.size):
        t, o, c, lo, hi, v = REC.unpack_from(buf, i)
        if v > 0:
            out.append((base + t, o, max(o, c, lo, hi), min(o, c, lo, hi), c))
    return out


def _scale(minutes, ref_price):
    """Dukascopy stores prices as integers in points; find the power of ten that matches the real price."""
    if not minutes:
        return 1.0
    closes = sorted(m[4] for m in minutes[:: max(1, len(minutes) // 500)])
    med = closes[len(closes) // 2]
    if not ref_price or med <= 0:
        raise DeskError("no reference price to scale Dukascopy points")
    k = min(range(0, 8), key=lambda k: abs(math.log(med / 10 ** k / ref_price)))
    ratio = med / 10 ** k / ref_price
    if not 0.5 < ratio < 2:
        raise DeskError("Dukascopy prices don't line up with the reference price (%.3g vs %.3g)" % (med / 10 ** k, ref_price))
    return float(10 ** k)


def bars_5m(code, days, ref_price, workers=3, end=None):
    """5-minute candles (t, open, high, low, close) for the last `days` days, through yesterday."""
    inst = INSTRUMENT.get(code)
    if not inst:
        raise DeskError("no Dukascopy instrument for %s" % code)
    end = end or utcnow().date() - dt.timedelta(days=1)
    span = [end - dt.timedelta(days=i) for i in range(days - 1, -1, -1)]
    with ThreadPoolExecutor(workers) as pool:
        per_day = list(pool.map(lambda d: _day_minutes(inst, d), span))
    missing = sum(1 for d in per_day if d is None)
    if missing > days * 0.03:
        raise DeskError("Dukascopy refused %d of %d days for %s" % (missing, days, inst))
    minutes = [m for day in per_day if day for m in day]
    if len(minutes) < 1000:
        raise DeskError("Dukascopy had only %d minutes for %s" % (len(minutes), inst))
    k = _scale(minutes, ref_price)
    bars, cur = [], None
    for t, o, h, l, c in minutes:
        b = t - t % 300
        if cur is None or cur[0] != b:
            if cur:
                bars.append(tuple(cur))
            cur = [b, o / k, h / k, l / k, c / k]
        else:
            cur[2], cur[3], cur[4] = max(cur[2], h / k), min(cur[3], l / k), c / k
    if cur:
        bars.append(tuple(cur))
    return bars


if __name__ == "__main__":
    code, n = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 5
    t0 = time.time()
    b = bars_5m(code, n, float(sys.argv[3]) if len(sys.argv) > 3 else None)
    print("%d candles in %.1fs; first %s; last %s" % (len(b), time.time() - t0, b[0], b[-1]))
