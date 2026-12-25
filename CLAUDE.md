# Goal

The user missed the Chaos Communication Congress because they heard of it too late. This program must make sure
that does not happen again: it finds tech events that fit a plain-text description (`interests.md`) and speaks up early.
Selection is done by AI from that prompt, not by keyword lists.

# Rules

- Only an Anthropic API key is available, no Claude account login.
- `events.py search` costs real money. Do not run it to test a change without asking; use the unit tests.
- Ticket news must keep working without AI.
- Everything from feeds, web pages and AI answers is untrusted input.
- Test with `uv run python -m unittest`. Set `XDG_STATE_HOME` to a temporary directory when trying commands by hand.
