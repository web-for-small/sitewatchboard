import datetime as dt
import os
import sqlite3
import subprocess
import sys

import pytest

from sitewatchboard import forms, kuma


@pytest.fixture
def old(tmp_path):
    path = str(tmp_path / "kuma.db")
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE monitor (id INTEGER PRIMARY KEY, type, name, parent, active, url, keyword, hostname, port, interval, push_token, upside_down, method, headers, body, basic_auth_user, invert_keyword);
        CREATE TABLE heartbeat (id INTEGER PRIMARY KEY, monitor_id, status, time, ping, msg);
        INSERT INTO monitor (id, type, name, parent, active, url, keyword, hostname, port, interval, push_token) VALUES
          (1, 'group', 'Customers', NULL, 1, NULL, NULL, NULL, NULL, 60, NULL), (2, 'group', 'Café · cafe.example', 1, 1, NULL, NULL, NULL, NULL, 60, NULL),
          (3, 'keyword', 'Uptime', 2, 1, 'https://cafe.example', 'menu', NULL, NULL, 130, NULL), (4, 'http', 'Blog', 1, 0, 'https://blog.example/', NULL, NULL, NULL, 20, NULL),
          (5, 'port', 'SSH', NULL, 1, 'https://', NULL, 'server.example', 22, 300, NULL), (6, 'push', 'Backup', NULL, 1, NULL, NULL, NULL, NULL, 93600, 'abcdefghijklmnopqrstuvwxyz012345'),
          (7, 'dns', 'Names', NULL, 1, NULL, NULL, NULL, NULL, 60, NULL), (8, 'http', 'Broken', NULL, 1, 'ftp://nope', NULL, NULL, NULL, 60, NULL);
        UPDATE monitor SET method='POST' WHERE id=4;""")
    start = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)).replace(hour=12, minute=0, second=0, microsecond=0)
    beats = [(0, 1), (120, 1), (240, 2), (300, 2), (360, 0), (480, 0), (600, 1), (720, 2), (780, 1), (9000, 1)]
    con.executemany("INSERT INTO heartbeat (monitor_id, status, time, ping, msg) VALUES (3, ?, ?, 50, 'x')", [(s, (start + dt.timedelta(seconds=t)).strftime("%Y-%m-%d %H:%M:%S.123")) for t, s in beats])
    con.execute("INSERT INTO heartbeat (monitor_id, status, time, ping, msg) VALUES (3, 1, '2020-01-01 10:00:00', 50, 'old')")
    con.commit()
    con.close()
    return path


def test_import(db, old):
    added, skipped, notes = kuma.load(db, old)
    assert (added, skipped, len(notes)) == (4, 0, 3), notes
    m = {r["name"]: r for r in db.all("SELECT m.*, g.name AS grp FROM monitors m LEFT JOIN groups g ON g.id = m.group_id")}
    cafe = m["Café · cafe.example"]
    assert (cafe["url"], cafe["keyword"], cafe["interval_s"], cafe["grp"], cafe["state"]) == ("https://cafe.example/", "menu", 120, "Customers", "active")
    assert (m["Blog"]["state"], m["Blog"]["grp"], m["Blog"]["interval_s"]) == ("paused", "Customers", 60)
    assert (m["SSH"]["host"], m["SSH"]["port"], m["Backup"]["token"]) == ("server.example", 22, "abcdefghijklmnopqrstuvwxyz012345")
    assert m["Backup"]["interval_s"] == 93600 and cafe["status"] == "new"


def test_history(db, old):
    kuma.load(db, old)
    assert db.one("SELECT sum(checks) FROM hourly")[0] == db.one("SELECT count(*) FROM checks")[0] > 0
    up, down, checks, failed = db.one("SELECT up_s, down_s, checks, failed FROM uptime WHERE day > '2021' ORDER BY day")
    assert (round(up), round(down), checks, failed) == (360, 420, 10, 5)      # the long gap at the end counts for nothing
    outages = db.all("SELECT started, ended FROM outages")
    assert len(outages) == 1 and round(outages[0]["ended"] - outages[0]["started"]) == 360     # the short blip was never an outage
    assert db.one("SELECT count(*) FROM checks")[0] == 10                      # single results older than 14 days stay out


def test_older_days_come_from_the_daily_totals(db, old):
    """Kuma 2 throws single results away after a day."""
    con = sqlite3.connect(old)
    con.execute("CREATE TABLE stat_daily (monitor_id, timestamp, ping, up, down)")
    today = dt.datetime.now(dt.timezone.utc).date()
    at = lambda ago: int(dt.datetime.combine(today - dt.timedelta(days=ago), dt.time(), dt.timezone.utc).timestamp())
    con.executemany("INSERT INTO stat_daily VALUES (?, ?, 50, ?, ?)", [(3, at(5), 660, 4), (3, at(4), 0, 0), (3, at(2), 1, 0), (6, at(3), 1, 0)])
    con.commit()
    con.close()
    kuma.load(db, old)
    rows = {(r["name"], r["day"]): r for r in db.all("SELECT u.*, m.name FROM uptime u JOIN monitors m ON m.id = u.monitor_id")}
    day = lambda ago: (today - dt.timedelta(days=ago)).isoformat()
    full = rows["Café · cafe.example", day(5)]
    assert (round(full["up_s"] + full["down_s"]), full["checks"], full["failed"]) == (86320, 664, 4) and round(100 * full["up_s"] / 86320, 2) == 99.4
    assert ("Café · cafe.example", day(4)) not in rows
    assert round(rows["Café · cafe.example", day(2)]["down_s"]) == 420          # single results know more about this day
    assert rows["Backup", day(3)]["up_s"] == 86400


def test_second_import_adds_nothing(db, old):
    kuma.load(db, old)
    assert kuma.load(db, old)[:2] == (0, 4) and db.one("SELECT count(*) FROM uptime")[0] == 2


def test_without_jobs(db, old):
    assert kuma.load(db, old, jobs=False)[0] == 3 and not db.one("SELECT 1 FROM monitors WHERE kind='push'")


def test_wrong_file(db, tmp_path):
    (tmp_path / "x").write_text("hello, this is not a database at all")
    with pytest.raises(forms.FormError, match="not an Uptime Kuma database"):
        kuma.load(db, str(tmp_path / "x"))


def test_command(tmp_path, old):
    env = {**os.environ, "SWB_DATA": str(tmp_path / "data"), "PYTHONPATH": os.path.dirname(os.path.dirname(kuma.__file__))}
    with open(old, "rb") as f:
        r = subprocess.run([sys.executable, "-m", "sitewatchboard", "import-kuma", "--no-jobs", "-"], stdin=f, capture_output=True, text=True, env=env)
    assert r.returncode == 0 and r.stdout.startswith("3 added, 0 already here.\n"), r.stderr
