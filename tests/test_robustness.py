import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
from cache_doctor.analyze import compute_metrics, norm_prompt, parse_log
from cache_doctor.cli import main
from cache_doctor.report import render_metrics
from cache_doctor.suggest import suggest


class RobustnessTests(unittest.TestCase):
    def test_event_thresholds_and_ranges(self):
        m = compute_metrics([{'hit': True, 'similarity': .1, 'threshold': .9},
                             {'hit': True, 'similarity': '.72', 'threshold': '.7'},
                             {'hit': False, 'similarity': '.68', 'threshold': '.7'},
                             {'hit': True, 'similarity': 1.1, 'threshold': True}])
        self.assertEqual((m['borderline_hits'], m['near_misses']), (1, 1))
        self.assertEqual(m['avg_sim_hit'], .41)
        self.assertEqual(m['threshold'], .7)

    def test_boolean_and_numeric_validation(self):
        m = compute_metrics([{'hit': ' false ', 'flag_wrong': 'true', 'similarity': True},
                             {'hit': ' YES ', 'flag_wrong': 'false', 'similarity': 'NaN', 'threshold': 'inf', 'ttl_seconds': '10', 'cache_age_seconds': '9'},
                             {'hit': 1, 'flag_wrong': '1', 'similarity': '0.9', 'ttl_seconds': True, 'cache_age_seconds': 9},
                             {'hit': 'garbage', 'similarity': '-2'}])
        self.assertEqual((m['hits'], m['wrong_hits'], m['stale_hits']), (2, 1, 1))
        self.assertEqual(m['avg_sim_hit'], .9)
        self.assertEqual(m['threshold'], .9)

    def test_parse_bom_array_stdin_and_invalid_constants(self):
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', delete=False) as f:
            f.write('\ufeff  [{"hit": true}]')
            path = f.name
        try:
            self.assertEqual(len(parse_log(path)), 1)
        finally:
            os.unlink(path)
        with patch('sys.stdin', io.StringIO('{"hit": false}\n')):
            self.assertEqual(len(parse_log('-')), 1)
        with patch('sys.stdin', io.StringIO('{}\n{"x": NaN}\n')):
            with self.assertRaisesRegex(ValueError, 'line 2'):
                parse_log('-')
        with patch('sys.stdin', io.StringIO('[Infinity]')):
            with self.assertRaises(ValueError):
                parse_log('-')
        with patch('sys.stdin', io.StringIO('[{} , 1]')):
            with self.assertRaises(ValueError):
                parse_log('-')

    def test_prompt_normalization_and_non_strings(self):
        self.assertEqual(norm_prompt(' What is AI? '), 'what is ai')
        self.assertEqual(norm_prompt('Cafe\u0301\u200b!'), norm_prompt('CAFÉ'))
        self.assertEqual(norm_prompt(123), '')
        self.assertEqual(norm_prompt(None), '')
        m = compute_metrics([{'prompt': 123, 'cache_key': 'a'},
                             {'prompt': 'Hello!', 'cache_key': 'a'},
                             {'prompt': 'hello', 'cache_key': 'b'}])
        self.assertEqual((m['frag_groups'], m['frag_requests']), (1, 2))

    def test_timestamps_and_unknown_reasons(self):
        m = compute_metrics([{'ts': '2026-10-11T01:30:00+02:00', 'miss_reason': 'evicted'},
                             {'ts': '2026-10-10T23:30:00Z'},
                             {'ts': '1791675000', 'hit': True},
                             {'ts': 1791675000000, 'hit': True},
                             {'ts': 'bad'}, {'ts': '2026-10-11T02:00:00'}])
        self.assertEqual(m['rolling_hourly']['2026-10-10T23:00'], .5)
        self.assertEqual(list(m['rolling_hourly'])[-1], 'unknown')
        self.assertEqual(m['miss_reasons']['unknown'], 4)

    def test_suggest_garbage_and_strings(self):
        codes = [s['code'] for s in suggest({'total': '5', 'hits': '1', 'hit_rate': '0.2', 'threshold': '0.9', 'wrong_hits': '1'})]
        self.assertIn('POLLUTION_CONFIRMED', codes)
        self.assertIn('LOW_HIT_RATE', codes)
        self.assertEqual(suggest({'total': True})[0]['code'], 'NO_DATA')
        self.assertIn('0.9', suggest({'total': 1, 'wrong_hits': 1, 'threshold': 'abc'})[0]['action'])
        suggest({'total': 1, 'hits': {}, 'borderline_share': [], 'threshold': None})

    def test_cli_stdin_and_exclusive(self):
        with patch('sys.stdin', io.StringIO('[{"hit": true}]')), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(['analyze', '-', '--json']), 0)
            self.assertEqual(json.loads(out.getvalue())['hits'], 1)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
            main(['suggest', '--log', 'a', '--state', 'b'])
        self.assertEqual(exc.exception.code, 2)

    def test_partial_report(self):
        self.assertIn('events analyzed', render_metrics({}))
        self.assertIn('expired', render_metrics({'misses': 1, 'miss_reasons': {'expired': 1}}))
