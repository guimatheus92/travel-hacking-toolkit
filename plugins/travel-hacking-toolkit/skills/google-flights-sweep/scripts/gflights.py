#!/usr/bin/env python3
"""Google Flights date sweep with a local SQLite price history. Standard library only.

Reads the server-rendered results page (`/travel/flights/search?tfs=...`) with a plain
HTTP GET, so no browser, API key or MCP server is needed. Every search is stored in
SQLite with the day it was made, which gives a price history for free.

    gflights.py price   GRU LAX 2027-05-15 2027-06-08 --airlines LA
    gflights.py sweep   GRU LAX,SEA --from 2027-05-01 --to 2027-08-31 --airlines LA
    gflights.py history GRU LAX [--depart 2027-05-15 --return 2027-06-08]
    gflights.py export  --csv prices.csv
"""
import argparse
import base64
import csv
import datetime as dt
import html
import math
import os
import re
import sqlite3
import statistics
import sys
import threading
import time
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36')
CABINS = {'economy': 1, 'premium': 2, 'business': 3, 'first': 4}
HORIZON_DAYS = 330          # Google Flights sells roughly 11 months ahead
CACHE_HOURS = 6             # same search on the same day within this window is read from the DB
DEFAULT_DB = os.environ.get('GFLIGHTS_DB') or os.path.join(os.path.expanduser('~'), '.gflights', 'prices.db')


# ---------------------------------------------------------------- tfs encoding
def _varint(n):
    n &= (1 << 64) - 1
    out = bytearray()
    while True:
        b, n = n & 0x7F, n >> 7
        out.append(b | 0x80 if n else b)
        if not n:
            return bytes(out)


def _field(num, val):
    if isinstance(val, int):
        return _varint(num << 3) + _varint(val)
    if isinstance(val, str):
        val = val.encode()
    return _varint(num << 3 | 2) + _varint(len(val)) + val


def encode_tfs(origin, dest, depart, ret=None, airlines=(), cabin='economy', adults=1):
    """Protobuf behind the `tfs=` URL parameter (layout decoded from a real Google URL)."""
    def seg(o, d, date):
        body = _field(2, date) + b''.join(_field(6, a) for a in airlines)
        body += _field(13, _field(1, 1) + _field(2, o)) + _field(14, _field(1, 1) + _field(2, d))
        return _field(3, body)
    b = _field(1, 28) + _field(2, 2) + seg(origin, dest, depart)
    if ret:
        b += seg(dest, origin, ret)
    b += b''.join(_field(8, 1) for _ in range(adults))
    b += _field(9, CABINS[cabin]) + _field(14, 1) + _field(16, _field(1, -1)) + _field(19, 1 if ret else 2)
    return base64.urlsafe_b64encode(b).decode().rstrip('=')


def flights_url(tfs, currency='BRL', market='BR'):
    # hl is fixed to pt-BR because parse_labels() reads the Portuguese aria-labels.
    return f'https://www.google.com/travel/flights/search?tfs={tfs}&hl=pt-BR&gl={market}&curr={currency}'


# ---------------------------------------------------------------- parsing
_PRICE = re.compile(r'(?:Preço total a partir de|A partir de|From) ([\d.,]+) ')


def parse_labels(page, must=''):
    """[(price, label)] for every itinerary aria-label, cheapest first.

    Round trip: "Preço total a partir de 3813 Reais brasileiros, ida e volta. ..."
    One way:    "A partir de 4481 Reais brasileiros. Voo da LATAM ..."
    """
    out = set()
    for raw in re.findall(r'aria-label="([^"]*)"', page):
        label = html.unescape(raw)
        m = _PRICE.match(label)
        if m and ('Voo' in label or 'flight' in label) and must.lower() in label.lower():
            out.add((int(re.sub(r'\D', '', m.group(1))), label))
    return sorted(out)


def short_label(label):
    s = re.sub(r'^.*?(Voo |[0-9]+ stop|Nonstop)', r'\1', label)
    s = re.sub(r'Sai do aeroporto .*? às (\S+) do dia (.*?) e chega no aeroporto .*? às (\S+) do dia (.*?)\.',
               r'\1 (\2) -> \3 (\4).', s)
    s = re.sub(r' no aeroporto [^,]*, em ?', ' em ', s)
    return re.sub(r'\s+', ' ', s.replace('Selecionar voo', '')).strip()


def fetch(url, must='', tries=3):
    """(price|None, n_results, best_label) or None on network failure. Empty page = no data, not 'no flights'."""
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept-Language': 'pt-BR'})
            page = urllib.request.urlopen(req, timeout=40).read().decode('utf-8', 'ignore')
            items = parse_labels(page, must)
            return (items[0][0], len(items), items[0][1]) if items else (None, 0, None)
        except Exception:
            time.sleep(3 * (i + 1))
    return None


# ---------------------------------------------------------------- storage
SCHEMA = '''
CREATE TABLE IF NOT EXISTS searches(
  id INTEGER PRIMARY KEY, searched_at TEXT NOT NULL, snapshot_date TEXT NOT NULL,
  origin TEXT, dest TEXT, depart TEXT, ret TEXT, trip TEXT, airlines TEXT, must TEXT,
  cabin TEXT, adults INTEGER, currency TEXT, market TEXT,
  price INTEGER, n_results INTEGER, best_label TEXT, tfs TEXT);
CREATE INDEX IF NOT EXISTS ix_route ON searches(origin, dest, depart, ret, airlines, snapshot_date);
CREATE INDEX IF NOT EXISTS ix_tfs ON searches(tfs, searched_at);
'''
COLS = ('searched_at', 'snapshot_date', 'origin', 'dest', 'depart', 'ret', 'trip', 'airlines', 'must',
        'cabin', 'adults', 'currency', 'market', 'price', 'n_results', 'best_label', 'tfs')


def db_connect(path=DEFAULT_DB):
    if path != ':memory:':
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    return conn


def save(conn, rows):
    conn.executemany(f'INSERT INTO searches({",".join(COLS)}) VALUES ({",".join("?" * len(COLS))})',
                     [tuple(r[c] for c in COLS) for r in rows])
    conn.commit()


class Searcher:
    """Runs searches with the shared filters; reads fresh results from the DB, writes every new one."""

    def __init__(self, conn, airlines=(), must='', cabin='economy', adults=1, currency='BRL',
                 market='BR', workers=4, fresh=False, max_empty=30, log=print):
        self.conn, self.airlines, self.must, self.cabin, self.adults = conn, tuple(airlines), must, cabin, adults
        self.currency, self.market, self.workers, self.fresh, self.max_empty = currency, market, workers, fresh, max_empty
        self.log = log
        self.stats = {'new': 0, 'cached': 0, 'empty': 0, 'failed': 0}
        self.throttled = False

    def tfs(self, origin, dest, depart, ret):
        return encode_tfs(origin, dest, depart, ret, self.airlines, self.cabin, self.adults)

    def _cached(self, tfs):
        if self.fresh:
            return None
        since = (dt.datetime.now() - dt.timedelta(hours=CACHE_HOURS)).isoformat(timespec='seconds')
        return self.conn.execute(
            'SELECT price, n_results, best_label FROM searches WHERE tfs=? AND must=? AND currency=? AND market=? '
            'AND searched_at>=? AND price IS NOT NULL ORDER BY searched_at DESC LIMIT 1',
            (tfs, self.must, self.currency, self.market, since)).fetchone()

    def run(self, origin, dest, pairs, budget=None):
        """{(depart, ret): price|None} for every pair (ret may be None for one-way)."""
        out, todo = {}, []
        for p in dict.fromkeys(pairs):
            hit = self._cached(self.tfs(origin, dest, *p))
            if hit:
                out[p] = hit[0]
                self.stats['cached'] += 1
            else:
                todo.append(p)
        if budget is not None and len(todo) > budget:
            raise SystemExit(f'{len(todo)} new searches needed, over --budget {budget}. '
                             'Narrow the window, use fewer --durations or raise --budget.')
        lock, streak, stop = threading.Lock(), [0], threading.Event()

        def one(p):
            if stop.is_set():
                return p, 'skipped'
            res = fetch(flights_url(self.tfs(origin, dest, *p), self.currency, self.market), self.must)
            with lock:
                streak[0] = 0 if (res and res[0] is not None) else streak[0] + 1
                if streak[0] >= self.max_empty:
                    stop.set()
            return p, res

        now = dt.datetime.now()
        rows = []
        with ThreadPoolExecutor(self.workers) as pool:
            for p, res in pool.map(one, todo):
                if res == 'skipped':
                    continue
                if res is None:
                    self.stats['failed'] += 1
                    out[p] = None
                    continue
                price, n, label = res
                out[p] = price
                self.stats['new'] += 1
                self.stats['empty'] += price is None
                rows.append(dict(searched_at=now.isoformat(timespec='seconds'), snapshot_date=now.date().isoformat(),
                                 origin=origin, dest=dest, depart=p[0], ret=p[1], trip='RT' if p[1] else 'OW',
                                 airlines=','.join(self.airlines), must=self.must, cabin=self.cabin,
                                 adults=self.adults, currency=self.currency, market=self.market,
                                 price=price, n_results=n, best_label=label, tfs=self.tfs(origin, dest, *p)))
        save(self.conn, rows)
        if stop.is_set():
            self.throttled = True
            self.log(f'!! {self.max_empty} empty pages in a row: Google is probably rate-limiting. '
                     'Results so far are saved; try again in ~1 hour.')
        return out


# ---------------------------------------------------------------- sweep model
def check_durations(durations):
    """The additive fit links departure days only through differences between durations;
    their gcd must be 1 or the days split into disconnected groups (e.g. 7,14 -> 7 groups)."""
    diffs = [abs(a - b) for a in durations for b in durations if a != b]
    if not diffs or math.gcd(*diffs) != 1:
        raise SystemExit(f'--durations {",".join(map(str, durations))}: use at least two values whose '
                         'differences have gcd 1, e.g. 7,8 or 7,10,14.')


def fit(eqs, iters=300):
    """Least squares for price(depart, ret) ~ f(depart) + g(ret), Gauss-Seidel.
    ponytail: additive model (half fare out + half fare back); the best predicted pairs are always re-checked."""
    by_a, by_b = defaultdict(list), defaultdict(list)
    for a, b, v in eqs:
        by_a[a].append((b, v))
        by_b[b].append((a, v))
    f = {a: min(v for _, v in l) / 2 for a, l in by_a.items()}
    g = {b: min(v for _, v in l) / 2 for b, l in by_b.items()}
    for _ in range(iters):
        for a, l in by_a.items():
            f[a] = sum(v - g[b] for b, v in l) / len(l)
        for b, l in by_b.items():
            g[b] = sum(v - f[a] for a, v in l) / len(l)
    return f, g


def predict(f, g, min_days=1, max_days=30):
    D = dt.date.fromisoformat
    return sorted((f[a] + g[b], a, b) for a in f for b in g if min_days <= (D(b) - D(a)).days <= max_days)


def sweep(s, origin, dest, start, end, durations=(7, 10, 14, 21), max_days=30, top=20, budget=600,
          links=3, today=None, log=print):
    today = today or dt.date.today()
    check_durations(durations)
    horizon = today + dt.timedelta(HORIZON_DAYS)
    if end > horizon:
        log(f'note: Google sells ~{HORIZON_DAYS} days ahead; window cut at {horizon} (was {end}).')
        end = horizon
    start = max(start, today + dt.timedelta(1))
    days = [start + dt.timedelta(i) for i in range((end - start).days + 1)]
    pairs = [(d.isoformat(), (d + dt.timedelta(k)).isoformat()) for k in durations for d in days
             if d + dt.timedelta(k) <= end]
    if not pairs:
        raise SystemExit('window too short for the chosen --durations')
    s.stats = {k: 0 for k in s.stats}
    obs = s.run(origin, dest, pairs, budget)
    eqs = [(a, b, v) for (a, b), v in obs.items() if isinstance(v, int)]
    if not eqs:
        log(f'{origin}-{dest}: no prices found ({s.stats}).')
        return []
    f, g = fit(eqs)
    resid = sorted(abs(v - f[a] - g[b]) for a, b, v in eqs)
    cand = [(a, b) for _, a, b in predict(f, g, 1, max_days)[:top]]
    if not s.throttled:
        obs.update(s.run(origin, dest, [p for p in cand if p not in obs]))
    real = sorted((v, a, b) for (a, b), v in obs.items() if isinstance(v, int))

    D = dt.date.fromisoformat
    air = ','.join(s.airlines) or 'any'
    log(f'== {origin}-{dest}  airlines={air}{"  must=" + s.must if s.must else ""}  {start}..{end}  '
        f'trips 1-{max_days} days  ({s.stats["new"]} new, {s.stats["cached"]} cached, '
        f'{s.stats["empty"]} empty, {s.stats["failed"]} failed; fit error median {resid[len(resid) // 2]:.0f})')
    log(f'{"#":>3}  depart      return      days  {s.currency:>8}')
    for i, (v, a, b) in enumerate(real[:top], 1):
        link = '  ' + flights_url(s.tfs(origin, dest, a, b), s.currency, s.market) if i <= links else ''
        log(f'{i:>3}  {a}  {b}  {(D(b) - D(a)).days:>4}  {v:>8,}{link}')
    log('by departure month (min / median, searched pairs):')
    for m in sorted({a[:7] for _, a, _ in real}):
        vs = [v for v, a, _ in real if a[:7] == m]
        log(f'  {m}  {min(vs):>8,} / {int(statistics.median(vs)):>8,}')
    return real


# ---------------------------------------------------------------- history / export
def history(conn, origin, dest, depart=None, ret=None, airlines=None, must=None, start=None, end=None, log=print):
    q = 'SELECT snapshot_date, airlines, must, depart, ret, price FROM searches WHERE origin=? AND dest=? AND price IS NOT NULL'
    args = [origin, dest]
    for col, val in (('depart', depart), ('ret', ret), ('airlines', airlines), ('must', must)):
        if val is not None:
            q += f' AND {col}=?'
            args.append(val)
    if start:
        q += ' AND depart>=?'
        args.append(start)
    if end:
        q += ' AND depart<=?'
        args.append(end)
    days = defaultdict(list)                     # (airlines, must) -> snapshot_date -> [(price, depart, ret)]
    for snap, air, mu, a, b, p in conn.execute(q, args):
        days[(air or '', mu or '', snap)].append((p, a, b))
    if not days:
        log('no data')
        return {}
    best = {k: (min(v), len(v)) for k, v in days.items()}
    for air, mu in sorted({k[:2] for k in best}):
        log(f'== {origin}-{dest}  airlines={air or "any"}{"  must=" + mu if mu else ""}'
            f'{"  pair " + str(depart) + " / " + str(ret) if depart else ""}')
        log('  day         cheapest  change  depart      return      searches')
        prev = None
        for key in sorted(k for k in best if k[:2] == (air, mu)):
            (p, a, b), n = best[key]
            log(f'  {key[2]}  {p:>8,}  {f"{p - prev:+,}" if prev is not None else "":>6}  {a}  {b or "-":10}  {n:>8}')
            prev = p
    return best


def export(conn, path):
    cur = conn.execute(f'SELECT {",".join(COLS)} FROM searches ORDER BY searched_at')
    with open(path, 'w', newline='', encoding='utf-8') as fh:
        w = csv.writer(fh)
        w.writerow(COLS)
        w.writerows(cur)
    print(f'exported to {path}')


# ---------------------------------------------------------------- CLI
def main(argv=None):
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    date = dt.date.fromisoformat
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--db', default=DEFAULT_DB, help=f'SQLite file (default {DEFAULT_DB}, or $GFLIGHTS_DB)')
    filt = argparse.ArgumentParser(add_help=False)
    filt.add_argument('--airlines', default='', help='Google airline filter, IATA codes, e.g. LA or LA,DL')
    filt.add_argument('--must', default='', help='text every itinerary must contain, e.g. LATAM')
    filt.add_argument('--cabin', default='economy', choices=CABINS)
    filt.add_argument('--adults', type=int, default=1)
    filt.add_argument('--currency', default='BRL')
    filt.add_argument('--market', default='BR', help='Google country (gl), e.g. BR, US')
    filt.add_argument('--workers', type=int, default=4)
    filt.add_argument('--fresh', action='store_true', help=f'ignore results saved in the last {CACHE_HOURS}h')

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('price', parents=[common, filt], help='one date pair (or one-way)')
    p.add_argument('origin'); p.add_argument('dest'); p.add_argument('depart', type=date)
    p.add_argument('ret', type=date, nargs='?')
    s = sub.add_parser('sweep', parents=[common, filt], help='cheapest round trips over a date window')
    s.add_argument('origin'); s.add_argument('dest', help='one or more, comma separated')
    s.add_argument('--from', dest='start', type=date, required=True)
    s.add_argument('--to', dest='end', type=date, required=True)
    s.add_argument('--durations', default='7,10,14,21', help='fixed trip lengths searched for every day')
    s.add_argument('--max-days', type=int, default=30, help='longest trip considered (Google hides >~30 over HTTP)')
    s.add_argument('--top', type=int, default=20, help='predicted pairs re-checked and rows printed')
    s.add_argument('--budget', type=int, default=600, help='max new searches per route')
    s.add_argument('--links', type=int, default=3, help='rows printed with a Google Flights link')
    h = sub.add_parser('history', parents=[common], help='cheapest price per collection day')
    h.add_argument('origin'); h.add_argument('dest')
    h.add_argument('--depart'); h.add_argument('--return', dest='ret')
    h.add_argument('--airlines'); h.add_argument('--must')
    h.add_argument('--from', dest='start', help='departures on or after'); h.add_argument('--to', dest='end')
    e = sub.add_parser('export', parents=[common], help='dump the database to CSV')
    e.add_argument('--csv', required=True)
    a = ap.parse_args(argv)

    conn = db_connect(a.db)
    if a.cmd == 'history':
        history(conn, a.origin.upper(), a.dest.upper(), a.depart, a.ret, a.airlines, a.must, a.start, a.end)
        return
    if a.cmd == 'export':
        export(conn, a.csv)
        return
    srch = Searcher(conn, [x for x in a.airlines.upper().split(',') if x], a.must, a.cabin, a.adults,
                    a.currency.upper(), a.market.upper(), a.workers, a.fresh)
    if a.cmd == 'price':
        o, d = a.origin.upper(), a.dest.upper()
        dep, ret = a.depart.isoformat(), a.ret.isoformat() if a.ret else None
        url = flights_url(srch.tfs(o, d, dep, ret), srch.currency, srch.market)
        price = srch.run(o, d, [(dep, ret)])[(dep, ret)]
        row = conn.execute('SELECT best_label FROM searches WHERE tfs=? ORDER BY id DESC LIMIT 1', (srch.tfs(o, d, dep, ret),)).fetchone()
        print(f'{o}-{d} {dep}{" / " + ret if ret else " one-way"}: '
              f'{f"{price:,} {srch.currency}" if price else "no data (empty page; try again later)"}')
        if row and row[0]:
            print('  ' + short_label(row[0])[:240])
        print('  ' + url)
        return
    for dest in [x.strip().upper() for x in a.dest.split(',') if x.strip()]:
        sweep(srch, a.origin.upper(), dest, a.start, a.end, [int(x) for x in a.durations.split(',')],
              a.max_days, a.top, a.budget, a.links)
        srch.throttled = False


if __name__ == '__main__':
    main()
