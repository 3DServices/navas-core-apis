"""
overspeed.py -- overspeeding measured against a speed the user picks.

The Overspeeding report used to list only the speed alerts that had fired,
so it could only ever show the limit an alert rule was set to. With a
speed_limit the report reads the GPS history instead and lists every stretch
of driving above that speed, whatever the alert rules say.

A stretch is a run of consecutive fixes above the limit. A gap of more than
MAX_GAP between two fixes (the unit was off, or out of coverage) ends it, so
two separate incidents are not joined into one long one.
"""

from datetime import timedelta

# Speeds a user may ask for, in km/h.
LOWEST_LIMIT = 1
HIGHEST_LIMIT = 300

# A fix faster than this is a GPS glitch, not a vehicle.
IMPLAUSIBLE_SPEED = 300

# Reading every fix is one query per unit per day; a month is the most the
# report asks for at once.
MAX_DAYS = 31

MAX_GAP = timedelta(minutes=5)

# Day reads run side by side; Cassandra sessions are thread-safe.
PARALLEL_READS = 16


def speed_limit(value):
    """(limit, problem). (None, None) when no limit was sent."""
    if value is None or str(value).strip() == '':
        return None, None
    try:
        limit = float(str(value).strip())
    except ValueError:
        limit = None
    if limit is None or limit != limit or not LOWEST_LIMIT <= limit <= HIGHEST_LIMIT:
        return None, ('speed_limit must be a speed in km/h from %d to %d.'
                      % (LOWEST_LIMIT, HIGHEST_LIMIT))
    return (int(limit) if limit == int(limit) else limit), None


def _speed(fix):
    try:
        speed = float(fix.get('speed'))
    except (TypeError, ValueError):
        return None
    if speed != speed or speed < 0 or speed > IMPLAUSIBLE_SPEED:
        return None
    return speed


def _figure(n):
    return str(int(round(n))) if abs(n - round(n)) < 0.05 else '%.1f' % n


def _duration(seconds):
    seconds = int(round(seconds))
    if seconds < 60:
        return '%d s' % seconds
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return '%d min %02d s' % (minutes, seconds)
    hours, minutes = divmod(minutes, 60)
    return '%d h %02d min' % (hours, minutes)


def episodes(fixes, limit, max_gap=MAX_GAP):
    """The stretches above `limit`, oldest first, as report rows.

    fixes  location_store fix dicts in any order; ones without a readable
           time or speed are skipped
    """
    timed = sorted((f for f in fixes if f.get('at') is not None and _speed(f) is not None),
                   key=lambda f: f['at'])
    runs, run, previous = [], [], None
    for fix in timed:
        over = _speed(fix) > limit
        broken = previous is not None and fix['at'] - previous['at'] > max_gap
        if run and (not over or broken):
            runs.append(run)
            run = []
        if over:
            run.append(fix)
        previous = fix
    if run:
        runs.append(run)
    return [_row(run, limit) for run in runs]


def compact(fixes, limit):
    """What episodes() needs from a day's fixes, which can be 13,000: every
    fix above the limit, and the first fix of each run below it (which is
    enough to end a stretch). Time order, oldest first."""
    kept, below = [], False
    timed = sorted((f for f in fixes if f.get('at') is not None and _speed(f) is not None),
                   key=lambda f: f['at'])
    for fix in timed:
        if _speed(fix) > limit:
            kept.append(fix)
            below = False
        elif not below:
            kept.append(fix)
            below = True
    return kept


def _row(run, limit):
    first, last = run[0], run[-1]
    top = max(run, key=_speed)
    top_speed = _speed(top)
    place = str(top.get('place') or '').strip()
    coordinates = '%s, %s' % (top.get('lat'), top.get('lon'))
    return {
        "date_logged": first['at'].strftime('%d-%m-%Y'),
        "start_time": first['at'].strftime('%H:%M:%S'),
        "end_time": last['at'].strftime('%H:%M:%S'),
        "duration": _duration((last['at'] - first['at']).total_seconds()),
        "moving_speed": _figure(top_speed) + "KM/H",
        "top_speed": top_speed,
        "over_by": _figure(top_speed - limit) + " km/h",
        "speed_limit": limit,
        "event_triggered": "Over %s km/h" % _figure(limit),
        "location_point": place or coordinates,
        "gps_coordinates": coordinates,
        "fixes": len(run),
    }
