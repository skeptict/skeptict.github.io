#!/usr/bin/env python3
"""
Refresh the Hellscape Tracker (/hellscape/).

Reads   _data/hellscape/figures.json   figures, notes and sources (edited by hand)
        _data/hellscape/feeds.json     news feeds and topic words (edited by hand)
Writes  _data/hellscape/live.json      everything worked out by this script

What it does:
  1. Reads the figures whose sources publish open data, and keeps their history.
  2. Works out each change, and whether it is better or worse, from the numbers.
  3. Marks a hand-checked figure when its next report is due.
  4. Picks recent, on-topic headlines from the listed feeds.

If a source doesn't answer, its last good reading stays, with its real date.
If nothing at all answers, the script stops and changes nothing.

Needs only Python 3.9+ and curl. Nothing to install.

  python3 .github/scripts/update_hellscape.py                refresh
  python3 .github/scripts/update_hellscape.py --offline      recompute, no network
  python3 .github/scripts/update_hellscape.py --opml FILE    list the feeds in an
        exported subscriptions file, so you can choose which ones to add
  ... --opml FILE --add 3,17 --pillars conflict,governance   add those feeds
        (put --opinion at the end if they are commentary rather than news)
"""

import argparse
import csv
import html
import io
import json
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "_data" / "hellscape"
FIGURES, FEEDS, LIVE = DATA / "figures.json", DATA / "feeds.json", DATA / "live.json"

HEADLINES_PER_PILLAR = 4
ANALYSIS_PER_PILLAR = 2        # shown apart from the news, labelled as analysis and opinion
MAX_AGE_DAYS = 21              # general news
MAX_AGE_SPECIALIST_DAYS = 45   # expert outlets publish less often
BRIEF_DAYS = 45                # the written summary comes off the page after this
SMALL_CHANGE = 0.025           # under 2.5% counts as "little changed"

OWID = "https://ourworldindata.org/grapher/{}.csv?csvType=filtered&country=~OWID_WRL&time=2010..latest"
CLIMATE_PULSE = "https://sites.ecmwf.int/data/climatepulse/data/series/era5_daily_series_2t_global.csv"
COUPS_PAGE = "https://jonathanmpowell.com/coups/"
UCDP_PAGE = "https://ucdp.uu.se/downloads/"
KEV = "https://raw.githubusercontent.com/cisagov/kev-data/develop/known_exploited_vulnerabilities.json"

# Copernicus: 1991-2020 was 0.88 C warmer than 1850-1900 in the ERA5 record.
PREINDUSTRIAL_OFFSET = 0.88

TODAY = date.today()


# ---------------------------------------------------------------- helpers

def fetch(url, limit_mb=60, seconds=60):
    """Download a web address with curl and return its text."""
    if not url.startswith("https://"):
        raise ValueError("only https addresses are read")
    cmd = ["curl", "-fsSL", "--compressed", "--proto", "=https", "--proto-redir", "=https",
           "--retry", "2", "--connect-timeout", "15", "--max-time", str(seconds),
           "--max-filesize", str(limit_mb * 1024 * 1024),
           "-A", "Mozilla/5.0 (compatible; hellscape-tracker/2.0)", "--", url]
    run = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if run.returncode != 0:
        reason = run.stderr.decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError(reason[-1] if reason else "curl failed ({})".format(run.returncode))
    return run.stdout.decode("utf-8", "replace")


def load(path, default=None):
    if not path.exists() and default is not None:
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def nice_date(d, year=True):
    return "{} {}".format(d.strftime("%b"), d.day) + (", {}".format(d.year) if year else "")


def rounded(n):
    """187023 -> '187,000', 59 -> '59'."""
    if n >= 10000:
        n = int(round(n, -2))
    return "{:,}".format(int(round(n)))


def need(condition, message):
    if not condition:
        raise ValueError(message)


# ---------------------------------------------------------------- figures with open data
# Each reader returns: value, num, as_of, previous{as_of,num,value}, history[[label, number]...]
# and may add 'extra', a short sentence shown under the note.

def owid_world(slug):
    """Yearly totals for the world: {year: sum of all the columns}, plus the raw rows."""
    rows = list(csv.DictReader(io.StringIO(fetch(OWID.format(slug)))))
    rows = [r for r in rows if r.get("Code") == "OWID_WRL"]
    need(len(rows) >= 5, "too few rows")
    return {int(r["Year"]): r for r in rows}


def yearly(totals, show):
    years = sorted(totals)
    last, before = years[-1], years[-2]
    need(last - before == 1, "a year is missing")
    return {
        "value": show(totals[last]), "num": totals[last], "as_of": str(last),
        "previous": {"as_of": str(before), "num": totals[before], "value": show(totals[before])},
        "history": [[str(y), totals[y]] for y in years if y >= 2010],
    }


def read_owid_conflicts():
    kinds = ("Intrastate", "Interstate", "Extrasystemic")
    rows = owid_world("number-of-armed-conflicts")
    totals = {y: sum(int(float(r[k] or 0)) for k in kinds) for y, r in rows.items()}
    need(20 <= totals[max(totals)] <= 200, "value out of range")
    return yearly(totals, lambda n: str(n))


def read_owid_deaths():
    kinds = ("Intrastate", "Interstate", "Extrasystemic", "Non-state", "One-sided violence")
    rows = owid_world("deaths-in-armed-conflicts-by-type")
    totals = {y: sum(int(float(r[k] or 0)) for k in kinds) for y, r in rows.items()}
    need(20000 <= totals[max(totals)] <= 5000000, "value out of range")
    return yearly(totals, rounded)


def read_climate_pulse():
    days = {}
    for line in fetch(CLIMATE_PULSE).splitlines():
        m = re.match(r"(\d{4})-(\d\d)-(\d\d),[-\d.]+,[-\d.]+,(-?[\d.]+),", line)
        if m:
            days[date(int(m[1]), int(m[2]), int(m[3]))] = float(m[4])
    need(len(days) > 700, "too few days")
    last = max(days)
    need((TODAY - last).days < 45, "data stops on {}".format(last))

    def mean(end, count):
        got = [days[d] for d in (end - timedelta(n) for n in range(count)) if d in days]
        need(len(got) >= count * 0.95, "days missing")
        return sum(got) / len(got)

    now = mean(last, 365) + PREINDUSTRIAL_OFFSET
    before = mean(last - timedelta(365), min(365, len(days) - 365)) + PREINDUSTRIAL_OFFSET
    need(0.5 < now < 4, "value out of range")

    # The small line shows the same 12-month average as the headline figure, at each month's end.
    # (Single months would need their own pre-industrial baselines, not the yearly one used here.)
    ends = [d for d in days if (d + timedelta(1)).day == 1 and d < last and (last - d).days <= 730]
    history = [["the year to {} {}".format(d.strftime("%b"), d.year), round(mean(d, 365) + PREINDUSTRIAL_OFFSET, 2)]
               for d in sorted(ends) + [last]]
    recent = mean(last, 30)
    return {
        "value": "+{:.2f}°C".format(now), "num": round(now, 3), "as_of": "to " + nice_date(last),
        "previous": {"as_of": "the 12 months before", "num": round(before, 3), "value": "+{:.2f}°C".format(before)},
        "history": history,
        "extra": "The last 30 days ran {:.2f}°C {} the 1991–2020 average for the season.".format(
            abs(recent), "above" if recent >= 0 else "below"),
    }


def read_coups():
    page = fetch(COUPS_PAGE)
    links = re.findall(r"https://jonathanmpowell\.com/wp-content/uploads/[\w/.-]*?pt_(\d{8})[\w-]*\.csv", page)
    need(links, "no data file linked")
    stamp = max(links)
    url = re.search(r"https://jonathanmpowell\.com/wp-content/uploads/[\w/.-]*?pt_" + stamp + r"[\w-]*\.csv", page)[0]
    rows = [r for r in csv.DictReader(io.StringIO(fetch(url).lstrip("\ufeff"))) if (r.get("coup") or "").strip() in ("1", "2")]
    need(len(rows) > 400, "too few rows")
    edition = datetime.strptime(stamp, "%Y%m%d").date()
    count, listed = {}, {}
    for r in rows:
        y = int(r["year"])
        count[y] = count.get(y, 0) + 1
        listed.setdefault(y, []).append("{} ({})".format(
            r["country"].strip(), "succeeded" if r["coup"].strip() == "2" else "failed"))
    y = edition.year
    total = count.get(y, 0)
    return {
        "value": str(total), "num": total, "as_of": "{}, to {}".format(y, nice_date(edition, year=False)),
        "previous": {"as_of": "all of {}".format(y - 1), "num": count.get(y - 1, 0), "value": str(count.get(y - 1, 0))},
        "history": [[str(k), count.get(k, 0)] for k in range(y - 11, y)],
        "extra": " ".join("{}: {}.".format(k, ", ".join(listed[k])) for k in (y, y - 1) if k in listed),
    }


def read_kev():
    data = json.loads(fetch(KEV))
    added = [datetime.strptime(v["dateAdded"], "%Y-%m-%d").date() for v in data["vulnerabilities"]]
    need(len(added) > 1000, "list too short")
    end = datetime.strptime(data["dateReleased"][:10], "%Y-%m-%d").date()

    def window(stop, length):
        return sum(1 for d in added if 0 <= (stop - d).days < length)

    now, before = window(end, 365), window(end - timedelta(365), 365)
    # Trailing 12-month totals, one point a quarter. The list's first year was a bulk load.
    points = [end - timedelta(91 * k) for k in range(20)]
    history = [["the year to {} {}".format(p.strftime("%b"), p.year), window(p, 365)]
               for p in reversed(points) if p >= date(2023, 7, 1)]
    return {
        "value": str(now), "num": now, "as_of": "to " + nice_date(end),
        "previous": {"as_of": "the 12 months before", "num": before, "value": str(before)},
        "history": history,
    }




READERS = {
    "owid_conflicts": ("UCDP conflicts (Our World in Data)", read_owid_conflicts),
    "owid_deaths": ("UCDP deaths (Our World in Data)", read_owid_deaths),
    "climate_pulse": ("Copernicus Climate Pulse", read_climate_pulse),
    "coups": ("Powell & Thyne coups", read_coups),
    "kev": ("CISA exploited vulnerabilities", read_kev),
}


def read_ucdp_months(known):
    """Deaths recorded each month in UCDP's preliminary data. Adds the newest months to 'known'."""
    page = fetch(UCDP_PAGE)
    found = sorted({(int(y), int(m)) for y, m in re.findall(r"candidateged/GEDEvent_v(\d\d)_0_(\d{1,2})\.csv", page)})
    need(found, "no monthly file linked")
    months = dict(known)
    csv.field_size_limit(10 ** 7)
    for y, m in found[-3:]:
        if "20{:02d}-{:02d}".format(y, m) in months and (y, m) != found[-1]:
            continue
        text = fetch("https://ucdp.uu.se/downloads/candidateged/GEDEvent_v{:02d}_0_{}.csv".format(y, m), 150, 180)
        total = 0
        for r in csv.DictReader(io.StringIO(text)):
            if r["date_start"].startswith("20{:02d}-{:02d}".format(y, m)):
                total += int(float(r["best"] or 0))
        need(300 <= total <= 300000, "month total out of range ({})".format(total))
        months["20{:02d}-{:02d}".format(y, m)] = total
    return dict(sorted(months.items())[-24:])


# ---------------------------------------------------------------- headlines

def words(patterns):
    return re.compile(r"(?<![\w-])(?:" + "|".join(patterns) + r")(?![\w])", re.I)


def plain(text):
    text = re.sub(r"<[^>]+>", " ", html.unescape(text or ""))
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def parse_when(text):
    text = (text or "").strip()
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        when = None
    if when is None:
        try:
            when = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).date()


def parse_feed(text, site):
    """Read an RSS, RDF or Atom feed. Only links to the feed's own site are kept."""
    need("<!ENTITY" not in text, "feed defines its own entities")
    root = ET.fromstring(text.strip().encode("utf-8"))
    items = []
    for node in root.iter():
        if node.tag.split("}")[-1] not in ("item", "entry"):
            continue
        got = {}
        for child in node:
            tag = child.tag.split("}")[-1]
            if tag == "link" and child.get("href"):
                if child.get("rel", "alternate") == "alternate":
                    got.setdefault("link", child.get("href"))
            elif tag in ("title", "link", "description", "summary", "pubDate", "date", "published", "updated"):
                got.setdefault(tag, "".join(child.itertext()))
        title = plain(got.get("title"))
        when = parse_when(got.get("pubDate") or got.get("published") or got.get("date") or got.get("updated"))
        parts = urlsplit((got.get("link") or "").strip())
        host = parts.hostname or ""
        if not title or not when or parts.scheme != "https" or not (host == site or host.endswith("." + site)):
            continue
        items.append({
            "title": title if len(title) <= 180 else title[:177].rsplit(" ", 1)[0] + "…",
            "url": urlunsplit(("https", parts.netloc, parts.path, "", "")),   # no tracking codes
            "date": when, "summary": plain(got.get("description") or got.get("summary"))[:600],
        })
    need(items, "no stories in the feed")
    return items


def same_story(a, b):
    def key(t):
        return {w for w in re.findall(r"[a-z]{4,}", t.lower())} - {
            "after", "with", "from", "that", "this", "what", "says", "over", "their", "have", "about", "more", "into", "will"}
    ka, kb = key(a), key(b)
    return len(ka & kb) >= 3 or (min(len(ka), len(kb)) > 0 and len(ka & kb) / min(len(ka), len(kb)) >= 0.6)


def pick_headlines(feeds, stories, previous):
    topics = {p: words(w) for p, w in feeds["topics"].items()}
    skip = words(feeds["skip"])
    ranked = []
    for feed, items in stories:
        opinion = feed.get("kind") == "analysis"
        expert = bool(feed.get("specialist"))
        oldest = MAX_AGE_SPECIALIST_DAYS if expert else MAX_AGE_DAYS
        for it in items:
            age = (TODAY - it["date"]).days
            if age < -1 or age > oldest or skip.search(it["title"]) or not it["title"].isascii() and re.search(r"[\u0400-\u04ff\u0600-\u06ff\u3040-\u9fff]", it["title"]):
                continue
            for pillar in feed["pillars"]:
                in_title = {m.lower() for m in _all(topics[pillar], it["title"])}
                in_text = {m.lower() for m in _all(topics[pillar], it["summary"])} - in_title
                if not in_title and not (expert and in_text):
                    continue
                score = 3 * min(len(in_title), 3) + min(len(in_text), 3) + (2 if expert else 0) + max(0.0, 5 - age / 3.0)
                ranked.append((score, it["date"], (pillar, opinion), {
                    "title": it["title"], "url": it["url"], "publication": feed["name"],
                    "date": it["date"].isoformat(), "date_text": nice_date(it["date"], year=False),
                    "subscription": bool(feed.get("subscription"))}))
    ranked.sort(key=lambda r: (-r[0], -r[1].toordinal(), r[3]["title"]))

    out, used = {}, []
    for pillar, opinion in [(p, o) for o in (False, True) for p in topics]:
        chosen, most = [], ANALYSIS_PER_PILLAR if opinion else HEADLINES_PER_PILLAR
        for allowed in (1, 2):   # one story from each outlet first, then a second to fill up
            for _, _, slot, h in ranked:
                if slot != (pillar, opinion) or len(chosen) >= most:
                    continue
                if sum(h["publication"] == c["publication"] for c in chosen) >= allowed:
                    continue
                if any(h["url"] == u["url"] or same_story(h["title"], u["title"]) for u in used):
                    continue
                chosen.append(h)
                used.append(h)
        if not chosen:   # quiet week or feeds down: keep what we had, while it's still recent
            chosen = [h for h in previous.get((pillar, opinion), [])
                      if (TODAY - date.fromisoformat(h["date"])).days <= MAX_AGE_SPECIALIST_DAYS]
        out[(pillar, opinion)] = sorted(chosen, key=lambda h: h["date"], reverse=True)
    return out


def _all(pattern, text):
    return [m.group(0) for m in pattern.finditer(text)]


# ---------------------------------------------------------------- working out what the page shows

def spark(history, width=132, height=34, pad=4):
    """Turn a history into points for a small line on the page."""
    if len(history or []) < 5:
        return None
    ys = [p[1] for p in history]
    low, high = min(ys), max(ys)
    span = (high - low) or 1
    step = (width - 2 * pad) / (len(ys) - 1)
    pts = [(round(pad + i * step, 1), round(height - pad - (v - low) / span * (height - 2 * pad), 1)) for i, v in enumerate(ys)]

    def show(v):
        return "{:,}".format(v) if isinstance(v, int) else "{:g}".format(v)
    peak = ys.index(high)
    return {"points": " ".join("{},{}".format(*p) for p in pts), "x": pts[-1][0], "y": pts[-1][1],
            "from": history[0][0], "to": history[-1][0],
            "text": "From {} ({}) to {} ({}). Highest: {} ({}).".format(
                show(ys[0]), history[0][0], show(ys[-1]), history[-1][0], show(high), history[peak][0])}


def verdict(metric, reading):
    """Better, worse or flat, from the numbers alone."""
    prev, num = reading.get("previous"), reading.get("num")
    if not prev or num is None or prev.get("num") is None:
        return "none", ""
    was = "{} in {}".format(prev["value"], prev["as_of"])
    if prev["as_of"].startswith(("the 12", "all ", "end ", "the 20")):
        was = "{} {} {}".format(prev["value"], "at the" if prev["as_of"].startswith("end ") else "in", prev["as_of"])
    if prev["as_of"].startswith(("Dec", "Jan ", "Feb", "Mar", "Apr", "May ", "Jun ", "Jul ", "Aug", "Sep", "Oct", "Nov")) and re.search(r"\d", prev["as_of"][:7]):
        was = "{} on {}".format(prev["value"], prev["as_of"])
    if metric.get("compare") == "no":
        return "none", "Was " + was
    delta = (num - prev["num"]) / abs(prev["num"]) if prev["num"] else (1.0 if num else 0.0)
    if abs(delta) < SMALL_CHANGE:
        return "flat", "Little changed: " + was
    up = delta > 0
    word = "worse" if up == (metric["worse_when"] == "up") else "better"
    return word, "{} from {}".format("Up" if up else "Down", was)


def log_changes(figures, metrics, old, checked):
    """A short record of figures that moved, for the ones that don't move every week."""
    log = [c for c in old.get("changes", []) if (checked - date.fromisoformat(c["date"])).days <= 90]
    for m in (m for p in figures["pillars"] for m in p["metrics"]):
        was, now = old.get("metrics", {}).get(m["id"]), metrics[m["id"]]
        if m["cadence"] in ("Daily", "Weekly") or not was or not was["value"] or was["value"] == now["value"]:
            continue
        log.insert(0, {"date": checked.isoformat(), "date_text": nice_date(checked, year=False), "label": m["label"],
                       "was": was["value"], "now": now["value"], "as_of": now["as_of"]})
    return log[:6]


def build(figures, readings, months, headlines, sources, checked, old):
    live = {"about": "Written by .github/scripts/update_hellscape.py. Don't edit by hand.",
            "checked": checked.isoformat(), "checked_text": nice_date(checked),
            "totals": {"worse": 0, "better": 0, "flat": 0, "none": 0, "due": 0},
            "metrics": {}, "pillars": {}, "readings": readings, "ucdp_months": months, "sources": sources}
    for pillar in figures["pillars"]:
        tally = {"worse": 0, "better": 0, "flat": 0, "none": 0}
        for m in pillar["metrics"]:
            auto = readings.get(m.get("auto") or "")
            r = auto or m
            word, change = verdict(m, r)
            due = False
            if m.get("auto"):
                if auto:
                    read = date.fromisoformat(auto["read"])
                    status = "Updates itself, last read " + nice_date(read)
                    due = (checked - read).days > 45
                    if due:
                        status = "Source hasn’t answered since " + nice_date(read)
                else:
                    status = "Not read yet"
            else:
                expected = date.fromisoformat(m["next_due"])
                due = checked > expected
                status = m["cadence"]
                status += ". A newer figure should be out: not checked yet" if due else ". Next expected {} {}".format(expected.strftime("%b"), expected.year)
            extra = r.get("extra", "")
            if m["id"] == "deaths" and months:
                newest = max(months)
                y, mo = map(int, newest.split("-"))
                extra = "Preliminary count for {} {}: {} deaths.".format(date(y, mo, 1).strftime("%B"), y, rounded(months[newest]))
            live["metrics"][m["id"]] = {
                "value": r["value"], "as_of": r["as_of"], "change": change, "verdict": word,
                "extra": extra.strip(), "status": status, "due": due, "auto": bool(m.get("auto")),
                "spark": spark(r.get("history"))}
            tally[word] += 1
            live["totals"][word] += 1
            live["totals"]["due"] += due
        live["pillars"][pillar["id"]] = dict(tally, count=len(pillar["metrics"]), headlines=headlines.get((pillar["id"], False), []),
                                          analysis=headlines.get((pillar["id"], True), []))
    live["changes"] = log_changes(figures, live["metrics"], old, checked)
    written = date.fromisoformat(figures["brief"]["date"])
    live["brief"] = {"show": (checked - written).days <= BRIEF_DAYS, "date_text": nice_date(written)}
    return live


# ---------------------------------------------------------------- subscriptions file (OPML)

def opml(path, add, pillars, opinion):
    feeds = load(FEEDS)
    have = {f["url"] for f in feeds["feeds"]}
    found = []
    for node in ET.fromstring(Path(path).read_bytes()).iter("outline"):
        if node.get("xmlUrl"):
            found.append((node.get("title") or node.get("text") or "?", node.get("xmlUrl"), node.get("htmlUrl") or ""))
    if not add:
        for n, (title, url, _) in enumerate(found, 1):
            print("{:3}  {}{}".format(n, title, "   (already added)" if url in have else ""))
        print("\nNothing was changed. To add some:  --add 3,17 --pillars conflict,governance")
        return 0
    known = set(feeds["topics"])
    chosen = [p.strip() for p in (pillars or "").split(",") if p.strip()]
    if not chosen or not set(chosen) <= known:
        print("Name the sections with --pillars, from: " + ", ".join(sorted(known)))
        return 1
    for n in (int(x) for x in add.split(",")):
        title, url, home = found[n - 1]
        if not url.startswith("https://"):
            url = "https://" + url.split("://", 1)[-1]
        site = re.sub(r"^(www|feeds?|rss)\.", "", urlsplit(home or url).hostname or "")
        if url in have:
            print("Already there: " + title)
            continue
        try:
            print("Added {} ({} stories)".format(title, len(parse_feed(fetch(url), site))))
        except Exception as e:
            print("Left out {}: {}".format(title, e))
            continue
        feeds["feeds"].append({"name": title, "site": site, "url": url, "pillars": chosen, **({"kind": "analysis"} if opinion else {})})
    write_feeds(feeds)
    return 0


def write_feeds(feeds):
    """Keep feeds.json readable: one feed to a line."""
    lines = ["{", '  "about": {},'.format(json.dumps(feeds["about"], ensure_ascii=False)), '  "feeds": [']
    lines.append(",\n".join("    " + json.dumps(f, ensure_ascii=False) for f in feeds["feeds"]))
    lines += ["  ],", '  "topics": {']
    lines.append(",\n".join("    {}: {}".format(json.dumps(k), json.dumps(v, ensure_ascii=False)) for k, v in feeds["topics"].items()))
    lines += ["  },", '  "skip": ' + json.dumps(feeds["skip"], ensure_ascii=False), "}", ""]
    FEEDS.write_text("\n".join(lines), encoding="utf-8")


# ---------------------------------------------------------------- main

def attempt(name, job):
    try:
        return name, job(), None
    except Exception as e:
        return name, None, "{}: {}".format(type(e).__name__, str(e)[:160])


def main():
    ap = argparse.ArgumentParser(description="Refresh the Hellscape Tracker.")
    ap.add_argument("--offline", action="store_true", help="recompute the page without reading any source")
    ap.add_argument("--opml", help="list the feeds in an exported subscriptions file")
    ap.add_argument("--add", help="numbers from that list to add, such as 3,17")
    ap.add_argument("--pillars", help="sections those feeds can appear in")
    ap.add_argument("--opinion", action="store_true", help="those feeds are commentary, shown apart from news")
    args = ap.parse_args()
    if args.opml:
        return opml(args.opml, args.add, args.pillars, args.opinion)

    figures, feeds, old = load(FIGURES), load(FEEDS), load(LIVE, {})
    readings, months = old.get("readings", {}), old.get("ucdp_months", {})
    previous = {}
    for k, v in old.get("pillars", {}).items():
        previous[(k, False)], previous[(k, True)] = v.get("headlines", []), v.get("analysis", [])

    if args.offline:
        checked = date.fromisoformat(old["checked"]) if old.get("checked") else TODAY
        live = build(figures, readings, months, previous, old.get("sources", []), checked, old)
        LIVE.write_text(json.dumps(live, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print("Recomputed from what was already there.")
        return 0

    jobs = [("data:" + key, reader) for key, (_, reader) in READERS.items()]
    jobs.append(("months", lambda: read_ucdp_months(months)))
    jobs += [("feed:{}".format(i), (lambda f=f: parse_feed(fetch(f["url"]), f["site"]))) for i, f in enumerate(feeds["feeds"])]
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda j: attempt(*j), jobs))

    stories, sources, worked = [], [], 0
    for key, got, problem in results:
        kind, _, rest = key.partition(":")
        if kind == "data":
            name = READERS[rest][0]
            if got:
                readings[rest] = dict(got, read=TODAY.isoformat())
            detail = "{} ({})".format(got["value"], got["as_of"]) if got else problem
        elif kind == "months":
            name = "UCDP monthly deaths (preliminary)"
            months = got or months
            detail = "{}: {:,}".format(max(got), got[max(got)]) if got else problem
        else:
            feed = feeds["feeds"][int(rest)]
            name = "{} headlines{}".format(feed["name"], " ({})".format(feed["part"]) if feed.get("part") else "")
            if got:
                stories.append((feed, got))
            detail = "{} stories".format(len(got)) if got else problem
        ok = got is not None
        worked += ok
        sources.append({"name": name, "ok": ok})
        print("{}  {}: {}".format("ok     " if ok else "MISSED ", name, detail))

    if not worked:
        print("\nNo source answered, so nothing was changed.")
        return 1

    headlines = pick_headlines(feeds, stories, previous)
    live = build(figures, readings, months, headlines, sources, TODAY, old)
    LIVE.write_text(json.dumps(live, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print("\n{} of {} sources answered. Headlines: {}.".format(
        worked, len(sources), ", ".join("{} {}{}".format(len(v), k[0], " analysis" if k[1] else "") for k, v in headlines.items())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
