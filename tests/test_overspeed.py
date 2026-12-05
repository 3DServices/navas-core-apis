#!/usr/bin/env python3
"""
test_overspeed.py -- the Overspeeding report against a speed the user picks.

  * speed_limit is optional; when sent it is a km/h figure from 1 to 300
  * a stretch is consecutive fixes above the limit; a fix at or under the
    limit, or a gap of more than five minutes, ends it
  * each stretch reports its date, start, end, duration and top speed
  * GPS glitches (over 300 km/h) and unreadable speeds are ignored
  * compact() keeps what episodes() needs and gives the same answer

Run:
    python tests/test_overspeed.py
"""

import os
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'endpoints'))
import overspeed  # noqa: E402

PASS, FAIL = [], []


def check(name, got, want):
    (PASS if got == want else FAIL).append(
        name if got == want else '%s\n      got  %r\n      want %r'
        % (name, got, want))


def fix(clock, speed, place='Kampala Rd'):
    h, m, s = (int(x) for x in clock.split(':'))
    return {'at': datetime(2026, 11, 20, h, m, s), 'speed': speed,
            'place': place, 'lat': 0.31, 'lon': 32.58}


def test_limit():
    check('1a no limit sent', overspeed.speed_limit(None), (None, None))
    check('1b empty text', overspeed.speed_limit(''), (None, None))
    check('1c a whole number', overspeed.speed_limit(58), (58, None))
    check('1d text', overspeed.speed_limit('43'), (43, None))
    check('1e a fraction kept', overspeed.speed_limit('42.5'), (42.5, None))
    problem = 'speed_limit must be a speed in km/h from 1 to 300.'
    for bad in ('0', '-5', '301', 'fast', 'nan'):
        check('1f refused: %s' % bad, overspeed.speed_limit(bad), (None, problem))


def test_episodes():
    fixes = [
        fix('08:00:00', 20),
        fix('08:00:30', 35),            # over 30
        fix('08:01:00', 52, 'Jinja Rd'),  # the top
        fix('08:01:30', 31),
        fix('08:02:00', 30),            # at the limit ends it
        fix('08:30:00', 45),            # a second stretch, one fix
    ]
    rows = overspeed.episodes(list(reversed(fixes)), 30)
    check('2a two stretches', len(rows), 2)
    first = rows[0]
    check('2b first times', (first['date_logged'], first['start_time'], first['end_time']),
          ('20-11-2026', '08:00:30', '08:01:30'))
    check('2c duration', first['duration'], '1 min 00 s')
    check('2d top speed and where', (first['moving_speed'], first['location_point']),
          ('52KM/H', 'Jinja Rd'))
    check('2e the limit and by how much', (first['event_triggered'], first['over_by']),
          ('Over 30 km/h', '22 km/h'))
    check('2f one fix is a stretch of 0 s', (rows[1]['duration'], rows[1]['fixes']), ('0 s', 1))

    check('3a a higher limit drops the slower stretch',
          [r['start_time'] for r in overspeed.episodes(fixes, 50)], ['08:01:00'])
    check('3b nothing over the limit', overspeed.episodes(fixes, 60), [])

    gap = [fix('09:00:00', 70), fix('09:01:00', 72), fix('09:10:00', 71)]
    check('4a a gap of over five minutes splits a stretch',
          [r['start_time'] for r in overspeed.episodes(gap, 60)], ['09:00:00', '09:10:00'])

    noisy = [fix('10:00:00', 65), fix('10:00:30', 450), fix('10:01:00', None),
             fix('10:01:30', 'x'), fix('10:02:00', 66)]
    rows = overspeed.episodes(noisy, 60)
    check('5a glitches and unreadable speeds are skipped',
          [(r['start_time'], r['end_time'], r['moving_speed']) for r in rows],
          [('10:00:00', '10:02:00', '66KM/H')])
    check('5b a fix with no time is skipped',
          overspeed.episodes([{'at': None, 'speed': 90}], 60), [])


def test_compact():
    fixes = [fix('11:%02d:00' % m, s) for m, s in enumerate(
        [10, 12, 14, 70, 75, 20, 22, 24, 26, 80, 30, 85, 86])]
    kept = overspeed.compact(fixes, 60)
    check('6a under-limit runs shrink to their first fix', len(kept), 8)
    check('6b same stretches as the full day',
          overspeed.episodes(kept, 60), overspeed.episodes(fixes, 60))


def main():
    test_limit()
    test_episodes()
    test_compact()
    for name in PASS:
        print('  ok   ' + name)
    for name in FAIL:
        print('  FAIL ' + name)
    print('\n%d passed, %d failed' % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == '__main__':
    sys.exit(main())
