"""Planned work: during a maintenance window nothing raises an alarm, and failures do not count.

A window is for everything, for one group or for one website or job. It happens once, every day or every week. Repeated
windows keep their clock time when summer time begins or ends."""
import datetime as dt

REPEATS = {"": "Once", "daily": "Every day", "weekly": "Every week"}
LONGEST = {"": 7 * 86400, "daily": 23 * 3600, "weekly": 6 * 86400}


def covers(w, m):
    """Is this window for this website or job?"""
    return w["monitor_id"] == m["id"] if w["monitor_id"] else w["group_id"] == m["group_id"] if w["group_id"] else True


def times(w, tz, since, until):
    """(start, end) of every time this window is open between two moments, oldest first."""
    if not w["repeat"]:
        if w["ends"] > since and w["starts"] <= until:
            yield w["starts"], w["ends"]
        return
    first, step = dt.datetime.fromtimestamp(w["starts"], tz), 1 if w["repeat"] == "daily" else 7
    long = w["ends"] - w["starts"]
    begin = dt.datetime.fromtimestamp(max(since - long, w["starts"]), tz).date() - dt.timedelta(days=1)
    n = max((begin - first.date()).days // step, 0)
    while True:
        start = dt.datetime.combine(first.date() + dt.timedelta(days=n * step), first.time(), tz).timestamp()
        if start > until:
            return
        if start + long > since:
            yield start, start + long
        n += 1


def current(db, m, now):
    """The end of the maintenance this website or job is in at the moment, or None."""
    rows = db.all("SELECT * FROM maintenance WHERE starts <= ?", (now,))
    if not rows:
        return None
    tz = db.tz()
    return max((end for w in rows if covers(w, m) for start, end in times(w, tz, now, now) if start <= now < end), default=None)


def next_time(w, tz, now):
    """(start, end) of the running or next time, or None when it is over."""
    return next(times(w, tz, now, now + 8 * 86400 if w["repeat"] else max(w["starts"], now)), None)


def seconds(db, m, since, until):
    """Planned work between two moments, in seconds. Windows at the same time count once."""
    tz, total, reached = db.tz(), 0, since
    spans = sorted(t for w in db.all("SELECT * FROM maintenance WHERE starts < ?", (until,)) if covers(w, m) for t in times(w, tz, since, until))
    for start, end in spans:
        start, end = max(start, reached), min(end, until)
        if end > start:
            total, reached = total + end - start, end
    return total


def scope_name(db, w):
    """What a window is for, in words."""
    table, key = ("monitors", w["monitor_id"]) if w["monitor_id"] else ("groups", w["group_id"])
    row = db.one(f"SELECT name FROM {table} WHERE id=?", (key,)) if key else None
    return "Everything" if not key else row["name"] if w["monitor_id"] else f"Group {row['name']}"


def running(db, now, local):
    """[(what, until, note)] of the windows that are open now. `local`: how to write a time."""
    tz, out = db.tz(), []
    for w in db.all("SELECT * FROM maintenance WHERE starts <= ? ORDER BY id", (now,)):
        out += [(scope_name(db, w), local(end), w["note"]) for start, end in times(w, tz, now, now) if start <= now < end]
    return out
