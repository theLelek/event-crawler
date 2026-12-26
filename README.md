# event-crawler

Describe the events you like in plain words in `interests.md`. Claude picks the ones that fit and tells you why.

Needs [uv](https://docs.astral.sh/uv/) and an Anthropic API key in `ANTHROPIC_API_KEY`.

```
uv run events.py search       # AI: pick fitting events and search the web (costs money)
uv run events.py list         # show all current suggestions
uv run events.py check        # refresh the feeds, look for ticket news (free)
uv run events.py test-notify  # does a notification reach me?
uv run events.py install      # check twice a day, search weekly (systemd user timers)
uv run events.py uninstall
```

## How it works

1. **Feeds** (free): CCC calendar, developers.events, confs.tech, foss.events, CTFtime,
   and for hackathons in Europe HackTrack EU, dev.events and Luma
   (cities in `config.toml`). Camps and short courses that need an application: aisafety.com.
2. **Judging** (AI): Claude compares each event with `interests.md`. Every event is judged once;
   if you edit `interests.md`, all are judged again.
3. **Web search** (AI): Claude looks for events the feeds miss. Results with a dead link or impossible date are dropped.
4. **Ticket news** (free): new CCC blog posts about tickets are reported within a day, without AI.

Each search prints its approximate cost. Model, search limit, notifications and extra feeds are set in `config.toml`.

AI results can still be wrong: check the date on the event's page before booking anything.
The text of `interests.md` is sent to Anthropic, so keep private details out of it.

Suggestions are also written to `~/.local/state/event-crawler/events.ics` for your calendar app.
`install` saves the API key to `~/.config/event-crawler/env`, readable only by you.

Tests (no network, no cost): `uv run python -m unittest`
