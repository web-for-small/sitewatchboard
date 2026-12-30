"""The monthly report of one website, for its owner: what happened, in words that need no explanation."""
import calendar
import datetime as dt
import json
import time

from . import health, maintenance, rules
from .engine import duration
from .health import get


def months(db, scope=""):
    """Months with stored days, newest first."""
    return [r[0] for r in db.all(f"SELECT DISTINCT substr(u.day, 1, 7) FROM uptime u JOIN monitors m ON m.id = u.monitor_id WHERE m.kind='site'{scope} ORDER BY 1 DESC LIMIT 36")]


def title(month):
    return dt.date.fromisoformat(f"{month}-01").strftime("%B %Y")


def percent(up, down):
    """Never rounded up to 100."""
    return int(10000 * up / (up + down)) / 100 if up + down else None


def _span(db, month):
    """The first moment of the month and of the next one."""
    first = dt.date.fromisoformat(f"{month}-01")
    after = first + dt.timedelta(days=calendar.monthrange(first.year, first.month)[1])
    return tuple(dt.datetime.combine(d, dt.time(), db.tz()).timestamp() for d in (first, after))


def _uptime(db, monitor_id, month):
    return db.one("SELECT total(up_s) AS up, total(down_s) AS down, coalesce(sum(checks), 0) AS checks, coalesce(sum(failed), 0) AS failed, total(ms_sum) AS ms, coalesce(sum(timed), 0) AS timed FROM uptime WHERE monitor_id=? AND substr(day, 1, 7)=?", (monitor_id, month))


def _updates(records):
    """[(day, text)]: what was updated, seen by comparing each day with the day before."""
    out, last = [], {}
    names = {"plugin": "plugins_to_update", "theme": "themes_to_update"}
    for day, record in records:
        wp = record.get("wp") or {}
        for key, label in (("version", "WordPress"), ("php", "PHP")):
            if wp.get(key) and last.get(key) and wp[key] != last[key]:
                out.append((day, f"{label} {last[key]} to {wp[key]}"))
            last[key] = wp.get(key) or last.get(key)
        for kind, key in names.items():
            if wp.get(key) is None:
                continue            # no data that day
            waiting = set(wp[key])
            out += [(day, f"{name} ({kind})") for name in sorted(last.get(key, set()) - waiting)]
            last[key] = waiting
    return out


def build(db, m, month):
    """Everything the page shows: headline numbers and sections of (label, value) rows."""
    start, finish = _span(db, month)
    end = min(finish, time.time())
    off, tz = health.skipped(db, m), db.tz()
    local = lambda ts, form="%-d %B, %H:%M": dt.datetime.fromtimestamp(ts, tz).strftime(form)
    nice = lambda day: dt.date.fromisoformat(day).strftime("%-d %B")
    seen = _uptime(db, m["id"], month)
    pct = percent(seen["up"], seen["down"])
    outages = db.all("SELECT * FROM outages WHERE monitor_id=? AND started < ? AND (ended IS NULL OR ended > ?) ORDER BY started", (m["id"], end, start))
    # the last day of the month before shows what was waiting when this month began
    rows = db.all("SELECT day, data FROM daily WHERE monitor_id=? AND day < ? AND day >= coalesce((SELECT max(day) FROM daily WHERE monitor_id=? AND day < ?), '') ORDER BY day", (m["id"], f"{month}-32", m["id"], f"{month}-01"))
    everything = [(r["day"], health.strip(json.loads(r["data"]), off)) for r in rows]
    records = [(d, r) for d, r in everything if d >= f"{month}-01"]
    last = records[-1][1] if records else {}
    values = lambda code: [v for _, r in records if (v := rules.METRICS[code].read(r, None)) is not None]
    out = {"title": title(month), "month": month, "partial": end < finish, "uptime": pct, "sections": [], "updates": None, "outages": [], "backups": None, "note": ""}

    rest = maintenance.seconds(db, m, start, end)
    rows = [("Checks", f"{seen['checks']:,}"), ("Average answer time", f"{seen['ms'] / seen['timed']:.0f} ms" if seen["timed"] else "-"), ("Outages", str(len(outages)) if outages else "none")]
    if outages:
        rows.append(("Longest outage", duration(max((o["ended"] or end) - o["started"] for o in outages))))
    # failures that never became an outage lower the percentage too, so they are named
    short = seen["down"] - sum(min(o["ended"] or end, end) - max(o["started"], start) for o in outages)
    if not outages and seen["failed"]:
        rows.append(("Short interruptions", f"{seen['failed']:,} failed check{'s' if seen['failed'] != 1 else ''}, too short to count as an outage"))
    elif outages and short >= 60:
        rows.append(("Short interruptions", f"{duration(short)} in all, too short to count as outages"))
    if rest:
        rows.append(("Planned work", f"{duration(rest)}, failures in that time are not counted"))
    out["sections"].append(("Availability", rows))
    out["outages"] = [(local(o["started"]), duration((o["ended"] or end) - o["started"]) + ("" if o["ended"] else ", still open"), o["reason"]) for o in outages[-15:]]

    if last.get("wp"):
        out["updates"] = [(nice(day), text) for day, text in _updates(everything) if day >= f"{month}-01"]
        waiting = len(last["wp"].get("plugins_to_update") or []) + len(last["wp"].get("themes_to_update") or []) + (1 if last["wp"].get("core_updates") else 0)
        out["sections"].append(("WordPress", [(k, v) for k, v in (("Version", last["wp"].get("version")), ("PHP", last["wp"].get("php")), ("Updates installed", str(len(out["updates"]))), ("Updates waiting now", str(waiting) if waiting else "none")) if v]))

    if m["backup_id"] and (job := db.one("SELECT * FROM monitors WHERE id=?", (m["backup_id"],))):
        good = db.all("SELECT day FROM uptime WHERE monitor_id=? AND substr(day, 1, 7)=? AND checks > failed ORDER BY day", (job["id"], month))
        since = db.day(min(max(start, job["created"]), end - 1))
        days = (dt.date.fromisoformat(db.day(end - 1)) - dt.date.fromisoformat(since)).days + 1
        out["sections"].append(("Backups", [("Days with a finished backup", f"{len(good)} of {max(days, len(good))}")] + ([("Last one", nice(good[-1]["day"]))] if good else [])))
        out["backups"] = f"{len(good)} / {max(days, len(good))}"

    rows = []
    if checked := [ok for _, r in records if (ok := get(r, "wp", "core_checksums_ok")) is not None]:
        rows.append(("WordPress files compared with the original", f"{len(checked)} times, " + ("no changes" if all(checked) else f"changes found {checked.count(False)} times")))
    if changed := [r for _, r in records if get(r, "wp", "plugins_changed") is not None]:
        bad = sorted({p for r in changed for p in r["wp"]["plugins_changed"]})
        rows.append(("Plugin files compared with the original", ", ".join(bad) + " changed" if bad else "no changes"))
    if tried := values("logins"):
        rows.append(("Login attempts", f"{sum(tried):,}"))
    if listed := [r for _, r in records if get(r, "blacklist", "listed") is not None]:
        rows.append(("Spam blacklists", "listed at times" if any(r["blacklist"]["listed"] for r in listed) else "not listed"))
    if rows:
        out["sections"].append(("Security", rows))

    rows = []
    for code, label in (("speed", "Speed"), ("access", "Easy to use for everyone (accessibility)"), ("practice", "Good technical practice"), ("seo", "Basics for search engines (SEO), not the place in Google")):
        parts = [f"{device} {found[-1]}" + (f" ({found[0]} at the first test of the month)" if found[0] != found[-1] else "")
                 for device, found in (("phone", values(code)), ("computer", values(f"{code}_desktop"))) if found]
        if parts:
            rows.append((label, ", ".join(parts)))
    if rows:
        out["sections"].append(("Google scores for the homepage, 0 to 100", rows))

    rows = []
    for code, label, form in (("lcp", "Main content visible on a phone", lambda v: f"after {v / 1000:.1f} s on average, good is up to 2.5 s"), ("cls", "Layout jumps on a phone", lambda v: f"{v:.2f} on average, good is up to 0.1"),
                              ("tbt", "Phone does not react while loading", lambda v: f"{v:.0f} ms on average, good is up to 200 ms")):
        if found := values(code):
            rows.append((label, form(sum(found) / len(found))))
    if visits := values("requests"):
        rows.append(("Requests to the server", f"{sum(visits):,}"))
    if rows:
        out["sections"].append(("Speed and traffic", rows))

    rows = []
    if last.get("links"):
        rows.append(("Links on the website", f"{last['links']['links']:,} checked, {last['links']['broken'] or 'none'} broken"))
    if last.get("form"):
        rows.append(("Contact form", last["form"]["problem"] or "is on its page"))
    if test := last.get("mail_test"):
        rows.append(("Test email", {"inbox": "arrived", "spam": "arrived in the spam folder", "lost": "did not arrive", "not sent": "could not be sent"}[test["state"]] + f" ({local(test['at'], '%-d %B')})"))
    for key, label in (("tls_days", "SSL certificate valid for"), ("domain_days", "Domain name paid for")):
        if last.get(key) is not None:
            rows.append((label, f"{last[key]} more days"))
    if rows:
        out["sections"].append(("Links, forms and renewals", rows))
    note = db.one("SELECT data FROM results WHERE monitor_id=? AND kind=?", (m["id"], f"note:{month}"))
    out["note"] = json.loads(note["data"]) if note else ""
    return out


def overview(db, month, scope=""):
    """The list of reports in the groups of the dashboard: [{"name", "key", "rows": [(website, uptime, outages)]}]."""
    start, end = _span(db, month)
    rows, out = [], []
    for m in db.all(f"SELECT * FROM monitors m WHERE kind='site' AND state != 'archived'{scope} ORDER BY name NOT LIKE '★%', name COLLATE NOCASE"):
        seen = _uptime(db, m["id"], month)
        if seen["checks"] or seen["up"] or seen["down"]:
            rows.append((m, percent(seen["up"], seen["down"]), db.one("SELECT count(*) FROM outages WHERE monitor_id=? AND started < ? AND (ended IS NULL OR ended > ?)", (m["id"], end, start))[0]))
    for g in [*db.all("SELECT * FROM groups ORDER BY position, id"), None]:
        if members := [r for r in rows if r[0]["group_id"] == (g["id"] if g else None)]:
            out.append({"name": g["name"] if g else "Other websites" if out else "Websites", "key": f"r{g['id'] if g else 0}", "rows": members})
    return out
