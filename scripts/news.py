#!/usr/bin/env python3
"""News desk: free natural gas headlines in one list.

Sources (free RSS feeds): Google News searches for natural gas prices, Henry Hub and
LNG, plus the EIA's "Today in Energy" articles. Each headline is tagged by topic
(weather, storage, LNG, supply, policy) so the war room can show what's driving talk.
Headlines are for context, not signals: by the time news is free, it is priced in.

  python3 news.py run
  python3 news.py show
"""
import argparse
import datetime as dt
import email.utils
import os
import re
import sys
import urllib.parse
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from desk_common import DeskError, desk_path, http_get, iso, read_json, read_text, utcnow, write_json  # noqa: E402

GOOGLE = "https://news.google.com/rss/search?%s"
FEEDS = [
    ("Google News", GOOGLE % urllib.parse.urlencode({"q": "natural gas prices when:2d", "hl": "en-US", "gl": "US",
                                                     "ceid": "US:en"})),
    ("Google News", GOOGLE % urllib.parse.urlencode({"q": "\"Henry Hub\" when:3d", "hl": "en-US", "gl": "US",
                                                     "ceid": "US:en"})),
    ("Google News", GOOGLE % urllib.parse.urlencode({"q": "LNG exports natural gas when:3d", "hl": "en-US",
                                                     "gl": "US", "ceid": "US:en"})),
    ("EIA", "https://www.eia.gov/rss/todayinenergy.xml"),
]
TAGS = [
    ("weather", r"\b(cold|freez|frigid|arctic|polar|snow|storm|heat ?wave|hot|warm|mild|forecast|winter|temperature)"),
    ("storage", r"\b(storage|inventor|stockpile|withdraw|inject|EIA)"),
    ("LNG", r"\b(LNG|liquefied|export|feedgas|Freeport|Sabine|Plaquemines|Corpus)"),
    ("supply", r"\b(production|output|rig count|drill|pipeline|Permian|Haynesville|Appalachia|shut-?in)"),
    ("policy", r"\b(tariff|sanction|regulat|Congress|White House|FERC|DOE|ban)"),
]
KEEP = 60


def parse_feed(text, source):
    out = []
    root = ET.fromstring(text.lstrip("﻿").encode("utf-8"))
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub = item.findtext("pubDate")
        src = item.find("source")
        who = (src.text.strip() if src is not None and src.text else source)
        if " - " in title:
            head, tail = title.rsplit(" - ", 1)
            if tail.strip() == who or len(tail) < 40:
                title, who = head.strip(), tail.strip()
        when = None
        if pub:
            try:
                t = email.utils.parsedate_to_datetime(pub)
                when = iso(t.astimezone(dt.timezone.utc).replace(tzinfo=None))
            except (TypeError, ValueError):
                when = None
        if title and link.startswith(("https://", "http://")):
            tags = [name for name, rx in TAGS if re.search(rx, title, flags=re.I)]
            out.append({"title": title, "link": link, "source": who, "published_utc": when, "tags": tags})
    return out


def run(offline_dir=None, now=None, quiet=False):
    now = now or utcnow()
    items, errors = [], []
    feeds = FEEDS if not offline_dir else [(f, os.path.join(offline_dir, f)) for f in sorted(os.listdir(offline_dir))
                                           if f.endswith(".xml")]
    for source, url in feeds:
        try:
            text = read_text(url) if offline_dir else http_get(url, headers={"Accept": "application/rss+xml, application/xml;q=0.9, text/xml;q=0.9, */*;q=0.8"})
            items.extend(parse_feed(text, "EIA" if "eia" in source.lower() else
                                    "Google News" if offline_dir or source == "Google News" else source))
        except (DeskError, ET.ParseError, ValueError, OSError) as e:
            errors.append("%s: %s" % (source, str(e)[:100]))
    seen, uniq = set(), []
    for it in sorted(items, key=lambda x: x["published_utc"] or "", reverse=True):
        base = re.sub(r"\s+-\s+[^-]{2,40}$", "", it["title"])          # drop a trailing " - Publisher"
        key = re.sub(r"\W+", " ", base.lower()).strip()[:90]
        if key in seen:
            continue
        seen.add(key)
        uniq.append(it)
    if not uniq and errors:
        raise DeskError("no headlines: " + "; ".join(errors))
    counts = {}
    for it in uniq[:30]:
        for t in it["tags"]:
            counts[t] = counts.get(t, 0) + 1
    out = {"fetched_utc": iso(now), "items": uniq[:KEEP], "tag_counts": counts, "errors": errors}
    write_json(desk_path("news.json"), out)
    if not quiet:
        report(out)
    return out


def report(out):
    print("NEWS DESK  (%d headlines)" % len(out["items"]))
    if out.get("tag_counts"):
        print("  Talk is about: " + ", ".join("%s %d" % kv for kv in sorted(out["tag_counts"].items(), key=lambda x: -x[1])))
    for it in out["items"][:12]:
        print("  - [%s] %s (%s)" % (",".join(it["tags"]) or "-", it["title"][:110], it["source"]))
    for e in out.get("errors", []):
        print("  ! " + e)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Natural gas headlines")
    ap.add_argument("cmd", nargs="?", default="run", choices=["run", "show"])
    ap.add_argument("--offline", help="folder of saved RSS .xml files (testing)")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "show":
            out = read_json(desk_path("news.json"))
            if not out:
                raise DeskError("no headlines yet: run 'news.py run'")
            report(out)
        else:
            run(a.offline)
    except (DeskError, OSError, ValueError) as e:
        print("news: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
