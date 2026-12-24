"""The part that works in the background: uptime checks, daily checks, reports from jobs, alerts."""
import contextlib
import datetime as dt
import json
import os
import shutil
import subprocess
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

from . import acks, health, history, net, notify, rules
from .usage import Usage

RETRY_S = 30                    # a failed check is repeated after this many seconds
PRIORITY = {"critical": 5, "warning": 4, "info": 2}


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


class Engine:
    def __init__(self, db, data_dir):
        self.db, self.data_dir = db, data_dir
        self.ssh = health.SSH(os.path.join(data_dir, "ssh"))
        self.checks = ThreadPoolExecutor(10, "check")
        self.slow = ThreadPoolExecutor(3, "daily")
        # limited users have their own pool, so their addresses cannot hold up the administrators
        self.senders = {"admin": ThreadPoolExecutor(4, "send"), "user": ThreadPoolExecutor(8, "send-user")}
        self.running, self.running_daily, self.sending, self.hold = set(), set(), set(), {}
        self.forced = set()
        self.guard = threading.Lock()
        self.offline = False
        self.last_tick = 0.0
        self.last_watchdog = self.last_cleanup = 0.0
        self._online = (0.0, True)
        self.usage = Usage()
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
        self.slow.shutdown(wait=False, cancel_futures=True)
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
        self.usage.sample()
        for m in self.db.all("SELECT * FROM monitors WHERE state='active' AND kind IN ('site', 'port')"):
            wait = min(RETRY_S, m["interval_s"]) if m["status"] == "pending" else m["interval_s"]
            if now >= (m["last_check"] or 0) + wait and now >= self.hold.get(("up", m["id"]), 0):
                self._submit(self.checks, self.running, ("up", m["id"]), self.run_check, m["id"])
        self._overdue_reports(now)
        self._reminders(now)
        self._daily(now)
        url = self.db.get("watchdog_url")
        if url and now - self.last_watchdog >= 300:
            self.last_watchdog = now
            self._submit(self.checks, self.running, ("watchdog",), self.ping_watchdog, url)
        if now - self.last_cleanup >= 6 * 3600:
            self.last_cleanup = now
            history.cleanup(self.db, now)
        self.last_tick = time.time()

    def healthy(self):
        return time.time() - self.last_tick < 60

    def online(self):
        when, answer = self._online
        if time.time() - when > 15:
            answer = net.online()
            self._online = (time.time(), answer)
        self.offline = not answer
        return answer

    def ping_watchdog(self, url):
        state, full = disk_state(self.data_dir)
        try:
            if state == "bad":
                net.fetch(url.rstrip("/") + "/fail", "POST", data=f"Disk is {full:.0f}% full".encode(), timeout=15)
            else:
                net.fetch(url, timeout=15)
        except net.NetError as e:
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
            if now - max(m["last_check"] or 0, m["since"]) > m["interval_s"]:
                with self.db.write() as con:
                    fresh = con.execute("SELECT * FROM monitors WHERE id=? AND state='active' AND status != 'down'", (m["id"],)).fetchone()
                    if fresh and fresh["last_check"] == m["last_check"] and fresh["since"] == m["since"]:
                        msg = f"No report for more than {duration(m['interval_s'])}"
                        con.execute("UPDATE monitors SET last_msg=? WHERE id=?", (msg, m["id"]))
                        self._failed(con, fresh, msg, now, True)

    # ---------- alerts ----------
    def alert(self, con, event, m, title, body, priority):
        """A message about something that does not work, or works again."""
        rule = rules.down_rule(rules.load(self.db), m)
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
            if "down" in acks.active(m, now):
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
        rows = self.db.all("""SELECT m.id, (SELECT max(day) FROM daily d WHERE d.monitor_id = m.id) AS last FROM monitors m
                              WHERE m.state='active' AND m.kind='site' ORDER BY m.id""")
        for row in rows:
            key, forced = ("daily", row["id"]), row["id"] in self.forced
            if forced or (now >= self.hold.get(key, 0) and (row["last"] is None or (after and row["last"] < today))):
                if self._submit(self.slow, self.running_daily, key, self.run_daily, row["id"], not forced):
                    self.forced.discard(row["id"])
        for c in self.db.all("SELECT * FROM connections WHERE token IS NULL OR report IS NOT NULL"):
            key = ("host", c["id"])
            if now >= self.hold.get(key, 0) and (c["last_day"] is None or (after and c["last_day"] < today)):
                self._submit(self.slow, self.running_daily, key, self.run_account, c["id"])

    def check_now(self, monitor_id):
        self.hold.pop(("up", monitor_id), None)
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
        record["uptime_24h"], record["resp_24h"] = self.last_24h(monitor_id)
        older = [json.loads(r["data"]) for r in self.db.all("SELECT data FROM daily WHERE monitor_id=? AND day<? ORDER BY day DESC LIMIT 60", (monitor_id, today))]
        health.add_waiting(record, older)
        record["outages_7d"] = self.db.one("SELECT count(*) FROM outages WHERE monitor_id=? AND started >= ?", (monitor_id, time.time() - 7 * 86400))[0]
        with self.db.write() as con:
            fresh = con.execute("SELECT * FROM monitors WHERE id=? AND state='active'", (monitor_id,)).fetchone()
            if not fresh or fresh["url"] != m["url"]:
                return
            before, rule_list = json.loads(fresh["problems"]), rules.load(self.db)
            found = rules.evaluate(rule_list, fresh, record, health.strip(older[0], health.skipped(self.db, fresh)) if older else None, before, time.time())
            con.execute("INSERT INTO daily VALUES (?, ?, ?) ON CONFLICT (monitor_id, day) DO UPDATE SET data=excluded.data", (monitor_id, today, json.dumps(record)))
            con.execute("UPDATE monitors SET problems=? WHERE id=?", (json.dumps(found), monitor_id))
            acks.keep(con, f"m{monitor_id}", {f"alert:{p[0]}" for p in found}, ("alert",))
            self._tell(con, fresh, rule_list, before, found, acks.active(fresh), scheduled)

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

    # ---------- SSH key ----------
    def public_key(self):
        folder = os.path.dirname(self.ssh.key)
        os.makedirs(folder, mode=0o700, exist_ok=True)
        if not os.path.exists(self.ssh.key):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "sitewatchboard", "-f", self.ssh.key], check=True, stdin=subprocess.DEVNULL)
        with contextlib.suppress(OSError), open(self.ssh.key + ".pub") as f:
            return f.read().strip()
        return ""
