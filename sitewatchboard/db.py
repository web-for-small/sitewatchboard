"""SQLite storage: schema, upgrades and small query helpers.

One process with several threads uses this file. Every thread gets its own connection;
writes go through `write()`, which holds one lock so SQLite never reports "database is locked".
"""
import contextlib
import datetime as dt
import json
import os
import sqlite3
import threading
import time
from zoneinfo import ZoneInfo

MIGRATIONS = [
    # 1: first release
    """
    CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE groups (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, position INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE connections (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, target TEXT NOT NULL, port INTEGER NOT NULL DEFAULT 22,
        php TEXT NOT NULL DEFAULT 'php', script TEXT NOT NULL DEFAULT 'bin/site-metrics.php',
        last_day TEXT, last_data TEXT, problems TEXT NOT NULL DEFAULT '[]');
    CREATE TABLE monitors (
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL CHECK (kind IN ('site', 'port', 'push')),
        name TEXT NOT NULL,
        group_id INTEGER REFERENCES groups(id),
        state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'paused', 'archived')),
        url TEXT, host TEXT, port INTEGER, keyword TEXT NOT NULL DEFAULT '',
        interval_s INTEGER NOT NULL DEFAULT 120,
        source TEXT NOT NULL DEFAULT 'none' CHECK (source IN ('none', 'plugin', 'ssh')),
        want_speed INTEGER NOT NULL DEFAULT 1, want_mail INTEGER NOT NULL DEFAULT 1,
        secret TEXT NOT NULL DEFAULT '', connection_id INTEGER REFERENCES connections(id),
        docroot TEXT NOT NULL DEFAULT '', logname TEXT NOT NULL DEFAULT '',
        token TEXT UNIQUE, details TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'up', 'pending', 'down')),
        fails INTEGER NOT NULL DEFAULT 0, first_fail REAL, last_check REAL, last_ok INTEGER, last_ms REAL,
        last_msg TEXT NOT NULL DEFAULT '', last_alert REAL,
        problems TEXT NOT NULL DEFAULT '[]', created REAL NOT NULL, since REAL NOT NULL);
    CREATE TABLE checks (monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
        ts REAL NOT NULL, ok INTEGER NOT NULL, ms REAL, msg TEXT NOT NULL DEFAULT '');
    CREATE INDEX checks_monitor_ts ON checks (monitor_id, ts);
    CREATE INDEX checks_ts ON checks (ts);
    CREATE TABLE uptime (monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE, day TEXT NOT NULL,
        up_s REAL NOT NULL DEFAULT 0, down_s REAL NOT NULL DEFAULT 0, checks INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (monitor_id, day));
    CREATE TABLE outages (id INTEGER PRIMARY KEY, monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
        started REAL NOT NULL, ended REAL, reason TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '');
    CREATE INDEX outages_started ON outages (started);
    CREATE TABLE daily (monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE, day TEXT NOT NULL,
        data TEXT NOT NULL, PRIMARY KEY (monitor_id, day));
    CREATE TABLE channels (id INTEGER PRIMARY KEY, type TEXT NOT NULL CHECK (type IN ('ntfy', 'email', 'webhook')),
        name TEXT NOT NULL, config TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, last_ok REAL, last_error TEXT NOT NULL DEFAULT '');
    CREATE TABLE outbox (id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
        message TEXT NOT NULL, created REAL NOT NULL, tries INTEGER NOT NULL DEFAULT 0, next_try REAL NOT NULL);
    """,
    # 2: several users
    """
    CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE, password_hash TEXT NOT NULL DEFAULT '',
        role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('admin', 'user')), all_monitors INTEGER NOT NULL DEFAULT 0, actions TEXT NOT NULL DEFAULT '[]',
        stamp TEXT NOT NULL, totp_secret TEXT NOT NULL DEFAULT '', totp_step INTEGER NOT NULL DEFAULT 0, recovery TEXT NOT NULL DEFAULT '[]',
        invite TEXT NOT NULL DEFAULT '', invite_until REAL NOT NULL DEFAULT 0, created REAL NOT NULL, last_login REAL);
    CREATE TABLE user_monitors (user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE, PRIMARY KEY (user_id, monitor_id));
    INSERT INTO users (username, password_hash, role, stamp, created)
        SELECT json_extract(n.value, '$'), json_extract(p.value, '$'), 'admin', lower(hex(randomblob(8))), unixepoch()
        FROM settings n JOIN settings p ON p.key = 'password_hash' WHERE n.key = 'username' AND json_extract(n.value, '$') != '';
    DELETE FROM settings WHERE key IN ('username', 'password_hash', 'session_epoch');
    """,
    # 3: acknowledged messages
    """
    ALTER TABLE monitors ADD COLUMN acks TEXT NOT NULL DEFAULT '{}';
    ALTER TABLE connections ADD COLUMN acks TEXT NOT NULL DEFAULT '{}';
    """,
    # 4: alerts can be changed, and everybody has their own notifications
    """
    CREATE TABLE rules (id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE, name TEXT NOT NULL DEFAULT '', metric TEXT NOT NULL DEFAULT '', op TEXT NOT NULL DEFAULT '',
        value REAL, severity TEXT NOT NULL CHECK (severity IN ('critical', 'warning', 'info')), enabled INTEGER NOT NULL DEFAULT 1,
        group_id INTEGER REFERENCES groups(id) ON DELETE CASCADE, monitor_id INTEGER REFERENCES monitors(id) ON DELETE CASCADE);
    ALTER TABLE channels ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE CASCADE;
    ALTER TABLE channels ADD COLUMN severities TEXT NOT NULL DEFAULT '["critical", "warning"]';
    ALTER TABLE channels ADD COLUMN picks TEXT NOT NULL DEFAULT '{}';
    UPDATE channels SET user_id = (SELECT min(id) FROM users WHERE role = 'admin');
    UPDATE monitors SET acks = replace(replace(replace(replace(acks, '"notice:tls"', '"alert:tls-early"'), '"notice:domain"', '"alert:domain-early"'), '"notice:uptime"', '"alert:uptime-low"'), '"notice:updates"', '"alert:updates-new"');
    UPDATE monitors SET acks = replace(replace(replace(replace(acks, '"notice:plugin_error"', '"alert:no-data"'), '"notice:ssh_error"', '"alert:no-data"'), '"notice:', '"alert:'), '"alarm:', '"alert:');
    UPDATE connections SET acks = replace(acks, '"alarm:', '"alert:');
    """,
    # 5: averages for a long time, and a choice of what is measured (want_speed and want_mail are not used any more)
    """
    CREATE TABLE hourly (monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE, hour INTEGER NOT NULL, checks INTEGER NOT NULL, failed INTEGER NOT NULL,
        timed INTEGER NOT NULL, ms_sum REAL NOT NULL, ms_min REAL, ms_max REAL, PRIMARY KEY (monitor_id, hour)) WITHOUT ROWID;
    ALTER TABLE uptime ADD COLUMN timed INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE uptime ADD COLUMN ms_sum REAL NOT NULL DEFAULT 0;
    ALTER TABLE uptime ADD COLUMN ms_min REAL;
    ALTER TABLE uptime ADD COLUMN ms_max REAL;
    CREATE TABLE monthly (monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE, month TEXT NOT NULL, up_s REAL NOT NULL, down_s REAL NOT NULL, checks INTEGER NOT NULL,
        failed INTEGER NOT NULL, timed INTEGER NOT NULL, ms_sum REAL NOT NULL, ms_min REAL, ms_max REAL, data TEXT NOT NULL DEFAULT '{}', PRIMARY KEY (monitor_id, month));
    ALTER TABLE monitors ADD COLUMN skip TEXT NOT NULL DEFAULT '[]';
    UPDATE monitors SET skip = CASE WHEN want_speed THEN CASE WHEN want_mail THEN '[]' ELSE '["spf", "dmarc"]' END ELSE CASE WHEN want_mail THEN '["speed"]' ELSE '["speed", "spf", "dmarc"]' END END WHERE kind = 'site';
    """,
    # 6: a session ends when its owner logs out, also for a copy of the cookie
    """
    CREATE TABLE ended_sessions (id TEXT PRIMARY KEY, until REAL NOT NULL) WITHOUT ROWID;
    """,
    # 7: hosting accounts send reports (with a token), so no login to them is needed
    """
    ALTER TABLE connections ADD COLUMN token TEXT;
    ALTER TABLE connections ADD COLUMN report TEXT;
    CREATE UNIQUE INDEX connections_token ON connections (token);
    """,
    # 8: links, important pages, contact form and test email (all in `results`), planned maintenance, monthly reports
    """
    ALTER TABLE monitors ADD COLUMN pages TEXT NOT NULL DEFAULT '[]';
    ALTER TABLE monitors ADD COLUMN contact_page TEXT NOT NULL DEFAULT '';
    ALTER TABLE monitors ADD COLUMN mail_test INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE monitors ADD COLUMN backup_id INTEGER REFERENCES monitors(id) ON DELETE SET NULL;
    CREATE TABLE results (monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE, kind TEXT NOT NULL, due REAL NOT NULL DEFAULT 0, data TEXT NOT NULL, PRIMARY KEY (monitor_id, kind)) WITHOUT ROWID;
    CREATE TABLE maintenance (id INTEGER PRIMARY KEY, note TEXT NOT NULL DEFAULT '', starts REAL NOT NULL, ends REAL NOT NULL, repeat TEXT NOT NULL DEFAULT '' CHECK (repeat IN ('', 'daily', 'weekly')),
        group_id INTEGER REFERENCES groups(id) ON DELETE CASCADE, monitor_id INTEGER REFERENCES monitors(id) ON DELETE CASCADE);
    """,
    # 9: how busy the server was, one row every five minutes
    """
    CREATE TABLE usage (ts INTEGER PRIMARY KEY, cpu REAL, own_cpu REAL, memory REAL, own_memory REAL, disk REAL, size REAL);
    """,
    # 10: the figures of a hosting account of every day, for the graphs. One short row a day, so they are kept for good
    """
    CREATE TABLE account_daily (connection_id INTEGER NOT NULL REFERENCES connections(id) ON DELETE CASCADE, day TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY (connection_id, day)) WITHOUT ROWID;
    INSERT INTO account_daily SELECT id, last_day, last_data FROM connections WHERE last_day IS NOT NULL AND last_data IS NOT NULL AND json_extract(last_data, '$.error') IS NULL;
    """,
]

DEFAULTS = {
    "board_name": "SiteWatchBoard", "timezone": "UTC", "daily_time": "06:30", "public_url": "",
    "psi_key": "", "watchdog_url": "", "fails_to_alert": 3, "reminder_hours": 6,
    "require_two_step": 0, "off": [], "keep_checks": 14, "keep_hours": 90, "keep_days": 400,
    "mailbox": {}, "mailbox_error": "", "report_from": "", "reported_month": "",
}


class Database:
    def __init__(self, path):
        self.path = path
        self._local = threading.local()
        self._lock = threading.RLock()
        self._upgrade()

    # ---------- connections ----------
    def _con(self):
        con = getattr(self._local, "con", None)
        if con is None:
            con = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
            con.execute("PRAGMA foreign_keys=ON")
            self._local.con = con
        return con

    def all(self, sql, args=()):
        return self._con().execute(sql, args).fetchall()

    def one(self, sql, args=()):
        return self._con().execute(sql, args).fetchone()

    def each(self, sql, args=()):
        """One row after the other, for long results."""
        yield from self._con().execute(sql, args)

    @contextlib.contextmanager
    def write(self):
        """One transaction. Nested use joins the outer transaction."""
        with self._lock:
            con = self._con()
            if con.in_transaction:
                yield con
                return
            con.execute("BEGIN IMMEDIATE")
            try:
                yield con
            except BaseException:
                con.execute("ROLLBACK")
                raise
            con.execute("COMMIT")

    def run(self, sql, args=()):
        with self.write() as con:
            return con.execute(sql, args)

    # ---------- schema ----------
    def _upgrade(self):
        con = self._con()
        have = con.execute("PRAGMA user_version").fetchone()[0]
        if have > len(MIGRATIONS):
            raise SystemExit(f"The database is from a newer version (schema {have}). Update SiteWatchBoard, or restore an older backup.")
        if have == len(MIGRATIONS):
            return
        if have > 0:
            stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            copy = f"{self.path}.before-schema-{len(MIGRATIONS)}-{stamp}"
            con.execute("VACUUM INTO ?", (copy,))
            os.chmod(copy, 0o600)
            print(f"Database backed up to {copy}", flush=True)
        for number in range(have, len(MIGRATIONS)):
            # executescript commits on its own, so the transaction is written into the script
            try:
                con.executescript(f"BEGIN IMMEDIATE;{MIGRATIONS[number]};PRAGMA user_version={number + 1};COMMIT;")
            except sqlite3.Error:
                if con.in_transaction:
                    con.execute("ROLLBACK")
                raise

    def size(self):
        """Bytes on the disk."""
        return sum(os.path.getsize(p) for p in (self.path, self.path + "-wal") if os.path.exists(p))

    # ---------- settings ----------
    def get(self, key):
        row = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(row[0]) if row else DEFAULTS.get(key)

    def set(self, **values):
        with self.write() as con:
            for key, value in values.items():
                con.execute("INSERT INTO settings VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))

    # ---------- time ----------
    def tz(self):
        try:
            return ZoneInfo(self.get("timezone"))
        except Exception:
            return ZoneInfo("UTC")

    def day(self, ts=None):
        return dt.datetime.fromtimestamp(time.time() if ts is None else ts, self.tz()).date().isoformat()
