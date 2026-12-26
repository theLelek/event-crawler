import io
import json
import tempfile
import unittest
from datetime import date, timedelta
from unittest import mock

import events as ev


def event(name, start="2027-04-07", **kw):
    return ev.make_event(name, kw.pop("url", ""), start, **kw)


class Merge(unittest.TestCase):
    def test_same_event_from_two_sources(self):
        got = ev.merge([event("BSides Prague", country="Czech Republic", url="https://bsidesprg.cz"),
                        event("BSides Prague Czechia 2027", country="Czechia", url="https://www.bsidesprg.cz/")])
        self.assertEqual(len(got), 1)

    def test_spelling_variants(self):
        self.assertEqual(len(ev.merge([event("Chemnitzer Linux-Tage"), event("Chemnitzer Linuxtage")])), 1)

    def test_next_edition_is_separate(self):
        a, b = event("PyCon 2027", "2027-04-01"), event("PyCon 2028", "2028-04-01")
        self.assertEqual(len(ev.merge([a, b])), 2)
        self.assertFalse(set(ev.keys_of(a)) & set(ev.keys_of(b)))


class Parse(unittest.TestCase):
    def test_ics(self):
        text = ("BEGIN:VEVENT\r\nSUMMARY:Chaos\\, long\r\n  name\r\nDTSTART;TZID=Europe/Berlin:20261227\r\n"
                "DTEND;TZID=Europe/Berlin:20261231\r\nURL:https://x.org/a:b\r\nEND:VEVENT\r\n")
        e, = ev.parse_ics(text, "CCC")
        self.assertEqual((e["name"], e["start"], e["end"], e["url"]),
                         ("Chaos, long name", "2026-12-27", "2026-12-30", "https://x.org/a:b"))

    def test_rss_and_atom(self):
        rss = "<rss><channel><item><title>T</title><link>https://a</link><pubDate>Fri, 04 Dec 2026 16:00:00 +0100</pubDate></item></channel></rss>"
        atom = '<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>T</title><link href="https://a"/><updated>2026-12-04T01:00:00Z</updated></entry></feed>'
        for text in (rss, atom):
            p, = ev.parse_feed(text, "s")
            self.assertEqual((p["title"], p["url"], p["date"]), ("T", "https://a", "2026-12-04"))

    def test_hacktrack(self):
        data = ('{"data":[{"name":"Hack Wien","city":"Wien","country_code":"AT","date_start":"2027-02-12T17:00:00+00:00",'
                '"date_end":null,"topics":null,"url":"https://luma.com/x"}]}')
        with mock.patch.object(ev, "fetch", return_value=data):
            e, = ev.src_hacktrack({})
        self.assertEqual((e["name"], e["start"], e["end"], e["country"], e["tags"]),
                         ("Hack Wien", "2027-02-12", "2027-02-12", "AT", ["hackathon"]))

    def test_dev_events(self):
        block = '<script type="application/ld+json">{"name":"%s","description":"%s","startDate":"2027-06-04T00:00:00.000+00:00"}</script>'
        page = block % ("HackXplore", "Tech hackathon in Karlsruhe, Germany") + block % ("Ad", "Masterclass Online")
        with mock.patch.object(ev, "fetch", return_value=page):
            e, = ev.src_dev_events({})
        self.assertEqual((e["name"], e["city"], e["country"]), ("HackXplore", "Karlsruhe", "Germany"))
        with mock.patch.object(ev, "fetch", return_value="<html></html>"), self.assertRaises(ValueError):
            ev.src_dev_events({})

    def test_luma(self):
        def entry(url, name, country="AT", region="Vienna", zone="Europe/Vienna"):
            geo = {"country_code": country, "country": country, "city": "X", "region": region} if country else None
            return {"event": {"url": url, "name": name, "start_at": "2027-02-06T08:00:00.000Z", "end_at": None,
                              "timezone": zone, "location_type": "offline", "geo_address_info": geo}}
        hits = [entry("a", "Wearables Hackathon"), entry("b", "Jazz Night"), entry("c", "Meetup", region="Upper Austria"),
                entry("d", "Hack Pune", "IN"), entry("e", "Hack Secret", None), entry("f", "Hack Far", None, zone="Asia/Tokyo")]
        cfg = {"luma": {"searches": ["x", "y"], "around": [[48.2, 16.37]], "countries": ["AT"], "everything_in": ["Upper Austria"]}}
        with mock.patch.object(ev, "fetch", return_value=json.dumps({"entries": hits})), \
                mock.patch("time.sleep"):
            got = ev.src_luma(cfg)
        self.assertEqual([e["url"][-1] for e in got], ["a", "c", "e"])

    def test_aisafety(self):
        def card(when, apply="1 Jan 2099"):
            return ('<li id="recA1" class="card" data-card=""><h3><a href="https://espr.camp/?utm_source=x&amp;utm_medium=y" '
                    'class="t">ESPR<span> (opens)</span></a></h3><p><span>Location<!-- -->: </span>Somerset, UK</p>'
                    f'<p>{when}</p><p class="paragraph-small x">Game theory.</p><p>Apply by {apply}</p></li>')
        page = card("11 days · Starts 7 Aug 2098") + card("3 months · Starts 7 Aug 2098") + card("5 days · Starts in 2098") \
            + card("5 days · Starts 7 Aug 2098", "1 Jan 2020") \
            + card("5 days · Starts 7 Aug 2098").replace("Apply by 1 Jan 2099", "Applications closed")
        with mock.patch.object(ev, "fetch", return_value=page):
            e, = ev.src_aisafety({})
        self.assertEqual((e["name"], e["url"], e["start"], e["end"], e["city"], e["country"], e["apply"]),
                         ("ESPR", "https://espr.camp/", "2098-08-07", "2098-08-17", "Somerset", "UK", "2099-01-01"))
        with mock.patch.object(ev, "fetch", return_value=""), self.assertRaises(ValueError):
            ev.src_aisafety({})

    def test_unsafe_url_and_control_chars_dropped(self):
        e = event("a\x1b[31mb", url="javascript:alert(1)")
        self.assertEqual((e["name"], e["url"]), ("a[31mb", ""))

    def test_ics_roundtrip(self):
        text = ev.to_ics([event("Sécurité; " * 20, city="Wien")])
        self.assertTrue(all(len(line.encode()) <= 75 for line in text.split("\r\n")))
        self.assertEqual(ev.parse_ics(text, "x")[0]["name"], ("Sécurité; " * 20).strip())


SOON = (date.today() + timedelta(days=30)).isoformat()


class FakeClaude:
    cost, searches = 0, 0

    def __init__(self, reasons, found=()):
        self.reasons, self.found, self.asked = reasons, list(found), []

    def judge(self, events):
        self.asked += [e["name"] for e in events]
        yield events, {n: self.reasons[e["name"]] for n, e in enumerate(events) if e["name"] in self.reasons}

    def discover(self, known):
        return self.found


def web_result(**kw):
    return {"name": "Hackspace Party", "url": "https://x.org", "start": SOON, "end": SOON, "city": "Wien",
            "country": "Austria", "online": False, "reason": "near you", "tickets": "at the door", **kw}


class Runs(unittest.TestCase):
    """Whole runs with network, AI and notifications faked."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.good = mock.Mock(return_value=[event("BSides Wien", SOON), event("SAP Day", SOON)])
        self.send = mock.Mock(return_value=True)
        bad = mock.Mock(side_effect=OSError("down"))
        for p in (mock.patch.object(ev, "STATE_DIR", ev.Path(tmp.name)), mock.patch.object(ev, "send", self.send),
                  mock.patch.object(ev, "link_works", lambda url: "dead" not in url),
                  mock.patch.object(ev, "src_developers_events", self.good),
                  mock.patch.object(ev, "src_confs_tech", bad), mock.patch.object(ev, "src_foss_events", bad),
                  mock.patch.object(ev, "src_ctftime", bad), mock.patch.object(ev, "src_hacktrack", bad),
                  mock.patch.object(ev, "src_dev_events", bad), mock.patch.object(ev, "src_luma", bad),
                  mock.patch.object(ev, "src_aisafety", bad),
                  mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO())):
            p.start()
            self.addCleanup(p.stop)

    def run_search(self, claude, interests="security"):
        state = ev.load_state()
        ev.refresh({}, state)
        return ev.search({}, state, claude, interests, True)

    def names(self):
        return [e["name"] for e in ev.picks(ev.load_state())]

    def test_picks_are_reported_once_and_judged_once(self):
        first, second = FakeClaude({"BSides Wien": "fits"}, [web_result()]), FakeClaude({})
        self.assertEqual(self.run_search(first), 0)
        self.assertEqual(self.names(), ["BSides Wien", "Hackspace Party"])
        self.assertEqual(self.run_search(second), 0)
        self.assertEqual(second.asked, [])
        self.assertEqual(self.send.call_count, 1)

    def test_changed_interests_judge_again(self):
        self.run_search(FakeClaude({"BSides Wien": "fits"}))
        self.run_search(FakeClaude({"SAP Day": "fits"}), "sap")
        self.assertEqual(self.names(), ["SAP Day"])

    def test_bad_web_results_are_dropped(self):
        self.run_search(FakeClaude({}, [web_result(url="https://dead.org"), web_result(start="soon"),
                                        web_result(start="2020-01-01", end="2020-01-02"),
                                        web_result(url="javascript:x")]))
        self.assertEqual(self.names(), [])

    def test_ai_failure_is_reported_and_retried(self):
        broken = FakeClaude({})
        broken.judge = mock.Mock(side_effect=RuntimeError("no credit"))
        self.assertEqual(self.run_search(broken), 1)
        self.assertIn("problem", self.send.call_args.args[0])
        self.run_search(FakeClaude({"BSides Wien": "fits"}))
        self.assertEqual(self.names(), ["BSides Wien"])

    def test_undelivered_is_retried(self):
        self.send.return_value = False
        self.assertEqual(self.run_search(FakeClaude({"BSides Wien": "fits"})), 1)
        self.send.return_value = True
        self.assertEqual(self.run_search(FakeClaude({})), 0)
        self.assertEqual([c.args[0] for c in self.send.call_args_list], ["1 new event(s) for you"] * 2)

    def test_check_warns_about_broken_source_and_keeps_events(self):
        for _ in range(3):
            ev.check({}, ev.load_state(), True)
        self.assertIn("keeps failing", self.send.call_args.args[0])
        self.good.side_effect = OSError("down")
        self.assertEqual(ev.check({}, ev.load_state(), True), 1)
        self.assertEqual(len(ev.upcoming(ev.load_state())), 2)


class Links(unittest.TestCase):
    def test_local_addresses_are_never_opened(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            self.assertFalse(ev.link_works("http://127.0.0.1/admin"))
            urlopen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
