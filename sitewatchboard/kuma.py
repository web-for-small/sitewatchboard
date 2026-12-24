"""Import websites, ports, jobs and history from an Uptime Kuma database (kuma.db, version 1 or 2)."""
import datetime as dt
import re
import sqlite3
import time

from . import forms
from . import history as results

PLAIN = {"uptime", "http", "https", "website", "status", "site"}      # says nothing without the folder name


def read(path):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    try:
        return con, [dict(r) for r in con.execute("SELECT * FROM monitor ORDER BY id")]
    except sqlite3.DatabaseError:
        con.close()
        raise forms.FormError("This is not an Uptime Kuma database.") from None


def place(m, monitors):
    """(group name, name): the outer folder becomes the group, an inner folder can give the name."""
    path, seen = [], set()
    parent = monitors.get(m.get("parent"))
    while parent and parent["id"] not in seen:
        seen.add(parent["id"])
        path.append(parent["name"])
        parent = monitors.get(parent.get("parent"))
    name = path[0] if len(path) > 1 and m["name"].strip().lower() in PLAIN else m["name"]
    return path[-1][:60] if path else None, name[:80]


def history(con, m, interval, push, tz):
    """(checks, uptime per day, outages) from the heartbeats."""
    checks, days, outages, run, last = [], {}, [], None, None

    def credit(start, end, ok):
        while start < end:
            local = dt.datetime.fromtimestamp(start, tz)
            stop = min(end, dt.datetime.combine(local.date() + dt.timedelta(days=1), dt.time(), tz).timestamp())
            days.setdefault(local.date().isoformat(), [0, 0, 0, 0])[0 if ok else 1] += stop - start
            start = stop
    for status, text, ping, msg in con.execute("SELECT status, time, ping, msg FROM heartbeat WHERE monitor_id=? ORDER BY time", (m["id"],)):
        if status not in (0, 1, 2):
            last = None                 # maintenance: neither up nor down
            continue
        ts, ok, msg = dt.datetime.fromisoformat(text).replace(tzinfo=dt.timezone.utc).timestamp(), status == 1, (msg or "")[:300]
        checks.append((ts, int(ok), ping if ok else None, msg))
        day = days.setdefault(dt.datetime.fromtimestamp(ts, tz).date().isoformat(), [0, 0, 0, 0])
        day[2] += 1
        day[3] += not ok
        if last:
            gap = ts - last[0]
            if push:
                good = min(gap, interval) if last[1] else 0
                credit(last[0], last[0] + good, True)
                credit(last[0] + good, ts, False)
            elif gap <= max(2 * interval + 60, 300):
                credit(last[0], ts, last[1])
        last = (ts, ok)
        if ok:
            if run and run[1]:
                outages.append((run[0], ts, run[2]))
            run = None
        else:
            run = run or [ts, False, msg]
            if status == 0:
                run[1], run[2] = True, msg or run[2]
    # Kuma 2 keeps single results for about a day and totals per day for a year. Its days follow UTC.
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='stat_daily'").fetchone():
        for start, up, down in con.execute("SELECT timestamp, up, down FROM stat_daily WHERE monitor_id=?", (m["id"],)):
            day, count = dt.datetime.fromtimestamp(start, dt.timezone.utc).date().isoformat(), up + down
            seconds, known = min(count * interval, 86400), days.get(day)
            if count and (not known or known[0] + known[1] < seconds):
                days[day] = [seconds * up / count, seconds * down / count, count, down]
    return checks, days, outages


def tidy(url):
    try:
        return forms.address(url or "")
    except forms.FormError:
        return None                     # forms.monitor explains it


def load(db, path, jobs=True):
    """Add everything that is not here yet. All or nothing. Returns (added, skipped, notes)."""
    source, rows = read(path)
    monitors, added, skipped, notes = {r["id"]: r for r in rows}, 0, 0, []
    recent, tz = time.time() - 14 * 86400, db.tz()
    try:
        with db.write() as con:
            for m in sorted(rows, key=lambda r: (place(r, monitors)[0] or "", r["id"])):
                kind = {"http": "site", "keyword": "site", "json-query": "site", "port": "port", "push": "push"}.get(m["type"])
                group, name = place(m, monitors)
                if m["type"] == "group" or (kind == "push" and not jobs):
                    continue
                if not kind or m.get("upside_down"):
                    notes.append(f"{name}: this kind of check ({m['type']}{', upside down' if m.get('upside_down') else ''}) does not exist here. Not imported.")
                    continue
                every = max(int(m["interval"] or 60), 60)
                data = {"name": name, "interval_s": every if kind == "push" else min(forms.INTERVALS, key=lambda i: abs(i - every))}
                if kind == "site":
                    if group:
                        forms.add_group(db, group, quiet=True)
                        data["group_id"] = con.execute("SELECT id FROM groups WHERE name=?", (group,)).fetchone()[0]
                    data.update(url=m["url"], keyword=(m.get("keyword") or "") if m["type"] == "keyword" else "", source="none")
                    twin = con.execute("SELECT 1 FROM monitors WHERE url=?", (tidy(m["url"]),)).fetchone()
                    if (m.get("method") or "GET") != "GET" or m.get("headers") or m.get("body") or m.get("basic_auth_user") or m.get("invert_keyword") or m["type"] == "json-query":
                        notes.append(f"{name}: has special request settings that were not imported. Please check it.")
                elif kind == "port":
                    data.update(host=m["hostname"], port=m["port"])
                    twin = con.execute("SELECT 1 FROM monitors WHERE kind='port' AND host=? AND port=?", (str(m["hostname"]).lower(), m["port"])).fetchone()
                else:
                    twin = con.execute("SELECT 1 FROM monitors WHERE token=?", (m["push_token"],)).fetchone()
                if twin:
                    skipped += 1
                    continue
                try:
                    values = forms.monitor(db, data, kind)
                except forms.FormError as e:
                    notes.append(f"{name}: {e} Not imported.")
                    continue
                values["state"] = "active" if m["active"] else "paused"
                if kind == "push" and re.match(r"^[A-Za-z0-9_-]{16,100}$", m["push_token"] or ""):
                    values["token"] = m["push_token"]
                new = forms.save_monitor(db, values)
                checks, days, outages = history(source, m, every, kind == "push", tz)
                con.executemany("INSERT INTO checks VALUES (?, ?, ?, ?, ?)", [(new, *c) for c in checks if c[0] >= recent])
                con.executemany("INSERT INTO uptime (monitor_id, day, up_s, down_s, checks, failed) VALUES (?, ?, ?, ?, ?, ?)", [(new, day, *v) for day, v in days.items()])
                results.rebuild(db, con, new)
                con.executemany("INSERT INTO outages (monitor_id, started, ended, reason) VALUES (?, ?, ?, ?)", [(new, *o) for o in outages])
                added += 1
    except sqlite3.OperationalError as e:
        raise forms.FormError(f"The Uptime Kuma database could not be read: {e}. Nothing was imported.") from None
    finally:
        source.close()
    return added, skipped, notes
