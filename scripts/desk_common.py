"""Shared helpers for the nano gas desk. Standard library only (Python 3.8+).

Everything the desk saves goes in one folder: ./gas-desk/ in the folder you run
from, or the folder named by the NANO_GAS_DESK environment variable.
"""
import datetime as dt
import gzip
import json
import os
import ssl
import time
import urllib.error
import urllib.request

UA = "nano-gas-desk/1.0 (personal research; python-urllib)"

# CME Henry Hub natural gas contracts. point_value = dollars per $1.00 move in price.
CONTRACTS = {
    "MNG": {"name": "Micro Henry Hub Natural Gas (CME, 1,000 MMBtu)", "point_value": 1000.0, "tick": 0.001},
    "QG": {"name": "E-mini Henry Hub Natural Gas (CME, 2,500 MMBtu)", "point_value": 2500.0, "tick": 0.005},
    "NG": {"name": "Henry Hub Natural Gas (CME, 10,000 MMBtu)", "point_value": 10000.0, "tick": 0.001},
}


class DeskError(Exception):
    """A problem worth showing the user in one plain line."""


# ─── Files ───────────────────────────────────────────────────────────────────────
def desk_dir():
    d = os.environ.get("NANO_GAS_DESK") or os.path.join(os.getcwd(), "gas-desk")
    os.makedirs(d, exist_ok=True)
    return d


def desk_path(name):
    return os.path.join(desk_dir(), name)


def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except json.JSONDecodeError as e:
        raise DeskError("%s is not valid JSON (%s)" % (path, e))


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def read_text(path):
    if path.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8-sig") as f:
            return f.read()
    with open(path, "r", encoding="utf-8-sig") as f:
        return f.read()


# ─── Network ─────────────────────────────────────────────────────────────────────
_FALLBACK_CTX = []


def _fallback_context():
    """Certificates verified against another trusted bundle when Python's own is missing
    (common with python.org Python on macOS). Verification is never switched off."""
    if _FALLBACK_CTX:
        return _FALLBACK_CTX[0]
    candidates = []
    try:
        import certifi
        candidates.append(certifi.where())
    except ImportError:
        pass
    candidates += ["/etc/ssl/cert.pem", "/opt/homebrew/etc/openssl@3/cert.pem", "/usr/local/etc/openssl@3/cert.pem",
                   "/usr/local/etc/openssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt"]
    ctx = None
    for cafile in candidates:
        if os.path.exists(cafile):
            try:
                ctx = ssl.create_default_context(cafile=cafile)
                break
            except (ssl.SSLError, OSError):
                continue
    _FALLBACK_CTX.append(ctx)
    return ctx


def _cert_problem(e):
    reason = getattr(e, "reason", e)
    return isinstance(reason, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(reason)


def http_get(url, headers=None, timeout=30, retries=2, binary=False):
    h = {"User-Agent": UA, "Accept": "*/*", "Accept-Encoding": "gzip"}
    if headers:
        h.update(headers)
    last = None
    ctx = _FALLBACK_CTX[0] if _FALLBACK_CTX and _FALLBACK_CTX[0] else None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=h)
            try:
                resp = urllib.request.urlopen(req, timeout=timeout, context=ctx)
            except urllib.error.URLError as e:
                if ctx is None and _cert_problem(e) and _fallback_context() is not None:
                    ctx = _fallback_context()
                    resp = urllib.request.urlopen(req, timeout=timeout, context=ctx)
                else:
                    raise
            with resp as r:
                data = r.read()
                if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
                    data = gzip.decompress(data)
                return data if binary else data.decode("utf-8-sig", "replace")
        except urllib.error.HTTPError as e:
            last = "HTTP %s from %s" % (e.code, url.split("?")[0])
            if e.code in (400, 401, 403, 404):
                break
        except (urllib.error.URLError, OSError) as e:
            last = "could not reach %s (%s)" % (url.split("?")[0], getattr(e, "reason", e))
            if _cert_problem(e):
                last += ". Fix on a Mac: open /Applications/Python\\ 3*/Install\\ Certificates.command"
                break
        if attempt < retries:
            time.sleep(1.5 * (attempt + 1))
    raise DeskError(last or "request failed: " + url)


# ─── Time (New York rules without needing tzdata) ───────────────────────────────
def _nth_weekday(year, month, weekday, n):
    """n-th given weekday (Mon=0 .. Sun=6) of a month."""
    d = dt.date(year, month, 1)
    d += dt.timedelta(days=(weekday - d.weekday()) % 7)
    return d + dt.timedelta(weeks=n - 1)


def eastern_offset_hours(utc):
    """-4 during US daylight time (2nd Sunday of March to 1st Sunday of November), else -5."""
    u = utc.replace(tzinfo=None)
    start = dt.datetime.combine(_nth_weekday(u.year, 3, 6, 2), dt.time(7, 0))
    end = dt.datetime.combine(_nth_weekday(u.year, 11, 6, 1), dt.time(6, 0))
    return -4 if start <= u < end else -5


def to_et(utc):
    u = utc.replace(tzinfo=None)
    return u + dt.timedelta(hours=eastern_offset_hours(u))


def et_to_utc(et_naive):
    for off in (-4, -5):
        u = et_naive - dt.timedelta(hours=off)
        if eastern_offset_hours(u) == off:
            return u
    return et_naive + dt.timedelta(hours=5)


def utcnow():
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def from_ts(ts):
    return dt.datetime.fromtimestamp(int(ts), dt.timezone.utc).replace(tzinfo=None)


def iso(utc):
    return utc.replace(microsecond=0).isoformat() + "Z"


def parse_iso(text):
    if not text:
        return None
    t = str(text).rstrip("Z")
    try:
        return dt.datetime.fromisoformat(t)
    except ValueError:
        return None


def fmt_local(utc):
    """The same moment in this computer's own time zone, e.g. 'Thu 11 Dec 16:30 WAT'."""
    aware = utc.replace(tzinfo=dt.timezone.utc).astimezone()
    return aware.strftime("%a %d %b %H:%M %Z").strip()


def fmt_et(utc):
    return to_et(utc).strftime("%a %d %b %H:%M ET")


def hours_since(utc_iso, now=None):
    t = parse_iso(utc_iso)
    if t is None:
        return None
    return ((now or utcnow()) - t).total_seconds() / 3600.0


# ─── Natural gas calendar ────────────────────────────────────────────────────────
def next_eia_release(now_utc):
    """Next scheduled Weekly Natural Gas Storage Report: Thursday 10:30 ET.
    Holiday weeks move it (EIA posts the changes at ir.eia.gov/ngs/schedule.html)."""
    et = to_et(now_utc)
    days = (3 - et.weekday()) % 7
    cand = dt.datetime.combine(et.date() + dt.timedelta(days=days), dt.time(10, 30))
    if cand <= et:
        cand += dt.timedelta(days=7)
    return et_to_utc(cand)


def minutes_to_eia(now_utc):
    """Minutes from now to the nearest Thursday 10:30 ET release (negative = it just happened)."""
    nxt = next_eia_release(now_utc)
    prev = et_to_utc(to_et(nxt) - dt.timedelta(days=7))
    a = (nxt - now_utc).total_seconds() / 60.0
    b = (prev - now_utc).total_seconds() / 60.0
    return a if abs(a) <= abs(b) else b


def ng_market_open(now_utc):
    """CME Globex natural gas: Sunday 18:00 ET to Friday 17:00 ET, 17:00-18:00 ET break Mon-Thu."""
    et = to_et(now_utc)
    wd, t = et.weekday(), et.hour * 60 + et.minute
    if wd == 5:
        return False
    if wd == 6:
        return t >= 18 * 60
    if wd == 4:
        return t < 17 * 60
    return not (17 * 60 <= t < 18 * 60)


def sign(x, threshold=0.0):
    """+1 / -1 when x reaches +threshold / -threshold, else 0."""
    if x is None:
        return 0
    if x > 0 and x >= threshold:
        return 1
    if x < 0 and x <= -threshold:
        return -1
    return 0
