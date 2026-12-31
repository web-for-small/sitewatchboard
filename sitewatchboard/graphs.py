"""Graphs from the stored history: one measurement over a chosen time, one graph per website or one for all of them."""
import datetime as dt
import json
import math
import time

from markupsafe import Markup

from . import charts, health, history, rules

PERIODS = {"1": "Last 24 hours", "7": "Last 7 days", "30": "Last 30 days", "90": "Last 90 days", "365": "Last 12 months", "all": "Everything stored", "own": "Own dates"}
HOURS = {"1": 24, "7": 168}         # these times are drawn per hour, for what is checked all day
FINE = 14                           # own dates too, up to so many days
STEPS = {"hour": "One value per hour.", "day": "One value per day.", "week": "One value per week: the average of its days.", "month": "One value per month: the average of its days."}
OWN = {"uptime": ("Uptime", "%", "Availability"), "resp": ("Average response time", "ms", "Availability")}       # from the table of the checks
SITE = {code: m for code, m in history.VALUES.items() if code not in ("uptime_24h", "resp_24h", "outages_7d")}
ACCOUNT = {code: m for code, m in rules.METRICS.items() if m.where == "account"}
WIDE, NARROW = (520, 150), (330, 140)
TOGETHER = len(charts.SERIES)


def counted(code):
    """Things that happened on one day, so bars from zero. They are counted on the day after. The rest is a state: a line."""
    return code in SITE and " yesterday" in SITE[code].label


def label(code):
    return OWN[code][0] if code in OWN else {**SITE, **ACCOUNT}[code].label.replace(" yesterday", " per day")


def unit(code):
    return OWN[code][1] if code in OWN else {**SITE, **ACCOUNT}[code].unit


def choices(admin):
    """[(group, [(code, label)])] for the list of measurements."""
    out = {}
    for code, (_, _, group) in OWN.items():
        out.setdefault(group, []).append((code, label(code)))
    for code, m in {**SITE, **(ACCOUNT if admin else {})}.items():
        out.setdefault(m.group, []).append((code, label(code)))
    return list(out.items())


# ---------- reading ----------
def _site(db, m, code, first):
    """{day or month: (sum, number of values)}. Months are what is left of days that are no longer stored."""
    days, months = {}, {}
    if code in OWN:
        total, count = {"uptime": ("100 * up_s", "up_s + down_s"), "resp": ("ms_sum", "timed")}[code]
        for r in db.all(f"SELECT day, {total} AS total, {count} AS count FROM uptime WHERE monitor_id=? AND day >= ?", (m["id"], first)):
            days[r["day"]] = (r["total"], r["count"])
        for r in db.all(f"SELECT month, {total} AS total, {count} AS count FROM monthly WHERE monitor_id=? AND month >= ?", (m["id"], first[:7])):
            months[r["month"]] = (r["total"], r["count"])
    else:
        off = health.skipped(db, m)
        if any(code in history.HIDES.get(key, ()) for key in off):
            return {}, {}
        read = SITE[code].read
        for r in db.each("SELECT day, data FROM daily WHERE monitor_id=? AND day >= ?", (m["id"], first)):
            value = read(health.strip(json.loads(r["data"]), off), {})
            if isinstance(value, (int, float)):
                days[r["day"]] = (value, 1)
        for r in db.all("SELECT month, data FROM monthly WHERE monitor_id=? AND month >= ?", (m["id"], first[:7])):
            months[r["month"]] = json.loads(r["data"]).get(code, (0, 0))
    if counted(code):
        days = {(dt.date.fromisoformat(d) - dt.timedelta(days=1)).isoformat(): v for d, v in days.items()}
    return {d: v for d, v in days.items() if v[1]}, {k: v for k, v in months.items() if v[1]}


def _hours(db, m, code, first, last):
    """{start of the hour: (sum, number of values)}"""
    total, count = {"uptime": ("100.0 * (checks - failed)", "checks"), "resp": ("ms_sum", "timed")}[code]
    return {r["hour"]: (r["total"], r["count"]) for r in db.all(f"SELECT hour, {total} AS total, {count} AS count FROM hourly WHERE monitor_id=? AND hour BETWEEN ? AND ?", (m["id"], first, last)) if r["count"]}


def _account(db, c, code, first):
    days = {}
    for r in db.all("SELECT day, data FROM account_daily WHERE connection_id=? AND day >= ?", (c["id"], first)):
        value = json.loads(r["data"]).get(code)
        if isinstance(value, (int, float)):
            days[r["day"]] = (value, 1)
    return days, {}


def _add(into, key, value):
    before = into.get(key, (0, 0))
    into[key] = (before[0] + value[0], before[1] + value[1])


def _slots(step, first, last):
    """Every day, week (its Monday) or month between two days, also the ones without a value."""
    if step == "month":
        out, day = [], first.replace(day=1)
        while day <= last:
            out.append(day)
            day = (day + dt.timedelta(days=32)).replace(day=1)
        return out
    day, size = (first - dt.timedelta(days=first.weekday()), 7) if step == "week" else (first, 1)
    return [day + dt.timedelta(days=i) for i in range(0, (last - day).days + 1, size)]


def _start(step, day):
    return day.replace(day=1) if step == "month" else day - dt.timedelta(days=day.weekday()) if step == "week" else day


# ---------- numbers and drawing ----------
def show(value, unit="", sign=False):
    """12,345 or 34.3 or 0.009, with the unit."""
    size = abs(value)
    if unit == "%":
        value, size = int(round(value * 100, 6)) / 100, 0.1         # two digits, and 99.999% never becomes 100%
    digits = 0 if size >= 1000 or float(value).is_integer() else 1 if size >= 10 else 2 if size >= 0.1 else 3
    text = f"{value:{'+' if sign else ''},.{digits}f}"
    text = text.rstrip("0").rstrip(".") if digits else text
    return f"{text}{unit}" if unit == "%" else f"{text} {unit}".rstrip()


def room(values, top=None):
    """Lowest and highest value of the scale of a line. A size of 300 MB that grows by 2 MB must not look flat, so it does not start at zero.
    But it is never narrower than 2% of the value: a change of 0.1 MB must not look like a mountain."""
    low, high = min(values), max(values)
    gap = max((high - low) * 0.15, abs(high) * 0.01) or 1
    step = 10 ** math.floor(math.log10(gap))
    low, high = math.floor((low - gap) / step) * step, math.ceil((high + gap) / step) * step
    return max(low, 0) if min(values) >= 0 else low, min(high, top) if top else high


def _title(step, day, tz):
    if step == "hour":
        return f"{dt.datetime.fromtimestamp(day, tz):%a %-d %b, %H:%M}"
    return f"{day:%B %Y}" if step == "month" else f"week of {day:%-d %b %Y}" if step == "week" else f"{day:%a %-d %b %Y}"


def _marks(step, slots, tz, most=5):
    """The dates below a graph: the first, the last and some between them, with the same distance."""
    if step == "hour":
        form = "%H:%M" if len(slots) <= 24 else "%-d %b" if len(slots) > most * 24 else "%-d %b %H:%M"      # never the same text twice
        text = lambda ts: dt.datetime.fromtimestamp(ts, tz).strftime(form)
    else:
        text = lambda day: day.strftime("%b %Y" if step == "month" else "%-d %b")
    last = len(slots) - 1
    every = max(math.ceil(last / (most - 1)), 1)
    places = [0, *(i for i in range(every, last, every) if last - i >= every * 0.7), *([last] if last else [])]
    return [(i, text(slots[i])) for i in places]


def _scale(code, values):
    if counted(code):
        return 0, max(charts.nice_max(max(values) * 1.1), 2)
    return room(values, 100 if unit(code) == "%" or max(values) <= 100 and "score" in label(code) else None)


def _draw(code, step, slots, values, scale, tz):
    """The graph of one website. `scale` has all values it must have room for."""
    kind, (low, high) = unit(code), _scale(code, scale)
    points = [(i, values.get(day), f"{_title(step, day, tz)} · " + (show(values[day], kind) if day in values else "no value")) for i, day in enumerate(slots)]

    def draw(w, h):
        options = {"label": label(code), "xlabels": _marks(step, slots, tz, 5 if w > 400 else 3), "pad": (46, 8, 8, 16), "w": w, "h": h, "few": 1}
        return charts.bars([(v, tip) for _, v, tip in points], ymax=high, **options) if counted(code) else charts.line(points, ymin=low, ymax=high, dots=True, **options)
    return Markup(f'<div class="big-screen">{draw(*WIDE)}</div><div class="phone">{draw(*NARROW)}</div>')


def _draw_together(code, step, slots, graphs, scale, tz):
    kind, (low, high), titles = unit(code), _scale(code, scale), [_title(step, day, tz) for day in slots]
    series = [(g["name"], [g["values"].get(day) for day in slots]) for g in graphs]

    def draw(w, h, names):
        return charts.lines(series, titles, lambda v: show(v, kind), low, high, w=w, h=h, label=f"{label(code)}: {', '.join(g['name'] for g in graphs)}", xlabels=_marks(step, slots, tz, 7 if names else 3), names=names)
    return {"svg": Markup(f'<div class="big-screen">{draw(1100, 320, True)}</div><div class="phone">{draw(330, 240, False)}</div>'), "keys": [(colour, g["name"], g["text"]) for g, colour in zip(graphs, charts.SERIES, strict=False)]}


def _facts(code, step, values):
    """What a graph says, in words: the total of counted things, the last value and the change of the rest."""
    days, kind = sorted(values), unit(code)
    numbers = [values[d] for d in days]
    mean, most = sum(numbers) / len(numbers), max(numbers)
    facts = {"last": numbers[-1], "first": numbers[0], "mean": mean, "low": min(numbers), "high": most, "change": numbers[-1] - numbers[0]}
    if counted(code):
        text = f"{show(sum(numbers), kind)} in total, {show(mean, kind)} a day" if step == "day" else f"{show(mean, kind)} a day"
    elif code in OWN:
        text = f"{show(mean, kind)} on average"
    else:
        moved = f"{show(facts['change'], kind, True)} since {days[0]:%-d %b %Y}" if abs(facts["change"]) >= 0.005 else "no change"
        text = f"{show(numbers[-1], kind)} now" + (f", {moved}" if len(days) > 1 else "")
    return {**facts, "text": text}


def _days(db, code, things, first, last):
    """[(thing, {day: ...}, {first day of the month: ...})] between two days, each of them can be None."""
    read, out = _account if code in ACCOUNT else _site, []
    low, high = first or dt.date.min, last or dt.date.max
    for thing in things:
        days, months = read(db, thing, code, first.isoformat() if first else "")
        days, months = {dt.date.fromisoformat(d): v for d, v in days.items()}, {dt.date.fromisoformat(f"{x}-01"): v for x, v in months.items()}
        out.append((thing, {d: v for d, v in days.items() if low <= d <= high}, {d: v for d, v in months.items() if low.replace(day=1) <= d <= high}))
    return out


def _own_hours(db, code, things, first, last, stored):
    """Values per hour for own dates, or None when the time is too long or its hours are not stored any more."""
    known = [d for _, days, _ in stored for d in days]
    if code not in OWN or not known or any(months for _, _, months in stored) or (min(last, max(known)) - min(known)).days >= FINE:
        return None
    tz = db.tz()
    midnight = lambda day: int(dt.datetime.combine(day, dt.time(), tz).timestamp())
    found = [(thing, _hours(db, thing, code, midnight(min(known)), midnight(last + dt.timedelta(days=1)) - 1), {}) for thing in things]
    hours = [h for _, values, _ in found for h in values]
    return found if hours and dt.datetime.fromtimestamp(min(hours), tz).date() <= min(known) else None


def build(db, code, things, period, today, same=False, together=False, now=None, dates=(None, None)):
    """`things` are websites, or hosting accounts for the measurements of an account. together: all in one graph, eight at most.
    dates: the first and the last day for the period "own"; without one of them there is no limit on that side."""
    tz, step = db.tz(), None
    result = {"code": code, "label": label(code), "unit": unit(code), "counted": counted(code), "graphs": [], "together": [], "step": "day", "slots": [], "tz": tz}
    if period == "own":
        first, last = dates
        stored = _days(db, code, things, first, last)
        hours = _own_hours(db, code, things, first, min(last or today, today), stored)
        if hours:
            stored, step = hours, "hour"
    elif code in OWN and period in HOURS:
        end = int((now or time.time()) // 3600) * 3600
        stored, step = [(thing, _hours(db, thing, code, end - (HOURS[period] - 1) * 3600, end), {}) for thing in things], "hour"
    else:
        if counted(code):
            today -= dt.timedelta(days=1)       # today is counted tomorrow
        stored = _days(db, code, things, None if period == "all" else today - dt.timedelta(days=int(period) - 1), None)
    result["empty"] = [t["name"] for t, days, months in stored if not days and not months]
    every = [d for _, days, months in stored for d in (*days, *months)]
    if not every:
        return result
    begin, end = min(every), max(every)
    if not step:
        # as many points as there are; bars need more room than a line
        length, most = (end - begin).days, 190 if counted(code) and not together else 400
        step = "month" if any(months for _, _, months in stored) or length > 1100 else "week" if length > most else "day"
    slots = list(range(begin, end + 1, 3600)) if step == "hour" else _slots(step, begin, end)
    for thing, days, months in stored:
        sums = dict(months)
        for day, value in days.items():
            _add(sums, day if step == "hour" else _start(step, day), value)
        if sums:
            result["graphs"].append({"id": thing["id"], "name": thing["name"], "values": {d: total / count for d, (total, count) in sums.items()}})
    everything = [v for g in result["graphs"] for v in g["values"].values()]
    for g in result["graphs"]:
        g.update(_facts(code, step, g["values"]))
        if not together:
            g["svg"] = _draw(code, step, slots, g["values"], everything if same else g["values"].values(), tz)
    if together:
        result["together"] = [_draw_together(code, step, slots, result["graphs"][i:i + TOGETHER], everything, tz) for i in range(0, len(result["graphs"]), TOGETHER)]
    return {**result, "step": step, "slots": slots}


def table(result):
    """The numbers behind the graphs, for a CSV file: one row per day, one column per website."""
    form = "%Y-%m" if result["step"] == "month" else "%Y-%m-%d"
    written = lambda day: dt.datetime.fromtimestamp(day, result["tz"]).strftime("%Y-%m-%d %H:%M") if result["step"] == "hour" else day.strftime(form)
    yield [{"hour": "Hour", "day": "Day", "week": "Week from", "month": "Month"}[result["step"]], *(g["name"] for g in result["graphs"])]
    for day in result["slots"]:
        values = [g["values"].get(day) for g in result["graphs"]]
        yield [written(day), *(int(v) if v is not None and float(v).is_integer() else v and round(v, 3) for v in values)]
