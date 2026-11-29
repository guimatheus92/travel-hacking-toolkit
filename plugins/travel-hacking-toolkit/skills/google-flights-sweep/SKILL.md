---
name: google-flights-sweep
description: Flexible-date Google Flights search without a browser or API key. Finds the cheapest round trip over a whole date window (e.g. any dates May to August), optionally restricted to one airline, and stores every search in a local SQLite database so price evolution can be tracked day by day. Use for "cheapest dates", "flexible dates", "any time between May and August", "only LATAM", "price history", "has the price dropped", "price trend".
category: flights
summary: Cheapest round trip over a date window via plain HTTP, with local SQLite price history.
api_key: None (free)
allowed-tools: Bash(python3:*), Bash(python:*), Bash(py:*)
---

# Google Flights Sweep

One CLI, `scripts/gflights.py` (Python standard library only). It builds the Google Flights results URL (`tfs=` protobuf), reads the server-rendered page with a plain HTTP GET, keeps the cheapest itinerary price and writes every search to SQLite (`~/.gflights/prices.db`, override with `--db` or `GFLIGHTS_DB`).

## Keep it cheap on tokens

- Run ONE command and read only its summary. Do not open the HTML, the database file or the script.
- For trends use `history`. Never query the database by hand.
- Repeat runs on the same day are served from the database (6 hour cache), so re-running costs nothing.

## Commands

Run from this skill folder (on Windows use `py` instead of `python3`).

```bash
# one date pair, round trip (omit the return date for one-way)
python3 scripts/gflights.py price GRU LAX 2027-05-15 2027-06-08 --airlines LA

# cheapest round trips anywhere in a window, one or more destinations
python3 scripts/gflights.py sweep GRU LAX --from 2027-05-01 --to 2027-08-31 --airlines LA

# airline that needs a partner leg (LATAM does not fly to Seattle; Delta flies the US leg)
python3 scripts/gflights.py sweep GRU SEA --from 2027-05-01 --to 2027-08-31 --airlines LA,DL --must LATAM

# cheapest price per collection day (whole route, a departure window, or one pair)
python3 scripts/gflights.py history GRU LAX
python3 scripts/gflights.py history GRU LAX --from 2027-05-01 --to 2027-05-31
python3 scripts/gflights.py history GRU LAX --depart 2027-05-15 --return 2027-06-08

# everything to CSV
python3 scripts/gflights.py export --csv prices.csv
```

Shared options: `--airlines` (Google airline filter, IATA codes), `--must` (text every itinerary must contain, e.g. `LATAM` to drop pure Delta trips), `--cabin economy|premium|business|first`, `--adults`, `--currency BRL`, `--market BR`, `--workers 4`, `--fresh` (skip the cache).

Sweep options: `--durations 7,10,14,21`, `--max-days 30`, `--top 20`, `--budget 600`, `--links 3`.

## How the sweep works

Searching every (depart, return) pair is thousands of requests. Instead:

1. For every departure day in the window it searches fixed trip lengths (`--durations`). About 440 searches for 4 months, ~2 minutes.
2. It fits `price ~ f(depart) + g(return)`. Airline round trips are priced as half fare out plus half fare back.
3. It predicts every pair up to `--max-days` and re-checks the `--top` best with real searches.
4. It prints the cheapest real prices (with Google Flights links) and the min/median per departure month.

Durations must include values whose differences have gcd 1 (7,8 or 7,10,14). With 7,14 the fit cannot compare different weekdays, and the CLI refuses it.

## Output (example)

```
== GRU-LAX  airlines=LA  2027-05-01..2027-08-31  trips 1-30 days  (440 new, 0 cached, 13 empty, 0 failed; fit error median 12)
  #  depart      return      days       BRL
  1  2027-05-17  2027-06-07    21     3,755  https://www.google.com/travel/flights/search?tfs=...
by departure month (min / median, searched pairs):
  2027-05     3,755 /    4,090
```

Present it as a markdown table. Mention that prices are the cheapest fare Google shows (often without checked bag).

## Limits and failure modes

- **Empty page = no data, not "no flights".** Google sometimes returns the page without results. Those rows are stored with a NULL price and retried on the next run.
- **Trips longer than ~30 days** come back empty over HTTP. Use the browser for those.
- **Rate limit.** After roughly 1,400 rapid searches Google starts returning empty pages. The CLI stops after 30 empty pages in a row, keeps what it saved and asks you to retry in about an hour. `--budget` caps new searches per route.
- **Horizon.** Google sells about 330 days ahead; the window end is cut there automatically.
- Prices are read from Portuguese labels (`hl=pt-BR` is fixed). Currency and market are configurable.
- No booking. Open the printed link to book or inspect fare rules.

## Tests

```bash
python3 -m unittest discover -s plugins/travel-hacking-toolkit/skills/google-flights-sweep/tests
```
