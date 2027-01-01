"""The part that works in the background: uptime checks, daily checks, reports from jobs, alerts."""
import contextlib
import datetime as dt
import json
import os
import secrets
import shutil
import subprocess
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

from . import acks, health, history, links, mailbox, maintenance, net, notify, rules
from .usage import WINDOW_S, Usage

RETRY_S = 30                    # after a failed check, and until the website or server works again, it is checked this often
PRIORITY = {"critical": 5, "warning": 4, "info": 2}
PAGES_S = 900                   # important pages of a website are opened this often
FILES_S, FILES_AGAIN_S = 900, 300       # its style and script files, and again after this time when one is missing
FILES_FAILS = 2                 # so many times in a row before this is an alert
MAIL_WAIT = 3600                # a test email that is not there after this time is lost


def duration(seconds):
    seconds = max(int(seconds), 0)
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min"
    if seconds < 86400:
        return f"{seconds // 3600} h {seconds % 3600 // 60} min"
    return f"{seconds // 86400} d {seconds % 86400 // 3600} h"


def disk_state(folder):
    """(state, percent used). Small free space matters, not the percentage alone: 5% of a big disk is plenty."""
    disk = shutil.disk_usage(folder)
    used, free = 100 * disk.used / disk.total, disk.total - disk.used
    return "bad" if used >= 90 and free < 2e9 else "warn" if used >= 80 and free < 5e9 else "ok", used


def check_site(url, keyword="", timeout=20):
    """(ok, milliseconds, message)"""
    try:
        r = net.fetch(url, timeout=timeout)
    except net.NetError as e:
        return False, None, str(e)
    if r.status >= 400:
        return False, r.total_ms, f"HTTP {r.status}"
    if keyword and keyword.casefold() not in r.text().casefold():
        return False, r.total_ms, f'The page does not contain "{keyword[:80]}"'
    return True, r.total_ms, f"HTTP {r.status}"


def check_port(host, port, timeout=10):
    started = time.monotonic()
    try:
        net.connect(host, port, timeout).close()
    except net.NetError as e:
        return False, None, str(e)
    return True, (time.monotonic() - started) * 1000, "Port is open"


class Room:
    """Lets only a few checks work at the same moment, so they do not slow each other down and measure wrong times.
    One that takes longer than a second is only waiting for an answer: it does not count any more."""

    def __init__(self, size, slow=1.0):
        self.size, self.slow, self.began, self.change = size, slow, {}, threading.Condition()

    def __enter__(self):
        with self.change:
            while True:
                now = time.monotonic()
                fresh = [self.slow - (now - t) for t in self.began.values() if now - t < self.slow]
                if len(fresh) < self.size:
                    break
                self.change.wait(min(fresh))
            self.began[threading.get_ident()] = now

    def __exit__(self, *_):
        with self.change:
            del self.began[threading.get_ident()]
            self.change.notify()


class Engine:
    def __init__(self, db, data_dir):
        self.db, self.data_dir = db, data_dir
        self.ssh = health.SSH(os.path.join(data_dir, "ssh"))
        # A website that hangs keeps its thread for 20 seconds. So there are many threads (made when needed), and what does
        # not work already waits in a queue of its own: a hosting server with 100 dead websites must not hold up the others.
        self.checks, self.again = ThreadPoolExecutor(64, "check"), ThreadPoolExecutor(64, "again")
        self.rooms = {self.checks: Room(10), self.again: Room(10)}
        self.slow = ThreadPoolExecutor(3, "daily")
        self.walker = ThreadPoolExecutor(1, "links")        # one website at a time
        self.parts = ThreadPoolExecutor(4, "files")
        # limited users have their own pool, so their addresses cannot hold up the administrators
        self.senders = {"admin": ThreadPoolExecutor(4, "send"), "user": ThreadPoolExecutor(8, "send-user")}
        self.running, self.running_daily, self.sending, self.hold = set(), set(), set(), {}
        self.forced, self.next_pages, self.next_files = set(), {}, {}
        self.guard = threading.Lock()
        self.offline = False
        self.last_tick = 0.0
        self.broken = {}                # {part of the regular work: failing since}
        self.last_watchdog = self.last_cleanup = self.last_mailbox = 0.0
        self._online, self._asking = (0.0, True), threading.Lock()
        self.usage = Usage()
        self.started = self.last_usage = time.time()
        self.watchdog = None            # (when, error) of the last call to the outside watchdog
        self.stopping = threading.Event()

    # ---------- threads ----------
    def start(self):
        history.fill(self.db)
        self.refresh_alerts()           # the built-in alerts may be different in this version
        threading.Thread(target=self._loop, args=(self.tick, 1), daemon=True, name="tick").start()
        threading.Thread(target=self._loop, args=(self.send_due, 2), daemon=True, name="notify").start()

    def stop(self):
        self.stopping.set()
        self.checks.shutdown(wait=False, cancel_futures=True)
        self.again.shutdown(wait=False, cancel_futures=True)
        self.slow.shutdown(wait=False, cancel_futures=True)
        self.walker.shutdown(wait=False, cancel_futures=True)
        self.parts.shutdown(wait=False, cancel_futures=True)
        for pool in self.senders.values():
            pool.shutdown(wait=False, cancel_futures=True)

    def _loop(self, work, pause):
        while not self.stopping.wait(pause):
            try:
                work()
            except Exception:
                traceback.print_exc()

    def _submit(self, pool, busy, key, work, *args):
        with self.guard:
            if key in busy:
                return False
            busy.add(key)

        def job():
            try:
                with self.rooms.get(pool) or contextlib.nullcontext():
                    work(*args)
            except Exception:
                traceback.print_exc()
                self.hold[key] = time.time() + 600
            finally:
                with self.guard:
                    busy.discard(key)
        try:
            pool.submit(job)
        except RuntimeError:        # shutting down
            with self.guard:
                busy.discard(key)
        return True

    def send_due(self):
        """One job per person: a slow address only holds up the messages of the person who chose it."""
        for r in self.db.all("SELECT DISTINCT u.id, u.role FROM outbox o JOIN channels c ON c.id = o.channel_id JOIN users u ON u.id = c.user_id WHERE o.next_try <= ?", (time.time(),)):
            self._submit(self.senders[r["role"]], self.sending, r["id"], notify.deliver, self.db, None, r["id"])

    def tick(self, now=None):
        now = now or time.time()
        for name, work in (("server figures", self._usage), ("checks", self._checks), ("overdue reports", self._overdue_reports), ("reminders", self._reminders), ("daily check", self._daily),
                           ("links", self._links), ("test emails", self._mail_tests), ("monthly reports", self._month_end), ("cleanup", self._cleanup), ("watchdog", self._watchdog)):
            try:
                work(now)
                self.broken.pop(name, None)
            except Exception:           # one broken part must not stop the others
                if name not in self.broken:
                    traceback.print_exc()
                self.broken.setdefault(name, time.time())
        self.last_tick = time.time()

    def _checks(self, now):
        for m in self.db.all("SELECT * FROM monitors WHERE state='active' AND kind IN ('site', 'port')"):
            failing = m["status"] in ("pending", "down")
            wait = min(RETRY_S, m["interval_s"]) if failing else m["interval_s"]
            if now >= (m["last_check"] or 0) + wait and now >= self.hold.get(("up", m["id"]), 0):
                self._submit(self.again if failing else self.checks, self.running, ("up", m["id"]), self.run_check, m["id"])
            if m["pages"] != "[]" and m["status"] == "up" and now >= self.next_pages.get(m["id"], 0):
                self.next_pages[m["id"]] = now + PAGES_S
                self._submit(self.again, self.running, ("pages", m["id"]), self.run_pages, m["id"])
            if m["kind"] == "site" and m["status"] == "up" and now >= max(self.next_files.get(m["id"], 0), self.hold.get(("files", m["id"]), 0)) and "page_files" not in health.skipped(self.db, m):
                self.next_files[m["id"]] = now + FILES_S
                self._submit(self.parts, self.running, ("files", m["id"]), self.run_files, m["id"])

    def _usage(self, now):
        self.usage.sample()
        if now - self.last_usage >= WINDOW_S:
            self.last_usage = now
            seen = self.usage.now()
            self.db.run("INSERT OR REPLACE INTO usage VALUES (?, ?, ?, ?, ?, ?, ?)", (int(now), *(seen.get(k) for k in ("cpu", "own_cpu", "memory", "own_memory")), disk_state(self.data_dir)[1], self.db.size()))

    def _watchdog(self, now):
        url = self.db.get("watchdog_url")
        if url and now - self.last_watchdog >= 300:
            self.last_watchdog = now
            self._submit(self.checks, self.running, ("watchdog",), self.ping_watchdog, url)

    def _cleanup(self, now):
        if now - self.last_cleanup >= 6 * 3600:
            self.last_cleanup = now
            history.cleanup(self.db, now)

    def failing(self):
        """Parts of the regular work that have not worked for two minutes."""
        return [name for name, since in list(self.broken.items()) if time.time() - since > 120]

    def healthy(self):
        return time.time() - self.last_tick < 60 and not self.failing()

    def online(self):
        with self._asking:              # one thread asks, the others wait for its answer
            when, answer = self._online
            if time.time() - when > 15:
                answer = net.online()
                self._online = (time.time(), answer)
        self.offline = not answer
        return answer

    def ping_watchdog(self, url):
        state, full = disk_state(self.data_dir)
        trouble = [f"Disk is {full:.0f}% full"] * (state == "bad") + [f"Not working: {name}" for name in self.failing()]
        try:
            if trouble:
                net.fetch(url.rstrip("/") + "/fail", "POST", data=", ".join(trouble).encode(), timeout=15)
            else:
                net.fetch(url, timeout=15)
            self.watchdog = (time.time(), "")
        except net.NetError as e:
            self.watchdog = (time.time(), str(e))
            print(f"Watchdog address did not answer: {e}", flush=True)

    # ---------- uptime ----------
    def run_check(self, monitor_id):
        m = self.db.one("SELECT * FROM monitors WHERE id=? AND state='active'", (monitor_id,))
        if not m:
            return
        ok, ms, msg = check_site(m["url"], m["keyword"]) if m["kind"] == "site" else check_port(m["host"], m["port"])
        if not ok and not self.online():
            self.hold[("up", monitor_id)] = time.time() + RETRY_S       # our own connection is down: nobody's fault
            return
        if ok:
            self.offline = False
        self.record(m, ok, ms, msg)

    def _credit(self, con, monitor_id, start, end, ok):
        """Add the time between two checks to the uptime of the day (or days) it belongs to."""
        tz = self.db.tz()
        while start < end:
            local = dt.datetime.fromtimestamp(start, tz)
            midnight = dt.datetime.combine(local.date() + dt.timedelta(days=1), dt.time(), tz).timestamp()
            stop = min(end, midnight)
            con.execute(f"""INSERT INTO uptime (monitor_id, day, {'up_s' if ok else 'down_s'}) VALUES (?, ?, ?) ON CONFLICT (monitor_id, day)
                            DO UPDATE SET {'up_s = up_s' if ok else 'down_s = down_s'} + ?""", (monitor_id, local.date().isoformat(), stop - start, stop - start))
            start = stop

    def record(self, seen, ok, ms, msg, now=None, instant=False, details=None):
        """Store one result. `seen` is the monitor as it was when the check started."""
        now = now or time.time()
        with self.db.write() as con:
            m = con.execute("SELECT * FROM monitors WHERE id=? AND state='active'", (seen["id"],)).fetchone()
            if not m or any(m[k] != seen[k] for k in ("url", "host", "port", "keyword", "since")):
                return          # paused or edited while the check was running
            if not ok and maintenance.current(self.db, m, now):
                # planned work: neither up nor down, so nothing is counted and nobody is told
                con.execute("UPDATE monitors SET last_check=?, last_ok=NULL, last_ms=NULL, last_msg=?, status=CASE status WHEN 'pending' THEN 'up' ELSE status END, fails=0, first_fail=CASE status WHEN 'down' THEN first_fail END WHERE id=?",
                            (now, f"Maintenance: {msg}"[:300], m["id"]))
                return
            if m["last_check"] and m["last_ok"] is not None and now > m["last_check"]:
                gap = now - m["last_check"]
                if m["kind"] == "push":
                    good = min(gap, m["interval_s"]) if m["last_ok"] else 0
                    self._credit(con, m["id"], m["last_check"], m["last_check"] + good, True)
                    self._credit(con, m["id"], m["last_check"] + good, now, False)
                elif gap <= max(2 * m["interval_s"] + 60, 300):         # longer gaps: this app was off, nobody knows
                    self._credit(con, m["id"], m["last_check"], now, bool(m["last_ok"]))
            history.add(con, m["id"], self.db.day(now), now, ok, ms)
            con.execute("INSERT INTO checks VALUES (?, ?, ?, ?, ?)", (m["id"], now, int(ok), ms, msg[:300]))
            con.execute("UPDATE monitors SET last_check=?, last_ok=?, last_ms=?, last_msg=? WHERE id=?", (now, int(ok), ms, msg[:300], m["id"]))
            if details is not None:
                con.execute("UPDATE monitors SET details=? WHERE id=?", (json.dumps(details), m["id"]))
            if ok:
                if m["status"] == "down":
                    self._end_outage(con, m, now)
                con.execute("UPDATE monitors SET status='up', fails=0, first_fail=NULL, last_alert=NULL WHERE id=?", (m["id"],))
                acks.keep(con, f"m{m['id']}", (), ("down",))
            else:
                self._failed(con, m, msg, now, instant)

    def _failed(self, con, m, msg, now, instant):
        first, fails = m["first_fail"] or now, m["fails"] + 1
        if m["status"] == "down":
            con.execute("UPDATE monitors SET fails=? WHERE id=?", (fails, m["id"]))
        elif instant or fails >= self.db.get("fails_to_alert"):
            con.execute("UPDATE monitors SET status='down', fails=?, first_fail=?, last_alert=? WHERE id=?", (fails, first, now, m["id"]))
            con.execute("INSERT INTO outages (monitor_id, started, reason) VALUES (?, ?, ?)", (m["id"], first, msg[:300]))
            self.alert(con, "down", m, f"DOWN: {m['name']}", msg + (f"\n{m['url']}" if m["url"] else ""), 5)
        else:
            con.execute("UPDATE monitors SET status='pending', fails=?, first_fail=? WHERE id=?", (fails, first, m["id"]))

    def _end_outage(self, con, m, now, note=""):
        row = con.execute("SELECT id, started FROM outages WHERE monitor_id=? AND ended IS NULL", (m["id"],)).fetchone()
        con.execute("UPDATE outages SET ended=?, note=? WHERE monitor_id=? AND ended IS NULL", (now, note, m["id"]))
        if not note:
            self.alert(con, "up", m, f"UP: {m['name']}", f"Working again after {duration(now - row['started']) if row else 'an outage'}", 4)

    def set_state(self, monitor_id, state):
        """Pause, resume, archive or restore."""
        now = time.time()
        with self.db.write() as con:
            m = con.execute("SELECT * FROM monitors WHERE id=?", (monitor_id,)).fetchone()
            if not m or m["state"] == state:
                return
            if state != "active":
                self._end_outage(con, m, now, "paused" if state == "paused" else "archived")
            con.execute("""UPDATE monitors SET state=?, since=?, status='new', fails=0, first_fail=NULL, last_alert=NULL, last_check=NULL,
                           last_ok=NULL, last_ms=NULL, last_msg='' WHERE id=?""", (state, now, monitor_id))
            acks.keep(con, f"m{monitor_id}", (), ("down",))
        self.hold.pop(("up", monitor_id), None)

    # ---------- reports from jobs ----------
    def report(self, token, ok, msg, ms=None, details=None):
        m = self.db.one("SELECT * FROM monitors WHERE kind='push' AND token=? AND state != 'archived'", (token,))
        if not m:
            return False
        if m["state"] == "active":
            self.record(m, ok, ms, msg or ("OK" if ok else "The job reported a failure"), instant=True, details=details)
        return True

    def _overdue_reports(self, now):
        for m in self.db.all("SELECT * FROM monitors WHERE state='active' AND kind='push' AND status != 'down'"):
            if now - max(m["last_check"] or 0, m["since"]) > m["interval_s"] and not maintenance.current(self.db, m, now):
                with self.db.write() as con:
                    fresh = con.execute("SELECT * FROM monitors WHERE id=? AND state='active' AND status != 'down'", (m["id"],)).fetchone()
                    if fresh and fresh["last_check"] == m["last_check"] and fresh["since"] == m["since"]:
                        msg = f"No report for more than {duration(m['interval_s'])}"
                        con.execute("UPDATE monitors SET last_msg=? WHERE id=?", (msg, m["id"]))
                        self._failed(con, fresh, msg, now, True)

    # ---------- alerts ----------
    def alert(self, con, event, m, title, body, priority, code=None):
        """A message about something that does not work, or works again."""
        rule = rules.live_rule(rules.load(self.db), m, code)
        if rule:
            notify.queue(con, m["id"], [(rule.code, rule.severity)], lambda _: self.message(event, m, title, body, min(priority, PRIORITY[rule.severity]), rule.severity))

    def message(self, event, m, title, body, priority, severity):
        base = (self.db.get("public_url") or "").rstrip("/")
        return {"event": event, "severity": severity, "title": title, "body": body, "priority": priority, "monitor": m["name"], "url": m["url"] or "",
                           "link": (f"{base}/monitors/{m['id']}" if m["id"] else f"{base}/hosting") if base else "", "time": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}

    def _tell(self, con, m, rule_list, before, found, seen, scheduled):
        """Messages after a daily check. New alerts always; known ones once a day until acknowledged, except mere information."""
        known, by_code = {p[0] for p in before}, {r.code: r for r in rule_list}
        items = [(p[0], p[2], p[1]) for p in found if p[0] not in known or (p[2] != "info" and f"alert:{p[0]}" not in seen)]

        def news(chosen):
            if not scheduled and all(code in known for code, *_ in chosen):
                return None
            worst = chosen[0][1]            # the list is sorted
            return self.message("health", m, f"{worst.upper()}: {m['name']}", "\n".join(f"- {text}" for _, _, text in chosen), PRIORITY[worst], worst)
        notify.queue(con, m["id"], items, news)
        open_now = {by_code[p[0]].family for p in found}
        solved = [(p[0], p[2], by_code[p[0]].name) for p in before if p[0] in by_code and p[2] != "info" and not by_code[p[0]].once and by_code[p[0]].family not in open_now]
        notify.queue(con, m["id"], solved, lambda chosen: self.message("solved", m, f"SOLVED: {m['name']}", "\n".join(f"- {name}" for _, _, name in chosen), 3, chosen[0][1]))

    def refresh_alerts(self):
        """Compare the last results with the alerts as they are now. Sends nothing."""
        now = time.time()
        with self.db.write() as con:
            rule_list = rules.load(self.db)
            for m in con.execute("SELECT * FROM monitors WHERE kind='site'").fetchall():
                last = [health.strip(json.loads(r["data"]), health.skipped(self.db, m)) for r in con.execute("SELECT data FROM daily WHERE monitor_id=? ORDER BY day DESC LIMIT 2", (m["id"],))]
                found = rules.evaluate(rule_list, m, *(last + [None, None])[:2], json.loads(m["problems"]), now)
                con.execute("UPDATE monitors SET problems=? WHERE id=?", (json.dumps(found), m["id"]))
            for c in con.execute("SELECT * FROM connections WHERE last_data IS NOT NULL").fetchall():
                found = rules.evaluate(rule_list, None, json.loads(c["last_data"]), None, json.loads(c["problems"]), now)
                con.execute("UPDATE connections SET problems=? WHERE id=?", (json.dumps(found), c["id"]))

    def _reminders(self, now):
        hours = self.db.get("reminder_hours")
        if not hours:
            return
        for m in self.db.all("SELECT * FROM monitors WHERE state='active' AND status='down' AND last_alert IS NOT NULL"):
            if "down" in acks.active(m, now) or maintenance.current(self.db, m, now):
                continue
            every = max(hours, 24) if m["kind"] == "push" else hours
            if now - m["last_alert"] >= every * 3600:
                with self.db.write() as con:
                    self.alert(con, "down", m, f"STILL DOWN: {m['name']}", f"Down for {duration(now - (m['first_fail'] or now))}. {m['last_msg']}", 4)
                    con.execute("UPDATE monitors SET last_alert=? WHERE id=?", (now, m["id"]))

    # ---------- daily check ----------
    def _daily(self, now):
        local = dt.datetime.fromtimestamp(now, self.db.tz())
        today, after = local.date().isoformat(), local.strftime("%H:%M") >= self.db.get("daily_time")
        rows = self.db.all("""SELECT m.id, m.group_id, (SELECT max(day) FROM daily d WHERE d.monitor_id = m.id) AS last FROM monitors m
                              WHERE m.state='active' AND m.kind='site' ORDER BY m.id""")
        for row in rows:
            key, forced = ("daily", row["id"]), row["id"] in self.forced
            if forced or (now >= self.hold.get(key, 0) and (row["last"] is None or (after and row["last"] < today)) and not maintenance.current(self.db, row, now)):
                if self._submit(self.slow, self.running_daily, key, self.run_daily, row["id"], not forced):
                    self.forced.discard(row["id"])
        for c in self.db.all("SELECT * FROM connections WHERE token IS NULL OR report IS NOT NULL"):
            key = ("host", c["id"])
            if now >= self.hold.get(key, 0) and (c["last_day"] is None or (after and c["last_day"] < today)):
                self._submit(self.slow, self.running_daily, key, self.run_account, c["id"])

    def check_now(self, monitor_id):
        self.hold.pop(("up", monitor_id), None)
        self.next_pages.pop(monitor_id, None)
        self.next_files.pop(monitor_id, None)
        m = self.db.one("SELECT kind FROM monitors WHERE id=? AND state='active'", (monitor_id,))
        if m and m["kind"] != "push":
            self._submit(self.checks, self.running, ("up", monitor_id), self.run_check, monitor_id)
        if m and m["kind"] == "site":
            self.forced.add(monitor_id)

    def busy(self, monitor_id):
        return monitor_id in self.forced or ("daily", monitor_id) in self.running_daily

    def last_24h(self, monitor_id, now=None):
        """(uptime %, average ms) of the last 24 hours, weighted by time."""
        now = now or time.time()
        rows = self.db.all("SELECT ts, ok, ms FROM checks WHERE monitor_id=? AND ts >= ? ORDER BY ts", (monitor_id, now - 86400))
        up = down = 0.0
        for a, b in zip(rows, rows[1:]):
            gap = b["ts"] - a["ts"]
            if gap <= 7500:             # two checks at the longest interval; more means this app was off
                up, down = (up + gap, down) if a["ok"] else (up, down + gap)
        times = [r["ms"] for r in rows if r["ok"] and r["ms"] is not None]
        total = up + down
        return (int(10000 * up / total) / 100 if total else None), (round(sum(times) / len(times)) if times else None)

    def run_daily(self, monitor_id, scheduled=True):
        m = self.db.one("SELECT * FROM monitors WHERE id=? AND state='active'", (monitor_id,))
        if not m:
            return
        if not self.online():
            self.hold[("daily", monitor_id)] = time.time() + 600
            return
        connection = self.db.one("SELECT * FROM connections WHERE id=?", (m["connection_id"],)) if m["connection_id"] else None
        today = self.db.day()
        yesterday = dt.date.fromisoformat(today) - dt.timedelta(days=1)
        record = health.collect(m, psi_key=self.db.get("psi_key"), ssh=self.ssh, connection=connection, yesterday=yesterday, off=health.skipped(self.db, m),
                                reports=self.db.all("SELECT * FROM connections WHERE token IS NOT NULL AND report IS NOT NULL") if m["source"] == "plugin" else ())
        record["checked"] = time.time()
        off = health.skipped(self.db, m)
        if m["contact_page"] and "form" not in off:
            record["form"] = health.contact_form(m["contact_page"])
        record = health.strip({**record, **self.stored(monitor_id)}, off)
        record["uptime_24h"], record["resp_24h"] = self.last_24h(monitor_id)
        older = [json.loads(r["data"]) for r in self.db.all("SELECT data FROM daily WHERE monitor_id=? AND day<? ORDER BY day DESC LIMIT 60", (monitor_id, today))]
        health.add_waiting(record, older)
        record["outages_7d"] = self.db.one("SELECT count(*) FROM outages WHERE monitor_id=? AND started >= ?", (monitor_id, time.time() - 7 * 86400))[0]
        with self.db.write() as con:
            fresh = con.execute("SELECT * FROM monitors WHERE id=? AND state='active'", (monitor_id,)).fetchone()
            if not fresh or fresh["url"] != m["url"]:
                return
            self._judge(con, fresh, today, record, older[0] if older else None, scheduled)

    def _judge(self, con, m, day, record, older, scheduled):
        """Store the record of a day, compare it with the alerts and tell what is new."""
        before, rule_list = json.loads(m["problems"]), rules.load(self.db)
        found = rules.evaluate(rule_list, m, record, health.strip(older, health.skipped(self.db, m)) if older else None, before, time.time())
        con.execute("INSERT INTO daily VALUES (?, ?, ?) ON CONFLICT (monitor_id, day) DO UPDATE SET data=excluded.data", (m["id"], day, json.dumps(record)))
        con.execute("UPDATE monitors SET problems=? WHERE id=?", (json.dumps(found), m["id"]))
        acks.keep(con, f"m{m['id']}", {f"alert:{p[0]}" for p in found}, ("alert",))
        if not maintenance.current(self.db, m, time.time()):
            self._tell(con, m, rule_list, before, found, acks.active(m), scheduled)

    def run_account(self, connection_id, tell=True):
        c = self.db.one("SELECT * FROM connections WHERE id=?", (connection_id,))
        if not c:
            return None
        data = health.reported_account(c) if c["token"] else self.ssh.account(c)
        if data is None:
            return None
        with self.db.write() as con:
            c = con.execute("SELECT * FROM connections WHERE id=?", (connection_id,)).fetchone()
            if not c:
                return None
            before, rule_list = json.loads(c["problems"]), rules.load(self.db)
            found = rules.evaluate(rule_list, None, data, None, before, time.time())
            con.execute("UPDATE connections SET last_day=?, last_data=?, problems=? WHERE id=?", (self.db.day(), json.dumps({**data, "checked": time.time()}), json.dumps(found), connection_id))
            figures = {k: v for k, v in data.items() if isinstance(v, (int, float))}
            if figures and "error" not in data:
                con.execute("INSERT INTO account_daily VALUES (?, ?, ?) ON CONFLICT (connection_id, day) DO UPDATE SET data=excluded.data", (connection_id, self.db.day(), json.dumps(figures)))
            acks.keep(con, f"c{connection_id}", {f"alert:{p[0]}" for p in found}, ("alert",))
            if tell:
                self._tell(con, {"id": 0, "name": c["name"], "url": ""}, rule_list, before, found, acks.active(c), True)
        return data

    def hosting_report(self, token, report):
        """A hosting account sent its figures. Returns how many of our websites are in it, or None for a wrong address."""
        with self.db.write() as con:
            c = con.execute("SELECT id FROM connections WHERE token=?", (token,)).fetchone()
            if not c:
                return None
            con.execute("UPDATE connections SET report=? WHERE id=?", (json.dumps(report), c["id"]))
        self.run_account(c["id"])
        fresh, count = {"name": "", "report": json.dumps(report)}, 0
        for m in self.db.all("SELECT * FROM monitors WHERE kind='site' AND state='active' AND (source='plugin' OR (source='ssh' AND connection_id=?))", (c["id"],)):
            found = health.reported(fresh, net.parse_url(m["url"])[1])
            if found.get("wp") or found.get("log"):
                count += 1
                last = self.db.one("SELECT data FROM daily WHERE monitor_id=? AND day=?", (m["id"], self.db.day()))
                if last and not {"log", "wp"} & set(json.loads(last["data"])):
                    self.forced.add(m["id"])        # the first figures: do not wait for tomorrow
        return count

    # ---------- checks with their own rhythm: links, important pages, test emails ----------
    def result(self, monitor_id, kind):
        row = self.db.one("SELECT * FROM results WHERE monitor_id=? AND kind=?", (monitor_id, kind))
        return (json.loads(row["data"]), row["due"]) if row else (None, 0)

    def _store(self, con, monitor_id, kind, data, due=0):
        con.execute("INSERT INTO results VALUES (?, ?, ?, ?) ON CONFLICT (monitor_id, kind) DO UPDATE SET due=excluded.due, data=excluded.data", (monitor_id, kind, due, json.dumps(data)))

    def stored(self, monitor_id):
        """What these checks add to the daily record."""
        out = {}
        if data := self.result(monitor_id, "links")[0]:
            out["links"] = links.summary(data)
        wanted = self.db.get("mailbox") and self.db.one("SELECT 1 FROM monitors WHERE id=? AND mail_test=1", (monitor_id,))
        if wanted and (data := self.result(monitor_id, "mail")[0]) and data.get("result"):
            out["mail_test"] = data["result"]
        return out

    def _morning(self, now, days):
        """The time of the daily check so many days from now."""
        hour, minute = map(int, self.db.get("daily_time").split(":"))
        return dt.datetime.combine(dt.datetime.fromtimestamp(now, self.db.tz()).date() + dt.timedelta(days=days), dt.time(hour, minute), self.db.tz()).timestamp()

    def _refresh(self, con, monitor_id):
        """Something new outside the daily check: put it into the last daily record. Without a record it waits for the first one."""
        m = con.execute("SELECT * FROM monitors WHERE id=? AND state='active'", (monitor_id,)).fetchone()
        rows = con.execute("SELECT day, data FROM daily WHERE monitor_id=? ORDER BY day DESC LIMIT 2", (monitor_id,)).fetchall()
        if m and rows:
            record = health.strip({**json.loads(rows[0]["data"]), **self.stored(monitor_id)}, health.skipped(self.db, m))
            self._judge(con, m, rows[0]["day"], record, json.loads(rows[1]["data"]) if len(rows) > 1 else None, False)

    def _due(self, kind, now, where="1"):
        """Websites that work and whose turn it is."""
        for m in self.db.all(f"""SELECT m.* FROM monitors m LEFT JOIN results r ON r.monitor_id = m.id AND r.kind = ?
                                 WHERE m.state='active' AND m.kind='site' AND m.status='up' AND coalesce(r.due, 0) <= ? AND {where} ORDER BY m.id""", (kind, now)):
            if now >= self.hold.get((kind, m["id"]), 0) and not maintenance.current(self.db, m, now):
                yield m

    def _links(self, now):
        for m in self._due("links", now):
            if "links" not in health.skipped(self.db, m):
                self._submit(self.walker, self.running, ("links", m["id"]), self.run_links, m["id"])

    def run_links(self, monitor_id, pause=0.3):
        m = self.db.one("SELECT * FROM monitors WHERE id=? AND state='active'", (monitor_id,))
        if not m or not self.online():
            self.hold[("links", monitor_id)] = time.time() + 600
            return
        (old, due), now = self.result(monitor_id, "links"), time.time()
        full = not old or not due or now - old["full"] > 6 * 86400
        found = links.inspect(m["url"], old, now, self.db.day(now), full, pause, self.stopping)
        if found is None or not self.online():      # the homepage did not open, or our own connection broke: this says nothing about links
            self.hold[("links", monitor_id)] = time.time() + 6 * 3600
            return
        with self.db.write() as con:
            fresh = con.execute("SELECT url FROM monitors WHERE id=? AND state='active'", (monitor_id,)).fetchone()
            if fresh and fresh["url"] == m["url"] and not self.stopping.is_set():
                week = self._morning(found["full"], 7)
                self._store(con, monitor_id, "links", found, min(self._morning(now, 1), week) if found["bad"] else week)
                self._refresh(con, monitor_id)

    def run_pages(self, monitor_id):
        """The important pages. They have their own alarm, because the website itself still answers."""
        m = self.db.one("SELECT * FROM monitors WHERE id=? AND state='active'", (monitor_id,))
        answers = {p["url"]: check_site(p["url"], p["text"]) for p in json.loads(m["pages"])} if m else {}
        if not answers or (not all(ok for ok, *_ in answers.values()) and not self.online()):
            return
        now, limit, hours = time.time(), self.db.get("fails_to_alert"), self.db.get("reminder_hours")
        with self.db.write() as con:
            fresh = con.execute("SELECT * FROM monitors WHERE id=? AND state='active'", (monitor_id,)).fetchone()
            if not fresh or fresh["pages"] != m["pages"]:
                return
            old, new, quiet, seen = self.result(monitor_id, "pages")[0] or {}, {}, maintenance.current(self.db, fresh, now), acks.active(fresh, now)
            for url, (ok, ms, msg) in answers.items():
                state = {"fails": 0, "since": now, "told": 0, **old.get(url, {}), "ok": ok, "ms": ms, "msg": msg[:300], "at": now}
                if ok:
                    if state["told"]:
                        self.alert(con, "up", fresh, f"PAGE UP: {fresh['name']}", f"Working again after {duration(now - state['since'])}\n{url}", 4, "page")
                    state.update(fails=0, told=0)
                elif not quiet:
                    state.update(fails=state["fails"] + 1, since=state["since"] if state["fails"] else now)
                    again = state["told"] and hours and now - state["told"] >= hours * 3600 and f"page:{url}" not in seen
                    if again or (state["fails"] >= limit and not state["told"]):
                        self.alert(con, "down", fresh, f"PAGE {'STILL ' if again else ''}DOWN: {fresh['name']}", f"{msg}\n{url}", 4 if again else 5, "page")
                        state["told"] = now
                new[url] = state
            self._store(con, monitor_id, "pages", new)
            acks.keep(con, f"m{monitor_id}", {f"page:{u}" for u, s in new.items() if s["told"]}, ("page",))
        if any(s["fails"] and not s["told"] for s in new.values()):
            self.next_pages[monitor_id] = now + RETRY_S

    def run_files(self, monitor_id):
        """The style and script files of the homepage and the important pages. Without them a page answers, but looks broken."""
        m = self.db.one("SELECT * FROM monitors WHERE id=? AND state='active'", (monitor_id,))
        if not m:
            return
        old = self.result(monitor_id, "files")[0] or {}
        found = links.files([m["url"]] + [p["url"] for p in json.loads(m["pages"])], old.get("bad", {}), self.stopping)
        if found is None or (found["bad"] and not self.online()):
            return
        now, hours, bad = time.time(), self.db.get("reminder_hours"), found["bad"]
        with self.db.write() as con:
            fresh = con.execute("SELECT * FROM monitors WHERE id=? AND state='active'", (monitor_id,)).fetchone()
            if not fresh or (fresh["url"], fresh["pages"]) != (m["url"], m["pages"]) or self.stopping.is_set():
                return
            state = {"fails": 0, "since": now, "told": 0, **old, **found, "at": now}
            if not bad:
                if state["told"]:
                    self.alert(con, "up", fresh, f"FILES BACK: {fresh['name']}", f"All style and script files load again after {duration(now - state['since'])}", 3, "page-files")
                state.update(fails=0, told=0)
            elif not maintenance.current(self.db, fresh, now):
                state.update(fails=state["fails"] + 1, since=state["since"] if state["fails"] else now)
                again = state["told"] and hours and now - state["told"] >= hours * 3600 and "files" not in acks.active(fresh, now)
                if again or (state["fails"] >= FILES_FAILS and not state["told"]):
                    lines = [f"- {file}: {b['why']}\n  on {b['page']}" for file, b in list(bad.items())[:5]] + [f"- and {len(bad) - 5} more"] * (len(bad) > 5)
                    self.alert(con, "health", fresh, f"FILES {'STILL ' if again else ''}MISSING: {fresh['name']}", "\n".join([links.missing(bad), *lines]), 4, "page-files")
                    state["told"] = now
            self._store(con, monitor_id, "files", state)
            acks.keep(con, f"m{monitor_id}", {"files"} if state["told"] else set(), ("files",))
        if state["fails"] and not state["told"]:
            self.next_files[monitor_id] = now + FILES_AGAIN_S

    def _mail_tests(self, now):
        if not self.db.get("mailbox"):
            return
        for m in self._due("mail", now, "m.mail_test = 1 AND m.source = 'plugin'"):
            if "form" not in health.skipped(self.db, m):
                self._submit(self.slow, self.running, ("mail", m["id"]), self.run_mail_test, m["id"])
        if now - self.last_mailbox >= 60:
            self.last_mailbox = now
            if self._waiting():
                self._submit(self.slow, self.running, ("mailbox",), self.run_mailbox)

    def _waiting(self):
        """{code: (website, when the email was sent)} of the test emails nobody has seen yet."""
        rows = [(r["monitor_id"], json.loads(r["data"])) for r in self.db.all("SELECT * FROM results WHERE kind='mail'")]
        return {data["code"]: (monitor_id, data["sent"]) for monitor_id, data in rows if data.get("code")}

    def run_mail_test(self, monitor_id):
        """Ask the website to send its test email. Whether it arrives is seen later."""
        m, box = self.db.one("SELECT * FROM monitors WHERE id=? AND state='active'", (monitor_id,)), self.db.get("mailbox")
        if not m or not box or not self.online():
            return
        code, now = secrets.token_hex(8), time.time()
        problem = health.send_test_email(m["url"], m["secret"], box["address"], code)
        with self.db.write() as con:
            if not con.execute("SELECT 1 FROM monitors WHERE id=? AND mail_test=1", (monitor_id,)).fetchone():
                return          # deleted or switched off in the meantime
            old = self.result(monitor_id, "mail")[0] or {}
            self._store(con, monitor_id, "mail", {**old, "code": code, "sent": now}, now + 86400)
            if problem:
                self._mail_done(con, monitor_id, "not sent", problem, now)

    def run_mailbox(self):
        waiting, now = self._waiting(), time.time()
        try:
            found, error = mailbox.look(self.db.get("mailbox"), list(waiting)), ""
        except net.NetError as e:
            found, error = {}, str(e)
        if error != self.db.get("mailbox_error"):
            self.db.set(mailbox_error=error)
        with self.db.write() as con:
            for code, (monitor_id, sent) in waiting.items():
                if (self.result(monitor_id, "mail")[0] or {}).get("code") != code:
                    continue        # deleted in the meantime
                if code in found:
                    self._mail_done(con, monitor_id, found[code], "", now)
                elif now - sent > MAIL_WAIT and error:      # our mailbox is the problem, not the website
                    self._store(con, monitor_id, "mail", {k: v for k, v in self.result(monitor_id, "mail")[0].items() if k != "code"}, self._morning(now, 1))
                elif now - sent > MAIL_WAIT:
                    self._mail_done(con, monitor_id, "lost", "", now)

    def _mail_done(self, con, monitor_id, state, why, now):
        """`state`: inbox, spam, lost or not sent. A failure is repeated after an hour, before anybody is told."""
        data = self.result(monitor_id, "mail")[0]
        good = state in ("inbox", "spam")
        fails = 0 if good else (data.get("result") or {}).get("fails", 0) + 1
        due = self._morning(now, 7) if good else now + 3600 if fails == 1 else self._morning(now, 1)
        self._store(con, monitor_id, "mail", {"sent": data["sent"], "result": {"state": state, "why": why[:200], "fails": fails, "at": now, "seconds": round(now - data["sent"])}}, due)
        self._refresh(con, monitor_id)

    def soon(self, monitor_id, kind):
        """Somebody pressed a button: do this check as soon as possible."""
        self.hold.pop((kind, monitor_id), None)
        self.db.run("UPDATE results SET due=0 WHERE monitor_id=? AND kind=?", (monitor_id, kind))

    def working_on(self, monitor_id, kind):
        return (kind, monitor_id) in self.running

    # ---------- monthly report ----------
    def _month_end(self, now):
        """In the first days of a month: the reports about the last one are ready."""
        local = dt.datetime.fromtimestamp(now, self.db.tz())
        month = (local.date().replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
        if local.day > 3 or (local.day == 1 and local.strftime("%H:%M") < self.db.get("daily_time")) or self.db.get("reported_month") == month:
            return
        with self.db.write() as con:
            self.db.set(reported_month=month)
            rule = next(r for r in rules.load(self.db) if r.code == "report")
            sites = [m for m in con.execute("SELECT * FROM monitors m WHERE kind='site' AND state='active' AND EXISTS (SELECT 1 FROM uptime u WHERE u.monitor_id = m.id AND u.day LIKE ?)", (month + "%",)) if rule.applies(m)]
            for c in con.execute("SELECT c.*, u.role, u.all_monitors FROM channels c JOIN users u ON u.id = c.user_id WHERE c.enabled=1").fetchall():
                mine = {r[0] for r in con.execute("SELECT monitor_id FROM user_monitors WHERE user_id=?", (c["user_id"],))}
                names = [m["name"] for m in sites if c["role"] == "admin" or c["all_monitors"] or m["id"] in mine]
                if names and notify.wants(c, rule.code, rule.severity):
                    title = dt.date.fromisoformat(f"{month}-01").strftime("%B %Y")
                    message = self.message("report", {"id": 0, "name": "", "url": ""}, f"Reports for {title} are ready", "\n".join(f"- {n}" for n in names[:30]), 3, rule.severity)
                    base = (self.db.get("public_url") or "").rstrip("/")
                    notify.add(con, c["id"], {**message, "link": f"{base}/reports?month={month}" if base else ""})

    # ---------- SSH key ----------
    def public_key(self):
        folder = os.path.dirname(self.ssh.key)
        os.makedirs(folder, mode=0o700, exist_ok=True)
        if not os.path.exists(self.ssh.key):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "sitewatchboard", "-f", self.ssh.key], check=True, stdin=subprocess.DEVNULL)
        with contextlib.suppress(OSError), open(self.ssh.key + ".pub") as f:
            return f.read().strip()
        return ""
