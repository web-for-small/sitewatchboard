"""How long results are kept, and what is left of them later.

Every single check is stored first. Averages per hour and per day are written at the same time, so the single checks can
go after a while and the picture stays. At the end the days are put together into months, which are kept for good."""
import datetime as dt
import json
import time

from . import health, rules, usage

KEEP = {"keep_checks": (2, 400), "keep_hours": (2, 3650), "keep_days": (62, 3650)}       # allowed days
SUMS = "checks = checks + excluded.checks, failed = failed + excluded.failed, timed = timed + excluded.timed, ms_sum = ms_sum + excluded.ms_sum, ms_min = {t}, ms_max = {u}"
# min() and max() with two values are NULL as soon as one is NULL, hence coalesce
SUMS = SUMS.format(t="min(coalesce(ms_min, excluded.ms_min), coalesce(excluded.ms_min, ms_min))", u="max(coalesce(ms_max, excluded.ms_max), coalesce(excluded.ms_max, ms_max))")
FROM_CHECKS = "count(*), sum(NOT ok), count(CASE WHEN ok THEN ms END), total(CASE WHEN ok THEN ms END), min(CASE WHEN ok THEN ms END), max(CASE WHEN ok THEN ms END)"
VALUES = {code: m for code, m in rules.METRICS.items() if m.where == "site" and not code.endswith("_drop")}
# which values belong to which measurement; needed for old monthly averages, where the full record is gone
HIDES = {"tls": ["tls_days"], "domain": ["domain_days"], "speed": ["speed", "speed_desktop", "access", "access_desktop", "practice", "practice_desktop", "seo", "seo_desktop", "lcp", "cls", "tbt", "page_kb"], "homepage": ["ttfb"], "headers": ["headers"], "core": ["core_days"],
         "updates": ["update_days"], "php": ["php"], "plugins": ["plugins"], "users": ["new_users", "admins"], "cron": ["cron"], "mails": ["mails_failed"], "plugin_files": ["uploads_php"], "folder": ["folder_mb"], "database": ["db_mb", "autoload_kb"], "php_errors": ["php_fatals", "php_errors", "log_notes"],
         "5xx": ["http_5xx"], "traffic": ["requests", "traffic_mb", "http_4xx"], "logins": ["logins", "logins_ok", "signups", "signups_blocked"], "links": ["links_broken"]}


def add(con, monitor_id, day, now, ok, ms):
    """One more check for the averages of its hour and its day."""
    timed = ms if ok else None
    values = (1, int(not ok), int(timed is not None), timed or 0, timed, timed)
    con.execute(f"INSERT INTO hourly VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (monitor_id, hour) DO UPDATE SET {SUMS}", (monitor_id, int(now // 3600) * 3600, *values))
    con.execute(f"""INSERT INTO uptime (monitor_id, day, checks, failed, timed, ms_sum, ms_min, ms_max) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (monitor_id, day) DO UPDATE SET {SUMS}""", (monitor_id, day, *values))


def rebuild(db, con, monitor_id):
    """Averages from the single checks that are there: after an import, or after an update from an older version."""
    con.execute("DELETE FROM hourly WHERE monitor_id=?", (monitor_id,))
    con.execute(f"INSERT INTO hourly SELECT monitor_id, CAST(ts / 3600 AS INTEGER) * 3600 AS h, {FROM_CHECKS} FROM checks WHERE monitor_id=? GROUP BY h", (monitor_id,))
    days = {}
    for r in con.execute("SELECT * FROM hourly WHERE monitor_id=? AND timed > 0", (monitor_id,)):
        days.setdefault(db.day(r["hour"]), []).append(r)
    for day, rows in days.items():
        con.execute("UPDATE uptime SET timed=?, ms_sum=?, ms_min=?, ms_max=? WHERE monitor_id=? AND day=?",
                    (sum(r["timed"] for r in rows), sum(r["ms_sum"] for r in rows), min(r["ms_min"] for r in rows), max(r["ms_max"] for r in rows), monitor_id, day))


def fill(db):
    """Once, after the update that brought the averages."""
    if not db.get("averages_filled"):
        with db.write() as con:
            for row in con.execute("SELECT id FROM monitors").fetchall():
                rebuild(db, con, row["id"])
            db.set(averages_filled=1)


def numbers(record):
    """The measured values of one daily check, without texts and lists."""
    found = {code: m.read(record, {}) for code, m in VALUES.items()}
    return {code: v for code, v in found.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}


def _month(con, monitor_id, month):
    """Put all days of one month together and remove them."""
    span = (monitor_id, f"{month}-01", f"{month}-31")
    data = {}
    for r in con.execute("SELECT data FROM daily WHERE monitor_id=? AND day BETWEEN ? AND ?", span):
        for code, value in numbers(json.loads(r["data"])).items():
            total, count = data.get(code, (0, 0))
            data[code] = (total + value, count + 1)
    old = con.execute("SELECT data FROM monthly WHERE monitor_id=? AND month=?", (monitor_id, month)).fetchone()
    for code, (total, count) in (json.loads(old["data"]) if old else {}).items():
        more = data.get(code, (0, 0))
        data[code] = (more[0] + total, more[1] + count)
    con.execute(f"""INSERT INTO monthly SELECT ?, ?, total(up_s), total(down_s), coalesce(sum(checks), 0), coalesce(sum(failed), 0), coalesce(sum(timed), 0), total(ms_sum), min(ms_min), max(ms_max), ?
                    FROM uptime WHERE monitor_id=? AND day BETWEEN ? AND ?
                    ON CONFLICT (monitor_id, month) DO UPDATE SET up_s = up_s + excluded.up_s, down_s = down_s + excluded.down_s, data = excluded.data, {SUMS}""", (monitor_id, month, json.dumps(data), *span))
    con.execute("DELETE FROM uptime WHERE monitor_id=? AND day BETWEEN ? AND ?", span)
    con.execute("DELETE FROM daily WHERE monitor_id=? AND day BETWEEN ? AND ?", span)


def cleanup(db, now=None):
    """Remove what is older than the settings allow. Days only go as whole months, after their averages are stored."""
    now = now or time.time()
    keep = {key: db.get(key) for key in KEEP}
    with db.write() as con:
        con.execute("DELETE FROM checks WHERE ts < ?", (now - keep["keep_checks"] * 86400,))
        con.execute("DELETE FROM hourly WHERE hour < ?", (now - keep["keep_hours"] * 86400,))
        con.execute("DELETE FROM usage WHERE ts < ?", (now - usage.KEEP_S,))
        if not keep["keep_days"]:
            return                      # days are kept for good
        limit = dt.date.fromisoformat(db.day(now - keep["keep_days"] * 86400)).strftime("%Y-%m")       # this month is not over the limit completely
        for r in con.execute("SELECT DISTINCT monitor_id, substr(day, 1, 7) AS month FROM (SELECT monitor_id, day FROM uptime UNION SELECT monitor_id, day FROM daily) WHERE substr(day, 1, 7) < ?", (limit,)).fetchall():
            _month(con, r["monitor_id"], r["month"])
        con.execute("DELETE FROM maintenance WHERE repeat='' AND ends < ?", (now - keep["keep_days"] * 86400,))
        con.execute("DELETE FROM outages WHERE ended IS NOT NULL AND ended < ?", (now - keep["keep_days"] * 86400,))


# ---------- the data page ----------
VIEWS = {"checks": "Every check", "hours": "Per hour", "days": "Per day", "months": "Per month", "health": "Daily health check"}
STATS = "checks, failed, CASE WHEN timed THEN ms_sum / timed END AS mean, ms_min, ms_max"
HEADS = {"checks": ["Time", "Result", "Response (ms)", "Message"], "hours": ["Hour", "Checks", "Failed", "Average (ms)", "Fastest (ms)", "Slowest (ms)"]}
HEADS["days"] = ["Day", "Uptime (%)", "Down (minutes)", *HEADS["hours"][1:]]
HEADS["months"] = ["Month", *HEADS["days"][1:]]


class Table:
    """The stored results of one monitor, newest first."""

    def __init__(self, db, m, view, first=None, last=None, failed=False):
        self.db, self.m, self.view, self.tz = db, m, view, db.tz()
        self.off = health.skipped(db, m)
        midnight = lambda day: dt.datetime.combine(day, dt.time(), self.tz).timestamp()
        where, args = ["monitor_id = ?"], [m["id"]]
        by_time = view in ("checks", "hours")
        key = {"checks": "ts", "hours": "hour", "months": "month"}.get(view, "day")
        shape = (lambda d: midnight(d)) if by_time else (lambda d: d.isoformat()[:7 if view == "months" else 10])
        if first:
            where.append(f"{key} >= ?")
            args.append(shape(first))
        if last:
            where.append(f"{key} < ?" if by_time else f"{key} <= ?")
            args.append(midnight(last + dt.timedelta(days=1)) if by_time else shape(last))
        if failed and view != "health":
            where.append("NOT ok" if view == "checks" else "failed > 0")
        sources = {"checks": "SELECT * FROM checks", "hours": f"SELECT hour, monitor_id, {STATS} FROM hourly", "days": f"SELECT day, monitor_id, up_s, down_s, {STATS} FROM uptime", "health": "SELECT day, monitor_id, data, 0 AS averages FROM daily UNION ALL SELECT month, monitor_id, data, 1 FROM monthly WHERE data != '{}'",
                   "months": f"""SELECT month, monitor_id, up_s, down_s, {STATS} FROM (SELECT monitor_id, month, sum(up_s) AS up_s, sum(down_s) AS down_s, sum(checks) AS checks, sum(failed) AS failed, sum(timed) AS timed,
                                 sum(ms_sum) AS ms_sum, min(ms_min) AS ms_min, max(ms_max) AS ms_max FROM (SELECT monitor_id, month, up_s, down_s, checks, failed, timed, ms_sum, ms_min, ms_max FROM monthly
                                 UNION ALL SELECT monitor_id, substr(day, 1, 7), up_s, down_s, checks, failed, timed, ms_sum, ms_min, ms_max FROM uptime) GROUP BY monitor_id, month)"""}
        self.sql, self.args = f"SELECT * FROM ({sources[view]}) WHERE {' AND '.join(where)} ORDER BY {key} DESC", args

    def count(self):
        return self.db.one(f"SELECT count(*) FROM ({self.sql})", self.args)[0]

    def heads(self):
        return HEADS.get(self.view) or ["Day", *(f"{m.label} ({m.unit})" if m.unit else m.label for m in VALUES.values())]

    def rows(self, limit=-1, offset=0):
        """Lists of plain values. Reads them one by one, so a long table does not fill the memory."""
        number = lambda v: None if v is None else round(v, 1)
        local = lambda ts, form: dt.datetime.fromtimestamp(ts, self.tz).strftime(form)
        for r in self.db.each(f"{self.sql} LIMIT ? OFFSET ?", (*self.args, limit, offset)):
            if self.view == "health":
                if r["averages"]:
                    hidden = {code for key in self.off for code in HIDES.get(key, ())}
                    found = {code: round(total / count, 2) for code, (total, count) in json.loads(r["data"]).items() if code not in hidden}
                else:
                    found = numbers(health.strip(json.loads(r["data"]), self.off))
                yield [r["day"] + (" (average)" if r["averages"] else ""), *(found.get(code) for code in VALUES)]
                continue
            if self.view == "checks":
                yield [local(r["ts"], "%Y-%m-%d %H:%M:%S"), "OK" if r["ok"] else "Failed", number(r["ms"]), r["msg"]]
                continue
            stats = [r["checks"], r["failed"], number(r["mean"]), number(r["ms_min"]), number(r["ms_max"])]
            if self.view == "hours":
                yield [local(r["hour"], "%Y-%m-%d %H:%M"), *stats]
            else:
                total = r["up_s"] + r["down_s"]
                yield [r[self.view[:-1]], int(10000 * r["up_s"] / total) / 100 if total else None, number(r["down_s"] / 60), *stats]
