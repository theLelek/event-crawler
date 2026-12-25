# event-crawler

Finds programming / security / AI events and tells you about new ones. Needs only Python 3.11+.

```
./events.py check         # fetch everything, show what is new
./events.py list          # all upcoming events
./events.py list security # one topic
./events.py test-notify   # does the notification reach me?
./events.py install       # check automatically twice a day (systemd user timer)
./events.py uninstall
```

Everything you might want to change (countries, topics, phone push, extra calendars and blogs) is in `config.toml`.

**Sources:** CCC calendar and blog, developers.events, confs.tech, foss.events, CTFtime.
Add any other iCal or RSS/Atom URL in `config.toml`, e.g. a local hackerspace or a Meetup group.

**Calendar:** each check writes `~/.local/state/event-crawler/events.ics`, which you can import into a calendar app.

If a source fails three checks in a row you get a notification, so it can't break silently.
Tests: `python3 -m unittest`
