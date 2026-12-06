# ticket-bot editor

A small web page for editing the movie list of a private ticket-bot (a BookMyShow ticket alert bot).

Open it at https://thenithishrajan.github.io/ticket-bot-editor/ and connect with a fine-grained GitHub token that can only edit that repo's variables and start its checks. The token stays in your browser; this page has no server and loads no outside scripts.

- `index.html`: the editor (add `#demo` to the URL to try it with sample data)
- `venues.json`: BookMyShow theatres per city, with their screen formats, built by the bot's `scripts/build_venues.py`
