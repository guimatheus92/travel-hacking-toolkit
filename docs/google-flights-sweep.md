# Google Flights Sweep: flexible dates + local price history

This fork adds the `google-flights-sweep` skill. It answers "what is the cheapest round trip on airline X anywhere between May and August?" in about two minutes, for free, and saves every search to a local SQLite database so you can watch prices move day by day.

- Script: `plugins/travel-hacking-toolkit/skills/google-flights-sweep/scripts/gflights.py` (Python 3.9+, standard library only)
- Database: `~/.gflights/prices.db` (Windows: `%USERPROFILE%\.gflights\prices.db`). Override with `--db` or the `GFLIGHTS_DB` environment variable.
- No browser, API key or MCP server. It reads the Google Flights results page with a plain HTTP GET.

## Install

As a Claude Code plugin (from a local clone of this fork):

```bash
claude plugin marketplace add C:\path\to\travel-hacking-toolkit
claude plugin install travel-hacker@guimatheus92
```

Then ask Claude things like "cheapest LATAM round trip GRU to LAX between May and August" or "has GRU-SEA dropped since last week?". The skill tells Claude to run one command and read only the summary, so a full sweep costs a few thousand tokens.

Without Claude, just run the script from a terminal (zero tokens). An alias saves typing:

```powershell
# PowerShell profile ($PROFILE)
function gflights { py C:\path\to\travel-hacking-toolkit\plugins\travel-hacking-toolkit\skills\google-flights-sweep\scripts\gflights.py @args }
```

```bash
# bash/zsh
alias gflights='python3 /path/to/travel-hacking-toolkit/plugins/travel-hacking-toolkit/skills/google-flights-sweep/scripts/gflights.py'
```

## Usage

```bash
# One date pair (omit the return date for one-way)
gflights price GRU LAX 2027-05-15 2027-06-08 --airlines LA

# Cheapest round trips anywhere in a window
gflights sweep GRU LAX --from 2027-05-01 --to 2027-08-31 --airlines LA

# Several destinations, one after the other
gflights sweep GRU LAX,MIA,JFK --from 2027-05-01 --to 2027-08-31 --airlines LA

# Airline that needs a partner leg: LATAM-marketed or LATAM + Delta, but at least one LATAM flight
gflights sweep GRU SEA --from 2027-05-01 --to 2027-08-31 --airlines LA,DL --must LATAM

# Price history: cheapest per collection day for the route, a departure window, or one exact pair
gflights history GRU LAX
gflights history GRU LAX --from 2027-05-01 --to 2027-05-31
gflights history GRU LAX --depart 2027-05-15 --return 2027-06-08

# Export everything
gflights export --csv prices.csv
```

| Option | Default | Meaning |
|---|---|---|
| `--airlines` | none | Google airline filter, IATA codes (`LA`, `LA,DL`) |
| `--must` | none | Text every itinerary must contain (`LATAM` drops pure Delta trips) |
| `--cabin` | economy | economy, premium, business, first |
| `--adults` | 1 | |
| `--currency` / `--market` | BRL / BR | Google `curr` and `gl` |
| `--durations` | 7,10,14,21 | Trip lengths searched for every departure day (sweep) |
| `--max-days` | 30 | Longest trip considered (sweep) |
| `--top` | 20 | Predicted pairs re-checked and rows printed (sweep) |
| `--budget` | 600 | Max new searches per route (sweep) |
| `--links` | 3 | Rows printed with a Google Flights link (sweep) |
| `--workers` | 4 | Parallel requests |
| `--fresh` | off | Ignore results saved in the last 6 hours |

## How the sweep works

Checking every (departure, return) pair in a four-month window means about 7,500 searches, enough to get rate limited. Instead the sweep:

1. Searches a few fixed trip lengths (`--durations`) for every departure day. That is about 440 real searches for four months, roughly two minutes.
2. Fits `price ~ f(departure day) + g(return day)`. Airline round trips are priced as half a fare out plus half a fare back, so this is a good approximation (median error was R$ 12 on GRU-LAX).
3. Predicts every pair up to `--max-days` and re-checks the `--top` best with real searches.
4. Prints the cheapest real prices with links, plus min and median per departure month.

The durations must include values whose differences have gcd 1 (for example `7,8` or `7,10,14`). With `7,14` the fit cannot compare a Monday departure with a Tuesday one, so the CLI refuses it.

## Price history

Every search becomes one row in the `searches` table:

`searched_at, snapshot_date, origin, dest, depart, ret, trip, airlines, must, cabin, adults, currency, market, price, n_results, best_label, tfs`

- `price` is NULL when Google returned a page without results ("no data", not "no flights").
- `best_label` keeps Google's description of the cheapest itinerary.
- The same search made again within six hours is read from the database. Re-running a sweep on the same day is free, and the daily job stores one fresh snapshot per day.

`history` prints, for each collection day, the cheapest price found, the change from the previous day, the dates of that cheapest pair and how many searches backed it.

## Daily collection (Windows Task Scheduler)

Create `%USERPROFILE%\.gflights\daily.ps1`:

```powershell
$py  = "C:\path\to\python.exe"
$g   = "C:\path\to\travel-hacking-toolkit\plugins\travel-hacking-toolkit\skills\google-flights-sweep\scripts\gflights.py"
$log = "$env:USERPROFILE\.gflights\logs\$(Get-Date -Format yyyy-MM-dd).log"
New-Item -ItemType Directory -Force (Split-Path $log) | Out-Null
& $py $g sweep GRU LAX --airlines LA --from 2027-04-01 --to 2027-12-31 --durations 7,8 --top 15 --workers 3 --budget 700 *>> $log
Start-Sleep -Seconds 600
& $py $g sweep GRU SEA --airlines LA,DL --must LATAM --from 2027-04-01 --to 2027-12-31 --durations 7,8 --top 15 --workers 3 --budget 700 *>> $log
```

Register it to run every day at 10:00:

```powershell
schtasks /create /tn gflights-daily /sc daily /st 10:00 /f /tr "powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File %USERPROFILE%\.gflights\daily.ps1"
schtasks /run /tn gflights-daily      # test now
schtasks /query /tn gflights-daily    # next run time
```

The task runs only while you are logged in and the PC is on. On macOS or Linux use cron with the same two commands.

## Limits

- **Empty pages.** Google sometimes renders the page without results. Those searches are stored as NULL and retried next time.
- **Trips longer than ~30 days** always come back empty over HTTP. Check those in the browser.
- **Rate limit.** After roughly 1,400 rapid searches Google returns empty pages for a while. The CLI stops after 30 empty pages in a row, keeps what it already saved and tells you to retry in about an hour. Keep daily jobs well under that (two routes at about 550 searches each is fine).
- **Horizon.** Google sells about 330 days ahead; later dates are cut from the window automatically and enter it as time passes.
- **Price shown.** It is the cheapest fare Google shows (often without a checked bag), in the chosen currency. Open the link to see fare families and book.
- Labels are parsed in Portuguese (`hl=pt-BR` is fixed); currency and market are independent of that.

## Tests

```bash
python3 -m unittest discover -s plugins/travel-hacking-toolkit/skills/google-flights-sweep/tests
```

The tests need no network. They check the URL encoder against real Google `tfs` values, the label parser, the price model, the cache, the budget and the rate-limit guard.
