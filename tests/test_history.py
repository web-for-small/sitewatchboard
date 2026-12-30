"""Averages, how long results stay, the data table, and measurements that are switched off."""
import csv
import datetime as dt
import io
import json
import random
import re
import time

import pytest
from test_users import person, world  # noqa: F401
from test_web import SETTINGS

from sitewatchboard import health, history, rules
from sitewatchboard.db import MIGRATIONS, Database

DAY = 86400
NOON = dt.datetime(2026, 7, 15, 12, tzinfo=dt.timezone.utc).timestamp()


def row(r):
    return {k: round(r[k], 3) if isinstance(r[k], float) else r[k] for k in ("checks", "failed", "timed", "ms_sum", "ms_min", "ms_max")}


def test_averages_are_right(engine, db, add):
    m, random_ = add(), random.Random(1)
    times = []
    for i in range(300):
        ok, ms = random_.random() > 0.1, random_.uniform(20, 900)
        engine.record(db.one("SELECT * FROM monitors"), ok, ms, "x", now=NOON + i * 60)
        times.append((ok, ms))
    good = [ms for ok, ms in times if ok]
    want = {"checks": 300, "failed": 300 - len(good), "timed": len(good), "ms_sum": round(sum(good), 3), "ms_min": round(min(good), 3), "ms_max": round(max(good), 3)}
    assert row(db.one("SELECT * FROM uptime")) == want
    hours = [tuple(r) for r in db.all("SELECT * FROM hourly ORDER BY hour")]
    assert len(hours) == 5 and all(h[2] == 60 for h in hours)
    # the same numbers come out when they are made again from the single checks
    db.run("UPDATE uptime SET timed=0, ms_sum=0, ms_min=NULL, ms_max=NULL")
    db.run("DELETE FROM hourly")
    db.set(averages_filled=0)
    history.fill(db)
    assert row(db.one("SELECT * FROM uptime")) == want
    assert [tuple(round(x, 6) for x in r) for r in db.all("SELECT * FROM hourly ORDER BY hour")] == [tuple(round(x, 6) for x in h) for h in hours]


def test_only_failures_have_no_average(engine, db, add):
    add()
    for i in range(2):
        engine.record(db.one("SELECT * FROM monitors"), False, None, "x", now=NOON + i)
    assert row(db.one("SELECT * FROM hourly")) == {"checks": 2, "failed": 2, "timed": 0, "ms_sum": 0, "ms_min": None, "ms_max": None}
    engine.record(db.one("SELECT * FROM monitors"), True, 50, "x", now=NOON + 5)
    assert (db.one("SELECT ms_min FROM hourly")[0], db.one("SELECT ms_max FROM uptime")[0]) == (50, 50)


def days(db, m, first, count):
    for i in range(count):
        day = (dt.date.fromisoformat(first) + dt.timedelta(days=i)).isoformat()
        db.run("INSERT INTO uptime (monitor_id, day, up_s, down_s, checks, failed, timed, ms_sum, ms_min, ms_max) VALUES (?, ?, 86000, 400, 10, 1, 9, 900, ?, 200)", (m["id"], day, 50 + i))
        db.run("INSERT INTO daily VALUES (?, ?, ?)", (m["id"], day, json.dumps({"tls_days": i, "psi": {"mobile": {"score": 80 if i % 2 else 90}}, "http": {"server": "x"}})))


def test_old_days_become_months(db, add):
    m = add()
    days(db, m, "2026-01-01", 120)              # January to April
    now = dt.datetime(2026, 5, 10, tzinfo=dt.timezone.utc).timestamp()
    db.set(keep_days=62)
    before = tuple(db.one("SELECT sum(up_s), sum(down_s), sum(checks), sum(ms_sum) FROM uptime"))
    history.cleanup(db, now)                    # 62 days before 10 May is 9 March: March has to wait
    assert [r["month"] for r in db.all("SELECT * FROM monthly ORDER BY month")] == ["2026-01", "2026-02"] and db.one("SELECT min(day) FROM uptime")[0] == db.one("SELECT min(day) FROM daily")[0] == "2026-03-01"
    january = db.one("SELECT * FROM monthly")
    assert (january["up_s"], january["checks"], january["ms_min"], january["ms_max"]) == (31 * 86000, 310, 50, 200)
    data = json.loads(january["data"])
    assert data["tls_days"] == [sum(range(31)), 31] and data["speed"] == [16 * 90 + 15 * 80, 31] and set(data) == {"tls_days", "speed"}
    assert tuple(db.one("SELECT sum(up_s), sum(down_s), sum(checks), sum(ms_sum) FROM (SELECT up_s, down_s, checks, ms_sum FROM uptime UNION ALL SELECT up_s, down_s, checks, ms_sum FROM monthly)")) == before
    history.cleanup(db, now)                    # nothing is counted twice
    assert db.one("SELECT checks FROM monthly")[0] == 310
    old = db.one("SELECT up_s FROM monthly")[0]
    days(db, m, "2026-01-05", 1)                # late data for a finished month is added
    history.cleanup(db, now)
    late = db.one("SELECT * FROM monthly")
    assert late["checks"] == 320 and late["up_s"] == old + 86000 and json.loads(late["data"])["speed"] == [16 * 90 + 15 * 80 + 90, 32]


def test_keep_for_good(db, add):
    m, now = add(), time.time()
    days(db, m, "2015-01-01", 3)
    db.run("INSERT INTO outages (monitor_id, started, ended) VALUES (?, 1, 2)", (m["id"],))
    db.set(keep_days=0)
    history.cleanup(db, now)
    assert db.one("SELECT count(*) FROM uptime")[0] == 3 and db.one("SELECT 1 FROM outages") and not db.one("SELECT 1 FROM monthly")
    db.set(keep_days=400)
    history.cleanup(db, now)
    assert not db.one("SELECT 1 FROM uptime") and not db.one("SELECT 1 FROM outages") and db.one("SELECT checks FROM monthly")[0] == 30


def test_checks_and_hours_have_their_own_time(db, add):
    m, now = add(), time.time()
    for age in (1, 5, 20, 40):
        db.run("INSERT INTO checks VALUES (?, ?, 1, 5, '')", (m["id"], now - age * DAY))
        db.run("INSERT INTO hourly VALUES (?, ?, 1, 0, 1, 5, 5, 5)", (m["id"], int(now - age * DAY)))
    db.set(keep_checks=3, keep_hours=30)
    history.cleanup(db, now)
    assert (db.one("SELECT count(*) FROM checks")[0], db.one("SELECT count(*) FROM hourly")[0]) == (1, 3)


def test_settings_for_keeping(browser, db):
    good = {**SETTINGS, "keep_checks": "30", "keep_hours": "180", "keep_days": "800"}
    browser.post("/settings", good)
    assert [db.get(k) for k in history.KEEP] == [30, 180, 800]
    for bad in ({"keep_checks": "1"}, {"keep_hours": "20"}, {"keep_days": "30"}, {"keep_days": ""}):
        browser.post("/settings", {**good, "board_name": "Changed", **bad})
        assert db.get("board_name") == "Board", bad
    browser.post("/settings", {**good, "keep_forever": "on"})
    assert db.get("keep_days") == 0 and 'name="keep_forever" checked' in browser.text("/settings")


# ---------- the data page ----------
@pytest.fixture
def filled(db, add):
    m = add(name="Shop")
    db.set(timezone="Europe/London")
    for i in range(450):
        ok = i % 50 != 0
        with db.write() as con:
            con.execute("INSERT INTO checks VALUES (?, ?, ?, ?, ?)", (m["id"], NOON + i * 600, int(ok), 100 + i if ok else None, "HTTP 200" if ok else "=1+1"))
            history.add(con, m["id"], db.day(NOON + i * 600), NOON + i * 600, ok, 100 + i if ok else None)
    db.run("INSERT INTO daily VALUES (?, '2026-07-15', ?)", (m["id"], json.dumps({"tls_days": 33, "php_errors": 0, "mail": {"dmarc": "none"}})))
    return m


def test_data_page(browser, db, filled):
    page = browser.text("/monitors/1/data")
    assert "450 rows" in page and "2026-07-18 15:50:00" in page and "549" in page and page.count("<tr") == 201 and "Page 1 of 3" in page and "<svg" in page      # local time
    assert "2026-07-15 13:00:00" in browser.text("/monitors/1/data?page=3") and "2026-07-15 13:00:00" in browser.text("/monitors/1/data?page=99")
    assert "9 rows" in browser.text("/monitors/1/data?failed=1")
    assert "66 rows" in browser.text("/monitors/1/data?from=2026-07-15&to=2026-07-15") and "0 rows" in browser.text("/monitors/1/data?from=2027-01-01")
    assert "75 rows" in browser.text("/monitors/1/data?view=hours") and "4 rows" in browser.text("/monitors/1/data?view=days") and "1 row," in browser.text("/monitors/1/data?view=months")
    health_page = browser.text("/monitors/1/data?view=health")
    assert "SSL certificate, days left (days)" in health_page and "PHP errors yesterday" in health_page and "PageSpeed" not in health_page
    assert browser.get("/monitors/1/data?view=nope").status_code == 404 and browser.text("/monitors/1/data?from=x&page=x&to=%27")


def test_csv(browser, db, filled):
    read = lambda q="": list(csv.reader(io.StringIO(browser.get(f"/monitors/1/data.csv?{q}").get_data(as_text=True))))
    rows = read()
    assert rows[0] == ["Time", "Result", "Response (ms)", "Message"] and len(rows) == 451 and rows[1] == ["2026-07-18 15:50:00", "OK", "549.0", "HTTP 200"]
    assert rows[-1] == ["2026-07-15 13:00:00", "Failed", "", "'=1+1"]            # never a formula
    hours = read("view=hours")
    assert hours[-1] == ["2026-07-15 13:00", "6", "1", "103.0", "101.0", "105.0"]
    assert "Shop-hours.csv" in browser.get("/monitors/1/data.csv?view=hours").headers["Content-Disposition"]
    assert read("view=health")[1][0] == "2026-07-15" and len(read("view=health")[0]) == len(history.VALUES) + 1


def test_months_join_both_tables(browser, db, add):
    m = add()
    days(db, m, "2026-01-20", 20)
    with db.write() as con:
        history._month(con, m["id"], "2026-01")
    rows = list(history.Table(db, m, "months").rows())
    assert [(r[0], r[1], r[3], r[5]) for r in rows] == [("2026-02", 99.53, 80, 100.0), ("2026-01", 99.53, 120, 100.0)]


def test_old_health_values_stay_as_averages(db, browser, add):
    m = add()
    days(db, m, "2026-01-20", 20)
    with db.write() as con:
        history._month(con, m["id"], "2026-01")
    rows = list(history.Table(db, m, "health").rows())
    place = {code: i for i, code in enumerate(history.VALUES, 1)}
    assert len(rows) == 9 and rows[-2][0] == "2026-02-01" and rows[-1][0] == "2026-01 (average)" and rows[-1][place["tls_days"]] == 5.5 and rows[-1][place["speed"]] == 85
    db.set(off=["tls"])
    assert all(r[place["tls_days"]] is None and r[place["speed"]] for r in history.Table(db, m, "health").rows())


def test_limited_people_see_only_their_data(browser, person, world):  # noqa: F811
    looker = person("looker", monitor=[world["mine"]])
    for path in ("data", "data.csv"):
        assert looker.get(f"/monitors/{world['mine']}/{path}").status_code == 200 and looker.get(f"/monitors/{world['other']}/{path}").status_code == 404
    assert looker.get("/settings/measurements").status_code == 404


# ---------- measurements ----------
def test_every_value_can_be_switched_off():
    """A value nobody can switch off, or a typing mistake in a path, shows up here."""
    full = {"tls_days": 1, "domain_days": 1, "uptime_24h": 1, "outages_7d": 1, "resp_24h": 1, "php_fatals": 1, "php_errors": 1, "php_error_groups": [], "core_waiting_days": 1, "updates_waiting": {"plugin:a": 1}, "blacklist": {"listed": ["x"]},
            "psi": {k: {"score": 1, "lcp_ms": 1, "cls": 1, "tbt_ms": 1, "page_kb": 1, "access": 1, "practice": 1, "seo": 1} for k in ("mobile", "desktop")}, "http": {"ttfb_ms": 1, "total_ms": 1, "html_kb": 1, "sec_headers": 1, "spam_words": 1}, "mail": {"mx": True, "spf": False, "dmarc": None},
            "wp": {"core_updates": 1, "core_update_type": "major", "core_update_version": "8", "plugins_to_update": ["a"], "themes_to_update": [], "php": "8.0", "plugins_active": 1, "admins": 1, "new_users": 1, "registration_open": True, "cron_overdue": 1, "db_mb": 1, "autoload_kb": 1,
                   "core_checksums_ok": False, "core_modified": 1, "core_missing": 1, "logins_failed": 1, "logins_ok": 1, "mails_failed": 1, "uploads_php": 1, "folder_mb": 1, "plugins_verified": 1, "plugins_changed": ["a"],
                   "plugins_closed": ["a"], "plugins_old": ["a"], "suspicious_files": ["a"], "search_hidden": True, "errors_shown": True},
            "log": {"http_5xx": 1, "http_4xx": 1, "requests": 1, "mb": 1, "auth": {"login_posts": 1, "login_ok": 1, "register_posts": 1, "register_blocked": 1}}, "links": {"broken": 1}, "form": {"problem": "x"}, "mail_test": {"state": "lost", "fails": 2}}
    copy = lambda: json.loads(json.dumps(full))
    assert set(history.numbers(copy())) == set(history.VALUES)
    for key, (_, _, places) in health.MEASURES.items():
        for place in places:
            *folder, last = place.split(".")
            assert last in (health.get(full, *folder) if folder else full), place
            assert last not in (health.get(health.strip(copy(), [key]), *folder) if folder else health.strip(copy(), [key])), place
    assert set(history.numbers(health.strip(copy(), health.MEASURES))) == {"uptime_24h", "outages_7d", "resp_24h"}
    for key in health.MEASURES:
        assert set(history.VALUES) - set(history.numbers(health.strip(copy(), [key]))) == set(history.HIDES.get(key, ())), key
    left = {p[0] for p in rules.evaluate([rules.Rule(a) for a in rules.ALERTS], {"id": 1, "kind": "site", "group_id": None}, health.strip(copy(), health.MEASURES), None)}
    assert left == {"uptime"}


RECORD = {"http": {"status": 200, "sec_headers": 5}, "mail": {"mx": True, "spf": True, "dmarc": None}, "tls_days": 50}


def test_no_dmarc_for_one_website(browser, db, add, engine, monkeypatch):
    a, b = add(url="https://a.example"), add(url="https://b.example")
    monkeypatch.setattr(health, "collect", lambda *x, **k: health.strip(json.loads(json.dumps(RECORD)), k["off"]))
    for m in (a, b):
        engine.run_daily(m["id"])
    page = browser.text("/")
    assert page.count("DMARC missing") == 2 and "2 for information" in page
    form = {"url": a["url"], "name": "A", "source": "none", "interval_s": "300", "anyway": "1", "measures": "1", **{f"measure-{k}": "on" for k in health.MEASURES if k != "dmarc"}}
    browser.post("/monitors/1/edit", form)
    page = browser.text("/")
    assert json.loads(db.one("SELECT skip FROM monitors WHERE id=1")[0]) == ["dmarc"]
    assert json.loads(db.one("SELECT problems FROM monitors WHERE id=1")[0]) == [] and page.count("DMARC missing") == 1 and "1 for information" in page and "DMARC" not in browser.text("/monitors/1").split("Domain and mail")[1]
    engine.run_daily(1)
    assert "dmarc" not in json.loads(db.one("SELECT data FROM daily WHERE monitor_id=1")[0])["mail"]


def test_off_for_all_websites(browser, db, add, engine, monkeypatch):
    add()
    monkeypatch.setattr(health, "collect", lambda *x, **k: health.strip(json.loads(json.dumps(RECORD)), k["off"]))
    engine.run_daily(1)
    browser.post("/settings/measurements", {f"measure-{k}": "on" for k in health.MEASURES if k not in ("dmarc", "tls")})
    assert db.get("off") == ["tls", "dmarc"]
    page = browser.text("/")
    assert "DMARC missing" not in page and "SSL n/a" in page and "for information" not in page
    page = browser.text("/monitors/1/edit")
    assert page.count("Off for all websites") == 2
    kept = dict(re.findall(r'type="hidden" name="(measure-\w+)" value="(on)"', page))       # saving the website must not switch it off there as well
    assert set(kept) == {"measure-dmarc", "measure-tls"}


def test_what_a_connected_website_sends_is_dropped_too(site, monkeypatch):
    monkeypatch.setattr(health, "plugin_data", lambda url, secret: {"wp": {"admins": 3, "php": "8.3"}, "php_errors": 4})
    for name in ("registered_domain", "blacklist"):
        monkeypatch.setattr(health, name, lambda host: None)
    record = health.collect({"url": site.url, "source": "plugin", "secret": "x"}, off=["users", "php_errors"])
    assert record["wp"] == {"php": "8.3"} and "php_errors" not in record


def test_no_security_headers_at_all(db, engine, add):
    from sitewatchboard.board import Board
    m, board = add(), Board(db, engine)
    main = lambda record: next(c[1:3] for c in board.cells(m, record, [], False) if c[0] == "Security")
    assert main({"http": {"sec_headers": 0}}) == ("few headers", "headers 0/6") and main({"http": {"sec_headers": 5}})[0] == "OK" and main({"http": {}}) == ("OK", "")


def test_nothing_is_looked_up_that_is_off(site, monkeypatch):
    asked = []
    for name in ("domain_days", "mail_records", "blacklist", "page_speed"):
        monkeypatch.setattr(health, name, lambda *a, name=name, **k: asked.append(name) or {})
    monkeypatch.setattr(health.net, "tls_days_left", lambda *a: asked.append("tls") or 5)
    monkeypatch.setattr(health, "registered_domain", lambda host: "example.com")
    monkeypatch.setattr(health, "homepage", lambda url: {"status": 200})
    m = {"url": "https://example.com/", "source": "none"}
    health.collect(m, psi_key="k")
    assert sorted(asked) == ["blacklist", "domain_days", "mail_records", "page_speed", "tls"]
    asked.clear()
    health.collect(m, psi_key="k", off=["tls", "domain", "spf", "dmarc", "speed", "blacklist"])
    assert asked == []
    health.collect(m, psi_key="k", off=["tls", "domain", "spf", "speed", "blacklist"])
    assert asked == ["mail_records"]


def test_upgrade_keeps_the_old_choices(tmp_path, monkeypatch):
    from sitewatchboard import db as module
    path = str(tmp_path / "old.db")
    monkeypatch.setattr(module, "MIGRATIONS", MIGRATIONS[:4])
    old = Database(path)
    for speed, mail in ((1, 1), (0, 1), (1, 0), (0, 0)):
        old.run("INSERT INTO monitors (kind, name, created, since, want_speed, want_mail) VALUES ('site', 'A', 1, 1, ?, ?)", (speed, mail))
    monkeypatch.undo()
    assert [json.loads(r["skip"]) for r in Database(path).all("SELECT skip FROM monitors ORDER BY id")] == [[], ["speed"], ["spf", "dmarc"], ["speed", "spf", "dmarc"]]
