import io
import tempfile
import unittest
from datetime import date, timedelta
from unittest import mock

import events as ev

CFG = {"countries": ["Austria", "Czechia"], "online": True, "always": ["fosdem"], "exclude": ["boring"],
       "topics": {"ai": ["ai"], "security": ["security", "bsides"]}}


def event(name, start="2027-04-07", **kw):
    e = ev.make_event(name, kw.pop("url", ""), start, **kw)
    e["topics"] = ev.topics_of(e, CFG)
    return e


class Filter(unittest.TestCase):
    def test_wanted(self):
        self.assertTrue(ev.wanted(event("BSides X", country="Czech Republic"), CFG))
        self.assertFalse(ev.wanted(event("BSides X", country="U.S.A."), CFG))
        self.assertTrue(ev.wanted(event("BSides X", online=True), CFG))
        self.assertTrue(ev.wanted(event("FOSDEM 2027", country="Belgium"), CFG))
        self.assertFalse(ev.wanted(event("Boring Security", country="Austria"), CFG))

    def test_whole_words_only(self):
        self.assertEqual(event("Email maintainers")["topics"], [])
        self.assertEqual(event("AI Day")["topics"], ["ai"])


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

    def test_unsafe_url_and_control_chars_dropped(self):
        e = event("a\x1b[31mb", url="javascript:alert(1)")
        self.assertEqual((e["name"], e["url"]), ("a[31mb", ""))

    def test_ics_roundtrip(self):
        text = ev.to_ics([event("Sécurité; " * 20, city="Wien")])
        self.assertTrue(all(len(line.encode()) <= 75 for line in text.split("\r\n")))
        self.assertEqual(ev.parse_ics(text, "x")[0]["name"], ("Sécurité; " * 20).strip())


class Check(unittest.TestCase):
    """Whole run with the network and notifications faked."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        soon = (date.today() + timedelta(days=30)).isoformat()
        self.good = mock.Mock(return_value=[event("BSides Wien", soon, country="Austria")])
        self.send = mock.Mock(return_value=True)
        bad = mock.Mock(side_effect=OSError("down"))
        for p in (mock.patch.object(ev, "STATE_DIR", ev.Path(tmp.name)), mock.patch.object(ev, "send", self.send),
                  mock.patch.object(ev, "src_developers_events", self.good),
                  mock.patch.object(ev, "src_confs_tech", bad), mock.patch.object(ev, "src_foss_events", bad),
                  mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO())):
            p.start()
            self.addCleanup(p.stop)
        self.cfg = {**CFG, "ctf": {"enabled": False}}

    def titles(self):
        return [c.args[0] for c in self.send.call_args_list]

    def test_notifies_once_and_reports_broken_sources(self):
        self.assertEqual(ev.check(self.cfg, True), 0)
        ev.check(self.cfg, True)
        self.assertEqual(self.titles(), ["1 new tech event(s)"])
        ev.check(self.cfg, True)
        self.assertIn("keeps failing", self.titles()[-1])

    def test_undelivered_is_retried(self):
        self.send.return_value = False
        self.assertEqual(ev.check(self.cfg, True), 1)
        self.send.return_value = True
        self.assertEqual(ev.check(self.cfg, True), 0)
        self.assertEqual(self.titles(), ["1 new tech event(s)"] * 2)

    def test_failed_source_keeps_old_events(self):
        ev.check(self.cfg, True)
        self.good.side_effect = OSError("down")
        self.assertEqual(ev.check(self.cfg, True), 1)
        self.assertEqual(len(ev.select(ev.load_state(), self.cfg)), 1)


if __name__ == "__main__":
    unittest.main()
