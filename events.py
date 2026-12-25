#!/usr/bin/env python3
"""Find tech / security / AI events and get told about new ones. See README.md."""
import argparse
import hashlib
import html
import json
import os
import re
import shutil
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
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "event-crawler"
UNIT_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd/user"
CONFS_TECH = "https://raw.githubusercontent.com/tech-conferences/conference-data/main/conferences"
CONFS_TOPICS = {"security": "security", "data": "data", "general": "developer", "opensource": "open-source",
                "python": "python", "golang": "golang", "java": "java", "javascript": "javascript",
                "typescript": "typescript", "kotlin": "kotlin", "php": "php"}
COUNTRY_ALIASES = {"czech republic": "czechia", "u.s.a.": "usa", "united states": "usa",
                   "u.k.": "uk", "united kingdom": "uk", "the netherlands": "netherlands",
                   "deutschland": "germany", "österreich": "austria", "schweiz": "switzerland"}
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


def country_key(name):
    name = clean(name).lower()
    return COUNTRY_ALIASES.get(name, name)


def make_event(name, url, start, end=None, city="", country="", tags=(), online=False,
               source="", cfp=None, trusted=False):
    url = clean(url)
    return {"name": clean(name), "url": url if url.startswith(("https://", "http://")) else "",
            "start": start, "end": max(end or start, start), "city": clean(city),
            "country": clean(country), "tags": [clean(t).lower() for t in tags],
            "online": bool(online), "source": source, "cfp": cfp, "trusted": trusted}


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
    ctf, now = cfg.get("ctf", {}), int(time.time())
    finish = now + ctf.get("days_ahead", 60) * 86400
    out = []
    for e in json.loads(fetch(f"https://ctftime.org/api/v1/events/?limit=200&start={now}&finish={finish}")):
        onsite = e.get("onsite", False)
        # Ratings only matter for the flood of online CTFs; on-site ones are rare and often unrated.
        if not onsite and (not ctf.get("online", True) or (e.get("weight") or 0) < ctf.get("min_weight", 0)):
            continue
        location = e.get("location") or ""
        # An on-site CTF still has to pass the country filter; an online one is always fine.
        out.append(make_event(e["title"], e.get("url") or e.get("ctftime_url"), e["start"][:10], e["finish"][:10],
                              "" if not onsite else location, location.split(",")[-1] if onsite else "",
                              ["ctf"], not onsite, "ctftime", trusted=not onsite))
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
                              f.get("LOCATION"), source=source, trusted=True))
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


# ---------- filtering, merging, remembering ----------

def has_word(word, text):
    return re.search(r"(?<!\w)" + re.escape(word.lower()) + r"(?!\w)", text) is not None


def topics_of(event, cfg):
    name = event["name"].lower()
    text = " ".join([name, re.sub(r"\s+", "-", name)] + event["tags"])
    return [t for t, words in cfg.get("topics", {}).items() if any(has_word(w, text) for w in words)]


def wanted(event, cfg):
    name = event["name"].lower()
    if any(x.lower() in name for x in cfg.get("exclude", [])):
        return False
    if event["trusted"] or any(x.lower() in name for x in cfg.get("always", [])):
        return True
    if not event["topics"]:
        return False
    if event["online"] and cfg.get("online", True):
        return True
    countries = {country_key(c) for c in cfg.get("countries", [])}
    place = country_key(event["country"])
    if not countries:
        return bool(place) and place != "online"
    return place in countries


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
    for e in sorted(events, key=lambda e: (not e["trusted"], e["start"])):
        ids = [k for k in (norm_name(e), norm_url(e)) if k]
        match = next((o for k in ids for o in index.get(k, [])
                      if abs((date.fromisoformat(o["start"]) - date.fromisoformat(e["start"])).days) <= 3), None)
        if match:
            for field in ("url", "city", "country", "cfp"):
                match[field] = match[field] or e[field]
            match["online"] = match["online"] or e["online"]
            match["trusted"] = match["trusted"] or e["trusted"]
            match["tags"] = sorted(set(match["tags"]) | set(e["tags"]))
            match["keys"] = sorted(set(match["keys"]) | set(keys_of(e)))
        else:
            match = {**e, "keys": keys_of(e)}
            out.append(match)
        for k in ids:
            index.setdefault(k, []).append(match)
    return sorted(out, key=lambda e: (e["start"], e["name"]))


def select(state, cfg):
    today = date.today().isoformat()
    events = merge(e for s in state["events"].values() for e in s if e["end"] >= today)
    for e in events:
        e["topics"] = topics_of(e, cfg)
    return [e for e in events if wanted(e, cfg)]


def load_state():
    try:
        return json.loads((STATE_DIR / "state.json").read_text())
    except FileNotFoundError:
        return {"events": {}, "seen": {}, "seen_posts": [], "failures": {}}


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
        label = "/".join(e["topics"]) or e["source"]
        print(f"{when(e):<19} {e['name']}  [{label}]\n{'':<19} {where(e)}  {e['url']}")
        if e["cfp"] and e["cfp"] >= date.today().isoformat():
            print(f"{'':<19} call for papers open until {e['cfp']}")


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

def check(cfg, notify):
    state = load_state()
    sources = {"developers.events": src_developers_events, "confs.tech": src_confs_tech,
               "foss.events": src_foss_events}
    if cfg.get("ctf", {}).get("enabled", True):
        sources["ctftime"] = src_ctftime
    for c in cfg.get("calendar", []):
        sources[f"calendar {c['name']}"] = lambda cfg, c=c: parse_ics(fetch(c["url"]), c["name"])
    posts, broken, failed = [], [], 0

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
            count = state["failures"][name] = state["failures"].get(name, 0) + 1
            print(f"warning: {name}: {type(e).__name__}: {e}", file=sys.stderr)
            if count == FAILURES_BEFORE_ALERT:
                broken.append(name)
            return None

    today = date.today()
    state["events"] = {k: v for k, v in state["events"].items() if k in sources}
    for name, fn in sources.items():
        result = attempt(name, lambda: fn(cfg))
        if result is not None:  # on failure keep what we knew
            state["events"][name] = [e for e in result if e["end"] >= today.isoformat()]
    feeds = cfg.get("feed", [])
    for f in feeds:
        for p in attempt(f"feed {f['name']}", lambda: parse_feed(fetch(f["url"]), f["name"])) or []:
            recent = p["date"] >= (today - timedelta(days=30)).isoformat()
            if recent and p["url"] not in state["seen_posts"] and \
                    any(has_word(k, p["title"].lower()) for k in f.get("keywords", [])):
                posts.append(p)

    events = select(state, cfg)
    new = [e for e in events if not any(k in state["seen"] for k in e["keys"])]
    write_atomic(STATE_DIR / "events.ics", to_ics(events))

    if posts:
        print("NEWS")
        for p in posts:
            print(f"{p['date']:<19} {p['title']}  [{p['source']}]\n{'':<19} {p['url']}")
        print()
    print(f"{len(new)} new event(s), {len(events)} upcoming in total")
    print_events(new)

    delivered = True
    if notify:
        for p in posts:
            delivered &= send(f"{p['source']}: {p['title']}", p["url"], cfg)
        if new:
            shown = [f"{when(e)}  {e['name']} ({where(e)})" + (f"\n{e['url']}" if len(new) <= 5 else "")
                     for e in new[:8]]
            if len(new) > 8:
                shown.append(f"… and {len(new) - 8} more: {HERE / 'events.py'} list")
            delivered &= send(f"{len(new)} new tech event(s)", "\n".join(shown), cfg)
        if broken:
            send("event-crawler: source keeps failing", ", ".join(broken), cfg)
    if delivered:  # otherwise they stay "new" and are retried next time
        for e in events:
            state["seen"].update(dict.fromkeys(e["keys"], e["end"]))
        state["seen_posts"] = (state["seen_posts"] + [p["url"] for p in posts])[-500:]
    cutoff = (today - timedelta(days=60)).isoformat()
    state["seen"] = {k: end for k, end in state["seen"].items() if end >= cutoff}
    write_atomic(STATE_DIR / "state.json", json.dumps(state))
    if not delivered:
        print("notification could not be delivered, will retry", file=sys.stderr)
    return 0 if delivered and failed < len(sources) + len(feeds) else 1


def install(args):
    config = Path(args.config).resolve()
    service = f"""[Unit]
Description=Check for new tech events

[Service]
Type=oneshot
ExecStart="{sys.executable}" "{HERE / 'events.py'}" --config "{config}" check --notify
Restart=on-failure
RestartSec=10min
"""
    timer = """[Unit]
Description=Check for new tech events twice a day

[Timer]
OnCalendar=*-*-* 10,18:00:00
RandomizedDelaySec=10min
Persistent=true

[Install]
WantedBy=timers.target
"""
    write_atomic(UNIT_DIR / "event-crawler.service", service)
    write_atomic(UNIT_DIR / "event-crawler.timer", timer)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", "event-crawler.timer"], check=True)
    print("Installed. Logs: journalctl --user -u event-crawler")


def uninstall():
    subprocess.run(["systemctl", "--user", "disable", "--now", "event-crawler.timer"], check=False)
    for name in ("event-crawler.service", "event-crawler.timer"):
        (UNIT_DIR / name).unlink(missing_ok=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    print("Timer removed.")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default=HERE / "config.toml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="fetch all sources and show what is new")
    c.add_argument("--notify", action="store_true", help="also send notifications")
    ls = sub.add_parser("list", help="show all upcoming events from the last check")
    ls.add_argument("topic", nargs="?", help="only this topic, e.g. security")
    sub.add_parser("test-notify", help="send a test notification")
    sub.add_parser("install", help="run automatically twice a day (systemd user timer)")
    sub.add_parser("uninstall", help="remove the timer")
    args = ap.parse_args()
    cfg = tomllib.loads(Path(args.config).read_text())
    if args.cmd == "check":
        return check(cfg, args.notify)
    if args.cmd == "list":
        state = load_state()
        if not state["events"]:
            print("Nothing fetched yet, run: events.py check")
        print_events([e for e in select(state, cfg) if not args.topic or args.topic in e["topics"]])
    elif args.cmd == "test-notify":
        return 0 if send("event-crawler works", "You will hear about new events here.", cfg) else 1
    elif args.cmd == "install":
        install(args)
    else:
        uninstall()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        os._exit(0)
