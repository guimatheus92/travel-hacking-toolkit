#!/usr/bin/env python3
"""Unit tests for gflights.py. No network.

Run with either:
    python3 -m unittest discover -s plugins/travel-hacking-toolkit/skills/google-flights-sweep/tests
    python3 -m pytest plugins/travel-hacking-toolkit/skills/google-flights-sweep/tests
"""
import datetime as dt
import importlib.util
import io
import os
import unittest
from contextlib import redirect_stdout

_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location('gflights', os.path.join(_HERE, '..', 'scripts', 'gflights.py'))
gf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gf)

# Real tfs values copied from Google Flights URLs (LATAM filter, 1 adult, economy).
GOLDEN_RT = ('CBwQAhoiEgoyMDI3LTA1LTE1MgJMQWoHCAESA0dSVXIHCAESA0xBWBoiEgoyMDI3LTA2LTA4MgJMQWoHCAESA0xBWHIHCAESA0dSVUAB'
             'SAFwAYIBCwj___________8BmAEB')
GOLDEN_OW = 'CBwQAhoiEgoyMDI3LTA1LTE1MgJMQWoHCAESA0dSVXIHCAESA0xBWEABSAFwAYIBCwj___________8BmAEC'
GOLDEN_RT_NOFILTER = ('CBwQAhoeEgoyMDI3LTA1LTE1agcIARIDR1JVcgcIARIDU0VBGh4SCjIwMjctMDYtMDhqBwgBEgNTRUFyBwgBEgNHUlVAAUgBcAGC'
                      'AQsI____________AZgBAQ')

PAGE = '''
<div aria-label="Preço total a partir de 3813 Reais brasileiros, ida e volta. Voo da LATAM com 1 parada. Operado por Latam Airlines Group. Sai do aeroporto Aeroporto Internacional de São Paulo às 16:30 do dia sábado, maio 15 e chega no aeroporto Aeroporto Internacional de Los Angeles às 07:45 do dia domingo, maio 16. Duração total: 19h 15 min. Selecionar voo"></div>
<div aria-label="Preço total a partir de 4492 Reais brasileiros, ida e volta. Voo da COPA com 1 parada. Selecionar voo"></div>
<div aria-label="Preço total a partir de 3813 Reais brasileiros, ida e volta. Voo da LATAM com 1 parada. Operado por Latam Airlines Group. Sai do aeroporto Aeroporto Internacional de São Paulo às 16:30 do dia sábado, maio 15 e chega no aeroporto Aeroporto Internacional de Los Angeles às 07:45 do dia domingo, maio 16. Duração total: 19h 15 min. Selecionar voo"></div>
<button aria-label="Encontre voos de São Paulo (VCP) para Recife (REC) a partir de R$ 652. Operado por LATAM."></button>
<span aria-label="4481 Reais brasileiros"></span>
'''


class EncodeTests(unittest.TestCase):
    def test_round_trip_matches_google(self):
        self.assertEqual(gf.encode_tfs('GRU', 'LAX', '2027-05-15', '2027-06-08', ['LA']), GOLDEN_RT)

    def test_one_way_matches_google(self):
        self.assertEqual(gf.encode_tfs('GRU', 'LAX', '2027-05-15', None, ['LA']), GOLDEN_OW)

    def test_no_airline_filter_matches_google(self):
        self.assertEqual(gf.encode_tfs('GRU', 'SEA', '2027-05-15', '2027-06-08'), GOLDEN_RT_NOFILTER)


class ParseTests(unittest.TestCase):
    def test_cheapest_first_deduplicated_and_cards_ignored(self):
        items = gf.parse_labels(PAGE)
        self.assertEqual([p for p, _ in items], [3813, 4492])

    def test_must_filter(self):
        self.assertEqual([p for p, _ in gf.parse_labels(PAGE, 'copa')], [4492])
        self.assertEqual(gf.parse_labels(PAGE, 'Delta'), [])

    def test_one_way_label(self):
        page = '<a aria-label="A partir de 4481 Reais brasileiros. Voo da LATAM com 1 parada. Selecionar voo"></a>'
        self.assertEqual(gf.parse_labels(page)[0][0], 4481)

    def test_short_label(self):
        s = gf.short_label(gf.parse_labels(PAGE)[0][1])
        self.assertTrue(s.startswith('Voo da LATAM'))
        self.assertIn('16:30 (sábado, maio 15) -> 07:45 (domingo, maio 16)', s)


class ModelTests(unittest.TestCase):
    def test_fit_recovers_cheapest_pair(self):
        d0 = dt.date(2027, 5, 1)
        days = [(d0 + dt.timedelta(i)).isoformat() for i in range(60)]
        f = {d: 2000 + (300 if i % 7 in (4, 5) else 0) + (0 if 20 <= i <= 24 else 150) for i, d in enumerate(days)}
        g = {d: 1800 + (0 if 40 <= i <= 42 else 200) for i, d in enumerate(days)}
        eqs = [(days[i], days[i + k], f[days[i]] + g[days[i + k]]) for k in (7, 10, 14, 21) for i in range(60 - k)]
        ff, gg = gf.fit(eqs)
        est, a, b = gf.predict(ff, gg, 1, 30)[0]
        self.assertTrue(days[20] <= a <= days[24] and days[40] <= b <= days[42], (a, b))
        self.assertAlmostEqual(est, f[a] + g[b], delta=1)

    def test_durations_must_connect_days(self):
        gf.check_durations([7, 8])
        gf.check_durations([7, 10, 14, 21])
        with self.assertRaises(SystemExit):
            gf.check_durations([7, 14])
        with self.assertRaises(SystemExit):
            gf.check_durations([7])


class StorageTests(unittest.TestCase):
    def row(self, snap, depart, ret, price):
        return dict(searched_at=snap + 'T10:00:00', snapshot_date=snap, origin='GRU', dest='LAX', depart=depart,
                    ret=ret, trip='RT', airlines='LA', must='', cabin='economy', adults=1, currency='BRL',
                    market='BR', price=price, n_results=1, best_label=None,
                    tfs=gf.encode_tfs('GRU', 'LAX', depart, ret, ['LA']))

    def test_history_cheapest_per_day(self):
        conn = gf.db_connect(':memory:')
        gf.save(conn, [self.row('2026-11-29', '2027-05-15', '2027-06-08', 3813),
                       self.row('2026-11-29', '2027-05-17', '2027-06-07', 3755),
                       self.row('2026-11-30', '2027-05-17', '2027-06-07', 3900),
                       self.row('2026-11-30', '2027-05-18', '2027-06-07', None)])
        with redirect_stdout(io.StringIO()):
            best = gf.history(conn, 'GRU', 'LAX')
        self.assertEqual(best[('LA', '', '2026-11-29')], ((3755, '2027-05-17', '2027-06-07'), 2))
        self.assertEqual(best[('LA', '', '2026-11-30')], ((3900, '2027-05-17', '2027-06-07'), 1))

    def test_cache_hit_avoids_network(self):
        conn = gf.db_connect(':memory:')
        now = dt.datetime.now()
        r = self.row(now.date().isoformat(), '2027-05-15', '2027-06-08', 3813)
        r['searched_at'] = now.isoformat(timespec='seconds')
        gf.save(conn, [r])
        s = gf.Searcher(conn, ['LA'])
        orig, gf.fetch = gf.fetch, lambda *a, **k: self.fail('network called')
        try:
            self.assertEqual(s.run('GRU', 'LAX', [('2027-05-15', '2027-06-08')]), {('2027-05-15', '2027-06-08'): 3813})
        finally:
            gf.fetch = orig
        self.assertEqual(s.stats['cached'], 1)

    def test_budget_and_throttle_guard(self):
        conn = gf.db_connect(':memory:')
        s = gf.Searcher(conn, ['LA'], workers=1, max_empty=3, log=lambda *_: None)
        orig, gf.fetch = gf.fetch, lambda *a, **k: (None, 0, None)
        try:
            with self.assertRaises(SystemExit):
                s.run('GRU', 'LAX', [('2027-05-0%d' % i, '2027-06-01') for i in range(1, 6)], budget=2)
            out = s.run('GRU', 'LAX', [('2027-05-0%d' % i, '2027-06-01') for i in range(1, 8)])
        finally:
            gf.fetch = orig
        self.assertTrue(s.throttled)
        self.assertEqual(s.stats['new'], 3)          # stopped after 3 empty pages, rest skipped
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM searches').fetchone()[0], 3)


if __name__ == '__main__':
    unittest.main()
