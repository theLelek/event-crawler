#!/usr/bin/env python3
"""Finds tech events that match interests.md and tells you about new ones. See README.md."""
import argparse
import fcntl
import hashlib
import html
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode, urlsplit

HERE = Path(__file__).resolve().parent
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "event-crawler"
CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
UNIT_DIR = CONFIG_HOME / "systemd/user"
KEY_FILE = CONFIG_HOME / "event-crawler/env"
CONFS_TECH = "https://raw.githubusercontent.com/tech-conferences/conference-data/main/conferences"
CONFS_TOPICS = {"security": "security", "data": "data", "general": "developer", "opensource": "open-source",
                "python": "python", "golang": "golang", "java": "java", "javascript": "javascript",
                "typescript": "typescript", "kotlin": "kotlin", "php": "php"}
FAILURES_BEFORE_ALERT = 3


# ---------- helpers ----------

def fetch(url, missing_ok=False):
    req = urllib.request.Request(url, headers={"User-Agent": "event-crawler/1.0"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code == 404 and missing_ok:
                return None
            if e.code < 500 or attempt == 2:
                raise
        except OSError:
            if attempt == 2:
                raise
        time.sleep(3 * (attempt + 1))


def clean(text):
    """Collapse whitespace and drop control characters (the text comes from strangers)."""
    text = re.sub(r"\s+", " ", str(text or ""))
    return "".join(c for c in text if c.isprintable()).strip()


def make_event(name, url, start, end=None, city="", country="", tags=(), online=False,
               source="", cfp=None, apply=None):
    url = clean(url)
    return {"name": clean(name), "url": url if url.startswith(("https://", "http://")) else "",
            "start": start, "end": max(end or start, start), "city": clean(city),
            "country": clean(country), "tags": [clean(t).lower() for t in tags],
            "online": bool(online), "source": source, "cfp": cfp, "apply": apply}


def iso_from_ms(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).date().isoformat()


# ---------- sources: each returns a list of events ----------

def src_developers_events(cfg):
    out = []
    for e in json.loads(fetch("https://developers.events/all-events.json")):
        if not e.get("date") or e.get("status") == "closed":
            continue
        cfp = (e.get("cfp") or {}).get("untilDate")
        out.append(make_event(
            e["name"], e.get("hyperlink"), iso_from_ms(e["date"][0]), iso_from_ms(e["date"][-1]),
            e.get("city"), e.get("country"), [t["value"] for t in e.get("tags", []) if t.get("key") != "language"],
            e.get("country") == "Online" or "online" in (e.get("location") or "").lower(),
            "developers.events", iso_from_ms(cfp) if cfp else None))
    return out


def src_confs_tech(cfg):
    out, year = [], date.today().year
    for y in (year, year + 1):
        for topic, tag in CONFS_TOPICS.items():
            raw = fetch(f"{CONFS_TECH}/{y}/{topic}.json", missing_ok=True)
            for e in json.loads(raw) if raw else []:
                out.append(make_event(e["name"], e.get("url"), e["startDate"], e.get("endDate"),
                                      e.get("city"), e.get("country"), [tag], e.get("online"),
                                      "confs.tech", e.get("cfpEndDate")))
    return out


class FossParser(HTMLParser):
    """foss.events marks its rows up with schema.org microdata."""

    def __init__(self):
        super().__init__()
        self.rows, self.row, self.grab, self.badge = [], None, None, False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "tr":
            self.row = {} if "schema.org/Event" in (a.get("itemtype") or "") else None
        if self.row is None:
            return
        prop = a.get("itemprop")
        if tag in ("meta", "link"):
            if prop:
                self.row.setdefault(prop, a.get("content") or a.get("href") or "")
        elif tag == "span":
            self.badge = "badge" in (a.get("class") or "")
            wanted = prop in ("name", "addressLocality", "addressCountry") and prop not in self.row
            self.grab = prop if wanted else None

    def handle_data(self, data):
        if self.row is None:
            return
        if self.grab:
            self.row[self.grab] = self.row.get(self.grab, "") + data
        elif self.badge and data.strip().lower() == "online":
            self.row["online"] = True

    def handle_endtag(self, tag):
        if tag == "span":
            self.grab, self.badge = None, False
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None


def src_foss_events(cfg):
    p = FossParser()
    p.feed(fetch("https://foss.events/"))
    return [make_event(r["name"], r.get("url"), r["startDate"], r.get("endDate"), r.get("addressLocality"),
                       r.get("addressCountry"), ["open-source"], r.get("online"), "foss.events")
            for r in p.rows if r.get("name") and r.get("startDate")]


def src_ctftime(cfg):
    now = int(time.time())
    out = []
    for e in json.loads(fetch(f"https://ctftime.org/api/v1/events/?limit=200&start={now}&finish={now + 90 * 86400}")):
        onsite = e.get("onsite", False)
        rating = f"ctftime rating {e.get('weight') or 0:.0f} of 100"
        out.append(make_event(e["title"], e.get("url") or e.get("ctftime_url"), e["start"][:10], e["finish"][:10],
                              e.get("location") if onsite else "", "", ["ctf", rating], not onsite, "ctftime"))
    return out


def src_hacktrack(cfg):
    """European hackathons, many of them announced only a few weeks ahead."""
    return [make_event(e["name"], e.get("url"), e["date_start"][:10], (e.get("date_end") or e["date_start"])[:10],
                       e.get("city"), e.get("country_code"), ["hackathon", *(e.get("topics") or [])],
                       source="hacktrack-eu")
            for e in json.loads(fetch("https://hacktrack-eu.vercel.app/api/hackathons?status=upcoming"))["data"]]


def src_dev_events(cfg):
    """dev.events describes the events on its pages in schema.org JSON-LD."""
    page = fetch("https://dev.events/hackathons/EU")
    blocks = [json.loads(b) for b in re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', page, re.S)]
    listed = [b for b in blocks if isinstance(b, dict) and b.get("startDate")]
    if not listed:  # the page always carries at least one promoted event
        raise ValueError("returned no events, format may have changed")
    out = []
    for e in listed:
        about = e.get("description") or ""
        if "hackathon" not in f"{e['name']} {about}".lower():
            continue  # promoted event
        place = about.rpartition(" in ")[2] if " in " in about else ""
        city, _, country = place.rpartition(", ")
        out.append(make_event(e["name"], e.get("url"), e["startDate"][:10], (e.get("endDate") or e["startDate"])[:10],
                              city, country, ["hackathon"], "Online" in (e.get("eventAttendanceMode") or ""),
                              "dev.events"))
    return out


LUMA_NAMES = re.compile(r"hack|buildathon|datathon|game ?jam|\bctf\b", re.I)


def src_luma(cfg):
    """Luma's public event search, set up in config.toml. It is fuzzy, so unrelated hits are dropped."""
    conf = cfg.get("luma", {})

    # "hackathon" near a point and "hackathon <city>" give different results, so both are used.
    queries = [{"query": q} for q in conf.get("searches", [])]
    queries += [{"query": "hackathon", "latitude": lat, "longitude": lon} for lat, lon in conf.get("around", [])]

    def ask(query):
        url = "https://api.luma.com/discover/get-paginated-events?" + urlencode({"pagination_limit": 50, **query})
        return json.loads(fetch(url))["entries"]

    found = {}
    for query in queries:
        found |= {x["event"]["url"]: x["event"] for x in ask(query)}
        time.sleep(1)  # Luma turns away bursts of requests
    out = []
    for e in found.values():
        geo, zone = e.get("geo_address_info") or {}, e.get("timezone") or ""
        # Some organisers hide the place; the time zone still tells the continent.
        near = geo["country_code"] in conf.get("countries", []) if geo.get("country_code") else zone.startswith("Europe/")
        if not near or not (LUMA_NAMES.search(e["name"]) or geo.get("region") in conf.get("everything_in", [])):
            continue
        out.append(make_event(e["name"], f"https://luma.com/{e['url']}", e["start_at"][:10],
                              (e.get("end_at") or e["start_at"])[:10], geo.get("city"), geo.get("country"),
                              ["luma"] if geo.get("country_code") else ["luma", f"place hidden, time zone {zone}"],
                              e.get("location_type") == "online", "luma"))
    return out


def day_month_year(text):
    return datetime.strptime(text, "%d %b %Y").date()


def src_aisafety(cfg):
    """Camps, bootcamps and short courses about AI and reasoning, such as ESPR. Long fellowships are left out."""
    page = fetch("https://aisafety.com/training")
    out, cards = [], re.findall(r'<li id="rec\w+"[^>]*data-card.*?</li>', page, re.S)
    if not cards:
        raise ValueError("returned no events, format may have changed")
    for card in cards:
        link = re.search(r'<h3><a href="([^"]+)"[^>]*>(.*?)<', card, re.S)
        text = html.unescape(re.sub(r"<[^>]+>", "\n", card))
        dates = re.search(r"(\d+) (day|week)s? · Starts (\d+ \w{3} \d{4})", text)
        if not link or not dates or "Applications closed" in text:
            continue  # too late, no exact date yet, or months long
        days = int(dates[1]) * (7 if dates[2] == "week" else 1)
        if days > 31:
            continue
        start = day_month_year(dates[3])
        place = re.search(r"Location\s*:\s*([^\n]+)", text)
        place = place[1].strip() if place else ""
        deadline = re.search(r"Apply by (\d+ \w{3} \d{4})", text)
        deadline = day_month_year(deadline[1]).isoformat() if deadline else None
        if deadline and deadline < date.today().isoformat():
            continue
        about = re.search(r'<p class="paragraph-small[^>]*>(.*?)</p>', card, re.S)
        about = html.unescape(re.sub(r"<[^>]+>", "", about[1])) if about else ""
        city, _, country = place.rpartition(", ")
        out.append(make_event(html.unescape(link[2]), html.unescape(link[1]).split("?utm_")[0], start.isoformat(),
                              (start + timedelta(days=days - 1)).isoformat(), city, country,
                              ["camp or course, needs an application", about], place == "Online",
                              "aisafety.com", apply=deadline))
    return out


def parse_ics(text, source):
    text = re.sub(r"\r?\n[ \t]", "", text)  # unfold continuation lines
    out = []
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, re.S):
        block = re.sub(r"BEGIN:VALARM.*?END:VALARM", "", block, flags=re.S)
        f = {}
        for line in block.splitlines():
            m = re.match(r"([A-Z-]+)(?:;(?:\"[^\"]*\"|[^\":])*)?:(.*)", line)
            if m:
                f.setdefault(m[1], re.sub(r"\\([,;\\])", r"\1", re.sub(r"\\[nN]", " ", m[2])))
        if not f.get("DTSTART") or f.get("STATUS") == "CANCELLED":
            continue
        start = datetime.strptime(f["DTSTART"][:8], "%Y%m%d").date()
        end = datetime.strptime((f.get("DTEND") or f["DTSTART"])[:8], "%Y%m%d").date()
        if "T" not in f.get("DTEND", "T") and end > start:
            end -= timedelta(days=1)  # all-day DTEND is exclusive
        out.append(make_event(f.get("SUMMARY"), f.get("URL"), start.isoformat(), end.isoformat(),
                              f.get("LOCATION"), source=source))
    return out


def parse_feed(text, source):
    """RSS 2.0 or Atom -> [{title, url, date}]"""
    posts = []
    for item in ET.fromstring(text.encode()).iter():
        if item.tag.split("}")[-1] not in ("item", "entry"):
            continue
        f = {}
        for child in item:
            f.setdefault(child.tag.split("}")[-1], child.get("href") or child.text or "")
        when = f.get("pubDate") or f.get("published") or f.get("updated") or ""
        try:
            day = parsedate_to_datetime(when).date().isoformat()
        except ValueError:
            day = when[:10]
        url = clean(f.get("link"))
        posts.append({"title": clean(html.unescape(f.get("title", ""))), "date": day, "source": source,
                      "url": url if url.startswith("http") else ""})
    return posts


# ---------- merging, remembering ----------

def has_word(word, text):
    return re.search(r"(?<!\w)" + re.escape(word.lower()) + r"(?!\w)", text) is not None


def norm_name(event):
    words = re.findall(r"\w+", event["name"].lower())
    drop = set(re.findall(r"\w+", event["country"].lower()))
    kept = [w for w in words if not re.fullmatch(r"\d+(st|nd|rd|th)?", w) and w not in drop]
    return "".join(kept or words)  # joined, so "Linux-Tage" equals "Linuxtage"


def norm_url(event):
    u = urlsplit(event["url"])
    return (u.netloc.removeprefix("www.") + u.path.rstrip("/")).lower()


def keys_of(event):
    """Identity of an event across sources. Includes the month, so next year's edition is new again."""
    return [f"{k}|{event['start'][:7]}" for k in (norm_name(event), norm_url(event)) if k]


def merge(events):
    """The same conference is usually listed by several sources; keep one entry."""
    out, index = [], {}
    for e in sorted(events, key=lambda e: e["start"]):
        ids = [k for k in (norm_name(e), norm_url(e)) if k]
        match = next((o for k in ids for o in index.get(k, [])
                      if abs((date.fromisoformat(o["start"]) - date.fromisoformat(e["start"])).days) <= 3), None)
        if match:
            for field in ("url", "city", "country", "cfp"):
                match[field] = match[field] or e[field]
            match["apply"] = match.get("apply") or e.get("apply")
            match["online"] = match["online"] or e["online"]
            for field in ("reason", "tickets"):  # set on events found by the AI
                if e.get(field):
                    match.setdefault(field, e[field])
            match["tags"] = sorted(set(match["tags"]) | set(e["tags"]))
            match["keys"] = sorted(set(match["keys"]) | set(keys_of(e)))
        else:
            match = {**e, "keys": keys_of(e)}
            out.append(match)
        for k in ids:
            index.setdefault(k, []).append(match)
    return sorted(out, key=lambda e: (e["start"], e["name"]))


def upcoming(state):
    """Everything known from the feeds, whether it fits or not."""
    today = date.today().isoformat()
    return merge(e for s in state["events"].values() for e in s if e["end"] >= today)


def verdict(state, event):
    return next((state["judged"][k] for k in event["keys"] if k in state["judged"]), None)


def picks(state):
    """What the AI selected from the feeds plus what it found on the web."""
    today = date.today().isoformat()
    chosen = []
    for e in upcoming(state):
        v = verdict(state, e)
        if v and v["reason"]:
            chosen.append({**e, "reason": v["reason"]})
    return merge(chosen + [e for e in state["found"] if e["end"] >= today])


def load_state():
    state = {"events": {}, "judged": {}, "found": [], "interests": "", "seen": {}, "seen_posts": [], "failures": {}}
    try:
        state.update(json.loads((STATE_DIR / "state.json").read_text()))
    except FileNotFoundError:
        pass
    return state


def save_state(state):
    cutoff = (date.today() - timedelta(days=60)).isoformat()
    state["seen"] = {k: end for k, end in state["seen"].items() if end >= cutoff}
    state["judged"] = {k: v for k, v in state["judged"].items() if v["end"] >= cutoff}
    write_atomic(STATE_DIR / "state.json", json.dumps(state))


def write_atomic(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text)
    tmp.replace(path)


# ---------- output ----------

def when(e):
    return e["start"] if e["start"] == e["end"] else f"{e['start']} – {e['end'][5:]}"


def where(e):
    parts = [p for p in (e["city"], e["country"]) if p and p.lower() != "online"]
    if e["online"]:
        parts.append("online")
    return ", ".join(dict.fromkeys(parts)) or "?"


def print_events(events):
    for e in events:
        print(f"{when(e):<19} {e['name']}  ({where(e)})")
        for line in (e.get("reason"), e.get("tickets") and f"Tickets: {e['tickets']}", e["url"]):
            if line:
                print(f"{'':<19} {line}")
        if e["cfp"] and e["cfp"] >= date.today().isoformat():
            print(f"{'':<19} Call for papers open until {e['cfp']}")
        if e.get("apply"):
            print(f"{'':<19} Apply by {e['apply']}")


def ics_text(value):
    return re.sub(r"([\\,;])", r"\\\1", value)


def fold(line):
    """RFC 5545: lines are at most 75 bytes."""
    out, cur = [], ""
    for ch in line:
        if len((cur + ch).encode()) > 74:
            out.append(cur)
            cur = " "
        cur += ch
    return "\r\n".join(out + [cur])


def to_ics(events):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//event-crawler//EN", "X-WR-CALNAME:Tech events"]
    for e in events:
        end = date.fromisoformat(e["end"]) + timedelta(days=1)
        uid = hashlib.sha256(f"{norm_name(e)}|{e['start'][:7]}".encode()).hexdigest()[:32]
        lines += ["BEGIN:VEVENT", f"UID:{uid}@event-crawler", f"DTSTAMP:{stamp}",
                  f"DTSTART;VALUE=DATE:{e['start'].replace('-', '')}", f"DTEND;VALUE=DATE:{end:%Y%m%d}",
                  f"SUMMARY:{ics_text(e['name'])}", f"LOCATION:{ics_text(where(e))}"]
        lines += [f"URL:{e['url']}"] if e["url"] else []
        lines += [f"DESCRIPTION:{ics_text(e['reason'])}"] if e.get("reason") else []
        lines += ["TRANSP:TRANSPARENT", "END:VEVENT"]
    return "\r\n".join(map(fold, lines + ["END:VCALENDAR"])) + "\r\n"


def send(title, body, cfg):
    """Returns True if at least one channel accepted the message."""
    conf, ok = cfg.get("notify", {}), False
    if conf.get("desktop", True) and shutil.which("notify-send"):
        r = subprocess.run(["notify-send", "-a", "event-crawler", "-u", "critical", "--", title,
                            html.escape(body, quote=False)], timeout=30)
        ok = r.returncode == 0
    if conf.get("ntfy_url"):
        try:
            req = urllib.request.Request(conf["ntfy_url"], data=f"{title}\n\n{body}".encode(), method="POST")
            urllib.request.urlopen(req, timeout=30).close()
            ok = True
        except OSError as e:
            print(f"ntfy failed: {e}", file=sys.stderr)
    return ok


# ---------- commands ----------

def refresh(cfg, state):
    """Fetch all feeds into state. Returns (ticket news, all sources failed)."""
    sources = {"developers.events": src_developers_events, "confs.tech": src_confs_tech,
               "foss.events": src_foss_events, "ctftime": src_ctftime,
               "hacktrack-eu": src_hacktrack, "dev.events": src_dev_events,
               "luma": src_luma, "aisafety.com": src_aisafety}
    for c in cfg.get("calendar", []):
        sources[f"calendar {c['name']}"] = lambda cfg, c=c: parse_ics(fetch(c["url"]), c["name"])
    feeds, posts, failed = cfg.get("feed", []), [], 0

    def attempt(name, fn):
        nonlocal failed
        try:
            result = fn()
            # These always list something, so nothing means their format changed.
            if not result and name in ("developers.events", "foss.events", "confs.tech"):
                raise ValueError("returned no events, format may have changed")
            state["failures"].pop(name, None)
            return result
        except Exception as e:  # one broken site must not stop the others
            failed += 1
            state["failures"][name] = state["failures"].get(name, 0) + 1
            print(f"warning: {name}: {type(e).__name__}: {e}", file=sys.stderr)
            return None

    today = date.today()
    state["events"] = {k: v for k, v in state["events"].items() if k in sources}
    for name, fn in sources.items():
        result = attempt(name, lambda: fn(cfg))
        if result is not None:  # on failure keep what we knew
            state["events"][name] = [e for e in result if e["end"] >= today.isoformat()]
    for f in feeds:
        for p in attempt(f"feed {f['name']}", lambda: parse_feed(fetch(f["url"]), f["name"])) or []:
            recent = p["date"] >= (today - timedelta(days=30)).isoformat()
            if recent and p["url"] not in state["seen_posts"] and \
                    any(has_word(k, p["title"].lower()) for k in f.get("keywords", [])):
                posts.append(p)
    return posts, failed == len(sources) + len(feeds)


def check(cfg, state, notify):
    """Free: refresh the feeds and report ticket news. New events wait for the AI."""
    posts, all_failed = refresh(cfg, state)
    for p in posts:
        print(f"{p['date']:<19} {p['title']}  [{p['source']}]\n{'':<19} {p['url']}")
    unjudged = sum(verdict(state, e) is None for e in upcoming(state))
    print(f"{len(posts)} ticket/news post(s). {unjudged} event(s) waiting for the next AI search.")
    delivered = True
    if notify:
        for p in posts:
            delivered &= send(f"{p['source']}: {p['title']}", p["url"], cfg)
        broken = [n for n, count in state["failures"].items() if count == FAILURES_BEFORE_ALERT]
        if broken:
            send("event-crawler: source keeps failing", ", ".join(broken), cfg)
    if delivered:  # otherwise they are retried next time
        state["seen_posts"] = (state["seen_posts"] + [p["url"] for p in posts])[-500:]
    else:
        print("notification could not be delivered, will retry", file=sys.stderr)
    save_state(state)
    return 0 if delivered and not all_failed else 1


def link_works(url):
    """AI answers can contain wrong links, so open each one. Only public addresses are contacted."""
    try:
        for info in socket.getaddrinfo(urlsplit(url).hostname, None):
            if not ipaddress.ip_address(info[4][0]).is_global:
                return False
        req = urllib.request.Request(url, headers={"User-Agent": "event-crawler/1.0"})
        urllib.request.urlopen(req, timeout=20).close()
        return True
    except urllib.error.HTTPError as e:
        return e.code in (401, 403, 405, 429) or e.code >= 500  # exists, but turns programs away
    except (OSError, ValueError):
        return False


def accept_found(raw):
    """Turn one AI search result into an event, or None if it does not hold up."""
    try:
        start, end = date.fromisoformat(raw["start"]), date.fromisoformat(raw["end"])
    except ValueError:
        return None
    if end < date.today() or start > date.today() + timedelta(days=550) or not raw["name"].strip():
        return None
    e = make_event(raw["name"], raw["url"], start.isoformat(), end.isoformat(), raw["city"], raw["country"],
                   online=raw["online"], source="web search")
    if not e["url"] or not link_works(e["url"]):
        return None
    return {**e, "reason": clean(raw["reason"]), "tickets": clean(raw["tickets"])}


def search(cfg, state, claude, interests, notify):
    """AI: judge new feed events, look for more on the web, report what is new."""
    fingerprint = hashlib.sha256(interests.encode()).hexdigest()
    if state["interests"] != fingerprint:  # interests.md was edited: start judging afresh
        state.update(interests=fingerprint, judged={}, found=[])
    problems = []
    try:
        waiting = [e for e in upcoming(state) if verdict(state, e) is None]
        print(f"Judging {len(waiting)} events from the feeds ...", flush=True)
        for batch, reasons in claude.judge(waiting):
            for n, e in enumerate(batch):
                for k in e["keys"]:
                    state["judged"][k] = {"reason": clean(reasons.get(n)), "end": e["end"]}
            save_state(state)
    except Exception as e:
        problems.append(f"judging: {type(e).__name__}: {e}")
    try:
        print("Searching the web, this can take several minutes ...", flush=True)
        raw = claude.discover(picks(state))
        found = [e for e in map(accept_found, raw) if e]
        if len(found) < len(raw):
            print(f"Dropped {len(raw) - len(found)} web result(s) with a dead link or impossible date.")
        state["found"] = [e for e in state["found"] if e["end"] >= date.today().isoformat()] + found
    except Exception as e:
        problems.append(f"web search: {type(e).__name__}: {e}")

    chosen = picks(state)
    new = [e for e in chosen if not any(k in state["seen"] for k in e["keys"])]
    write_atomic(STATE_DIR / "events.ics", to_ics(chosen))
    print(f"\n{len(new)} new suggestion(s), {len(chosen)} in total\n")
    print_events(new)
    print(f"\nThis run: about ${claude.cost:.2f}, including {claude.searches} web searches")

    delivered = True
    if notify and new:
        shown = [f"{when(e)}  {e['name']} ({where(e)})\n{e.get('reason') or ''}"
                 + (f"\nApply by {e['apply']}" if e.get("apply") else "") for e in new[:8]]
        if len(new) > 8:
            shown.append(f"... and {len(new) - 8} more, see: events.py list")
        delivered = send(f"{len(new)} new event(s) for you", "\n".join(shown), cfg)
    if notify and problems:
        send("event-crawler: AI search had a problem", "\n".join(problems), cfg)
    if delivered:
        for e in chosen:
            state["seen"].update(dict.fromkeys(e["keys"], e["end"]))
    else:
        print("notification could not be delivered, will retry", file=sys.stderr)
    save_state(state)
    for p in problems:
        print(f"error: {p}", file=sys.stderr)
    return 0 if delivered and not problems else 1


UNITS = {"event-crawler-check": ("check --notify", "*-*-* 10,18:00:00", "ticket news, twice a day"),
         "event-crawler-search": ("search --notify", "Sat *-*-* 11:00:00", "AI event search, weekly")}


def systemctl(*args, check=True):
    subprocess.run(["systemctl", "--user", *args], check=check)


def install():
    if not KEY_FILE.exists():
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            print("Set ANTHROPIC_API_KEY first, the weekly AI search needs it.", file=sys.stderr)
            return 1
        KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
        with os.fdopen(os.open(KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(f"ANTHROPIC_API_KEY={key}\n")
        print(f"Saved your API key to {KEY_FILE} (readable only by you).")
    for name, (command, calendar, about) in UNITS.items():
        # No automatic restart for the search: a failing run would cost money again and again.
        restart = "Restart=on-failure\nRestartSec=10min\n" if name.endswith("check") else ""
        write_atomic(UNIT_DIR / f"{name}.service", f"""[Unit]
Description=event-crawler: {about}

[Service]
Type=oneshot
EnvironmentFile={KEY_FILE}
ExecStart="{sys.executable}" "{HERE / 'events.py'}" {command}
{restart}""")
        write_atomic(UNIT_DIR / f"{name}.timer", f"""[Unit]
Description=event-crawler: {about}

[Timer]
OnCalendar={calendar}
RandomizedDelaySec=10min
Persistent=true

[Install]
WantedBy=timers.target
""")
    systemctl("daemon-reload")
    systemctl("enable", "--now", *(f"{n}.timer" for n in UNITS))
    print("Installed. Logs: journalctl --user -u 'event-crawler-*'")
    return 0


def uninstall():
    systemctl("disable", "--now", *(f"{n}.timer" for n in UNITS), check=False)
    for name in UNITS:
        (UNIT_DIR / f"{name}.service").unlink(missing_ok=True)
        (UNIT_DIR / f"{name}.timer").unlink(missing_ok=True)
    systemctl("daemon-reload")
    print(f"Timers removed. The saved API key is still in {KEY_FILE}")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, text in (("search", "AI: pick events that fit interests.md and search the web (costs money)"),
                       ("check", "refresh the feeds and look for ticket news (free)")):
        sub.add_parser(name, help=text).add_argument("--notify", action="store_true", help="also send notifications")
    sub.add_parser("list", help="show all current suggestions")
    sub.add_parser("test-notify", help="send a test notification")
    sub.add_parser("install", help="check twice a day and search weekly (systemd user timers)")
    sub.add_parser("uninstall", help="remove the timers")
    args = ap.parse_args()
    cfg = tomllib.loads((HERE / "config.toml").read_text())

    if args.cmd == "list":
        chosen = picks(load_state())
        print_events(chosen)
        if not chosen:
            print("No suggestions yet, run: uv run events.py search")
        return 0
    if args.cmd == "test-notify":
        return 0 if send("event-crawler works", "You will hear about new events here.", cfg) else 1
    if args.cmd in ("install", "uninstall"):
        return install() if args.cmd == "install" else uninstall()

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # check and search must not overwrite each other's state
        state = load_state()
        if args.cmd == "check":
            return check(cfg, state, args.notify)
        import ai  # only this command needs the anthropic library
        interests = (HERE / "interests.md").read_text().strip()
        refresh(cfg, state)  # ticket news found here is reported by the next check
        return search(cfg, state, ai.Claude(cfg.get("ai", {}), interests), interests, args.notify)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        os._exit(0)
