import datetime as dt
import json
import threading
import time

from sitewatchboard import health, net
from sitewatchboard.engine import Engine, Room, check_port, check_site, duration

OK, BAD = (True, 100, "HTTP 200"), (False, None, "HTTP 500")


def reload(db, m):
    return db.one("SELECT * FROM monitors WHERE id=?", (m["id"],))


def feed(engine, db, m, start, results, step=30):
    for i, (ok, ms, msg) in enumerate(results):
        engine.record(reload(db, m), ok, ms, msg, now=start + i * step)


def test_site_answers(site):
    assert check_site(site.url)[0]
    site.body = "Grüße aus Köln".encode()
    assert check_site(site.url, "GRÜSSE")[0]
    assert check_site(site.url, "Paris") == (False, check_site(site.url, "Paris")[1], 'The page does not contain "Paris"') or not check_site(site.url, "Paris")[0]
    site.status = 503
    assert check_site(site.url)[::2] == (False, "HTTP 503")
    assert check_port("127.0.0.1", site.port)[0] and not check_port("127.0.0.1", 1)[0]


def test_down_reminder_and_up(engine, db, add, channel):
    m, t = add(), time.time() - 40000
    feed(engine, db, m, t, [OK, BAD, BAD])
    assert reload(db, m)["status"] == "pending" and not channel()
    feed(engine, db, m, t + 90, [BAD, BAD])
    assert reload(db, m)["status"] == "down"
    assert [x["title"] for x in channel()] == ["DOWN: example.com"] and "https://example.com/" in channel()[0]["body"]
    engine._reminders(t + 90 + 5 * 3600)
    assert len(channel()) == 1
    engine._reminders(t + 90 + 6 * 3600)
    engine._reminders(t + 90 + 6 * 3600 + 60)
    assert channel()[1]["title"] == "STILL DOWN: example.com" and len(channel()) == 2
    feed(engine, db, m, t + 22000, [OK])
    assert channel()[-1]["title"] == "UP: example.com" and channel()[-1]["body"] == "Working again after 6 h 6 min"
    out = db.one("SELECT * FROM outages")
    assert (out["started"], out["ended"], out["reason"]) == (t + 30, t + 22000, "HTTP 500")


def test_one_short_failure_sends_nothing(engine, db, add, channel):
    m = add()
    feed(engine, db, m, time.time() - 600, [OK, BAD, BAD, OK])
    assert reload(db, m)["status"] == "up" and not channel() and not db.all("SELECT * FROM outages")


def test_uptime_counts_time_not_checks(engine, db, add):
    m, noon = add(), dt.datetime(2026, 3, 10, 12, tzinfo=dt.timezone.utc).timestamp()
    feed(engine, db, m, noon, [OK, BAD], 60)
    feed(engine, db, m, noon + 90, [OK])
    row = db.one("SELECT * FROM uptime")
    assert (row["up_s"], row["down_s"], row["checks"], row["failed"]) == (60, 30, 3, 1)


def test_uptime_is_split_at_midnight_and_ignores_gaps(engine, db, add):
    db.set(timezone="Europe/London")
    m, midnight = add(), dt.datetime(2026, 7, 9, 23, tzinfo=dt.timezone.utc).timestamp()      # 00:00 in London (summer time)
    feed(engine, db, m, midnight - 60, [OK, OK], 120)
    assert [(r["day"], r["up_s"]) for r in db.all("SELECT * FROM uptime ORDER BY day")] == [("2026-07-09", 60), ("2026-07-10", 60)]
    feed(engine, db, m, midnight + 7200, [OK])        # the app was off for two hours
    assert db.one("SELECT sum(up_s) FROM uptime")[0] == 120


def test_own_connection_down_blames_nobody(engine, db, add, site, channel, monkeypatch):
    m = add(url=site.url)
    site.status = 500
    monkeypatch.setattr(net, "online", lambda targets=None: False)
    for i in range(5):
        engine._online = (0, True)
        engine.run_check(m["id"])
    assert reload(db, m)["status"] == "new" and not channel() and engine.offline
    monkeypatch.setattr(net, "online", lambda targets=None: True)
    engine._online = (0, True)
    engine.run_check(m["id"])
    assert reload(db, m)["fails"] == 1 and not engine.offline


def test_tick_follows_the_interval(engine, db, add, site, monkeypatch):
    m, seen = add(url=site.url, interval_s=300), []
    monkeypatch.setattr(engine, "_daily", lambda now: None)
    monkeypatch.setattr(engine, "run_check", lambda i: seen.append(i))
    now = time.time()
    engine.tick(now)
    db.run("UPDATE monitors SET last_check=?, status='up'", (now,))
    engine.tick(now + 299)
    assert len(seen) == 1
    engine.tick(now + 300)
    assert len(seen) == 2
    for n, status in enumerate(("pending", "down"), 3):         # quicker until it works again, so the end of an outage is known well
        db.run("UPDATE monitors SET status=?", (status,))
        engine.tick(now + 29)
        assert len(seen) == n - 1
        engine.tick(now + 31)
        assert len(seen) == n
    engine.set_state(m["id"], "paused")
    engine.tick(now + 9999)
    assert len(seen) == 4 and engine.healthy()


def test_pause_closes_the_outage_and_ignores_late_results(engine, db, add, channel):
    m, t = add(), time.time() - 300
    feed(engine, db, m, t, [BAD, BAD, BAD])
    seen = reload(db, m)
    engine.set_state(m["id"], "paused")
    engine.record(seen, *OK)            # this check started before the pause
    assert reload(db, m)["last_check"] is None and db.one("SELECT note FROM outages WHERE ended IS NOT NULL")[0] == "paused"
    assert len(channel()) == 1
    engine.set_state(m["id"], "active")
    engine.record(seen, *OK)            # and one that is even older than the resume
    assert reload(db, m)["status"] == "new"


def test_job_reports(engine, db, add, channel):
    m = add("push", name="Backup", interval_s=3600)
    assert not engine.report("wrong", True, "")
    assert engine.report(m["token"], True, "fine", 12.5, {"Size": "4 GB"})
    assert reload(db, m)["status"] == "up" and json.loads(reload(db, m)["details"]) == {"Size": "4 GB"}
    engine.report(m["token"], False, "disk full")
    assert channel()[0]["title"] == "DOWN: Backup" and "disk full" in channel()[0]["body"]
    engine.report(m["token"], True, "")
    assert channel()[1]["title"] == "UP: Backup"
    now = time.time()
    engine._overdue_reports(now + 3500)
    assert reload(db, m)["status"] == "up"
    engine._overdue_reports(now + 3700)
    engine._overdue_reports(now + 3800)
    assert [x["body"] for x in channel()[2:]] == ["No report for more than 1 h 0 min"]


def test_a_job_that_never_reports_is_noticed(engine, db, add, channel):
    add("push", interval_s=3600)
    engine._overdue_reports(time.time() + 3601)
    assert len(channel()) == 1


def test_late_report_counts_the_silence_as_down(engine, db, add):
    m, noon = add("push", interval_s=3600), dt.datetime(2026, 3, 10, 12, tzinfo=dt.timezone.utc).timestamp()
    engine.record(m, *OK, now=noon, instant=True)
    engine.record(reload(db, m), *OK, now=noon + 5400, instant=True)
    row = db.one("SELECT * FROM uptime")
    assert (row["up_s"], row["down_s"]) == (3600, 1800)


def run_daily(engine, db, m, monkeypatch, record, scheduled=True, day=None):
    monkeypatch.setattr(health, "collect", lambda *a, **k: json.loads(json.dumps(record)))
    if day:
        monkeypatch.setattr(db, "day", lambda ts=None: day)
    engine.run_daily(m["id"], scheduled)


def test_daily_check_alerts(engine, db, add, channel, monkeypatch):
    m, good = add(), {"http": {"status": 200, "spam_words": 0, "sec_headers": 5}, "tls_days": 60, "domain_days": 200}
    run_daily(engine, db, m, monkeypatch, good, day="2026-05-01")
    assert not channel()
    run_daily(engine, db, m, monkeypatch, {**good, "tls_days": 9}, day="2026-05-02")
    assert channel()[0]["title"] == "WARNING: example.com" and "SSL certificate expires in 9 days" in channel()[0]["body"]
    run_daily(engine, db, m, monkeypatch, {**good, "tls_days": 9}, scheduled=False)
    assert len(channel()) == 1          # "Check now" does not repeat a known problem
    run_daily(engine, db, m, monkeypatch, {**good, "tls_days": 9, "domain_days": 5}, scheduled=False)
    assert len(channel()) == 2          # but a new one is sent
    run_daily(engine, db, m, monkeypatch, {**good, "tls_days": 8, "domain_days": 5}, day="2026-05-03")
    assert len(channel()) == 3          # and the daily run repeats what is still open
    run_daily(engine, db, m, monkeypatch, good, day="2026-05-04")
    assert channel()[3]["title"] == "SOLVED: example.com" and channel()[3]["body"].splitlines() == ["- Domain name expires very soon", "- SSL certificate expires soon"]


def test_wordpress_silence_is_not_good_news(engine, db, add, channel, monkeypatch):
    m = add(source="plugin", secret="s" * 40)
    run_daily(engine, db, m, monkeypatch, {"http": {"status": 200}, "wp": {"core_checksums_ok": False}}, day="2026-05-01")
    run_daily(engine, db, m, monkeypatch, {"http": {"status": 200}, "plugin_error": "WordPress plugin: HTTP 500"}, day="2026-05-02")
    assert [p[0] for p in json.loads(reload(db, m)["problems"])] == ["core-files", "no-data"]
    assert "SOLVED" not in channel()[-1]["title"]


def test_daily_runs_once_a_day_at_the_right_time(engine, db, add, monkeypatch):
    db.set(timezone="Europe/London", daily_time="06:30")
    m, runs = add(), []
    monkeypatch.setattr(engine, "run_daily", lambda i, scheduled: runs.append(scheduled))
    at = lambda h, mi, d=10: dt.datetime(2026, 7, d, h, mi, tzinfo=db.tz()).timestamp()
    engine._daily(at(3, 0))
    assert runs == [True]               # a new website does not wait until morning
    db.run("INSERT INTO daily VALUES (?, '2026-07-09', '{}')", (m["id"],))
    engine._daily(at(6, 29))
    assert len(runs) == 1
    engine._daily(at(6, 30))
    assert len(runs) == 2
    db.run("INSERT INTO daily VALUES (?, '2026-07-10', '{}')", (m["id"],))
    engine._daily(at(18, 0))
    assert len(runs) == 2
    engine._daily(at(15, 0, 11))        # the server was off in the morning
    assert len(runs) == 3
    engine.forced.add(m["id"])
    engine._daily(at(18, 0))
    assert runs[-1] is False and not engine.forced


def test_a_crash_in_a_check_does_not_stop_the_rest(engine, db, add, monkeypatch, capsys):
    m = add()
    monkeypatch.setattr(engine, "run_daily", lambda *a: 1 / 0)
    engine._daily(time.time())
    assert not engine.running_daily and engine.hold[("daily", m["id"])] > time.time()
    assert "ZeroDivisionError" in capsys.readouterr().err


def test_24_hour_uptime(engine, db, add):
    m, now = add(), time.time()
    for ago, ok in ((400, 1), (300, 0), (200, 1), (100, 1), (0, 1)):
        db.run("INSERT INTO checks VALUES (?, ?, ?, 50, '')", (m["id"], now - ago, ok))
    assert engine.last_24h(m["id"], now) == (75.0, 50)


def test_watchdog(engine, db, site, monkeypatch):
    import shutil
    monkeypatch.setattr(shutil, "disk_usage", lambda p: type("D", (), {"used": 95e9, "total": 200e9}))
    engine.ping_watchdog(site.url + "abc")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: type("D", (), {"used": 95e9, "total": 96e9}))
    engine.ping_watchdog(site.url + "abc")
    assert [s[1] for s in site.seen] == ["/abc", "/abc/fail"] and site.seen[1][3] == b"Disk is 99% full"


def test_durations():
    assert [duration(s) for s in (5, 60, 3700, 90000)] == ["5 s", "1 min", "1 h 1 min", "1 d 1 h"]


def test_ssh_key(engine):
    key = engine.public_key()
    assert key.startswith("ssh-ed25519 ") and engine.public_key() == key


def test_one_broken_part_does_not_stop_the_others(engine, db, site, browser, add, monkeypatch):
    done = []
    monkeypatch.setattr(engine, "_daily", lambda now: 1 / 0)
    monkeypatch.setattr(engine, "_month_end", done.append)
    db.set(watchdog_url=site.url + "ping")
    engine.tick()
    assert done and engine.healthy() and not engine.failing() and [r[1] for r in site.seen] == ["/ping"]        # once can be bad luck
    engine.broken["daily check"] -= 121
    engine.last_watchdog = 0
    engine.tick()
    assert engine.failing() == ["daily check"] and not engine.healthy()
    assert site.seen[-1][1] == "/ping/fail" and site.seen[-1][3] == b"Not working: daily check"
    add()
    assert "Not working: daily check" in browser.text("/") and "not working: daily check" in browser.text("/this-monitor")
    monkeypatch.setattr(engine, "_daily", lambda now: None)
    engine.tick()
    assert engine.healthy()


def test_a_hanging_check_does_not_count_against_the_limit():
    room, inside, most, end = Room(2, slow=0.2), [], [], threading.Event()

    def quick():
        with room:
            inside.append(1)
            most.append(len(inside))
            time.sleep(0.02)
            inside.pop()

    def hang():
        with room:
            end.wait(10)
    stuck = [threading.Thread(target=hang) for _ in range(5)]
    started = time.monotonic()
    for t in stuck:
        t.start()
    time.sleep(0.05)
    work = [threading.Thread(target=quick) for _ in range(20)]
    for t in work:
        t.start()
    for t in work:
        t.join(8)
    took = time.monotonic() - started
    assert len(most) == 20 and max(most) <= 2 and 0.2 < took < 5        # all done while the five still hang
    end.set()
    for t in stuck:
        t.join(5)
    assert not room.began


def test_what_does_not_work_waits_in_its_own_queue(db, add, tmp_path):
    engine, seen = Engine(db, str(tmp_path)), []
    engine._submit = lambda pool, busy, key, *_: seen.append((key, {engine.again: "again", engine.checks: "checks", engine.parts: "files"}[pool]))
    good, bad, page = add(), add(url="https://bad.example"), add(url="https://page.example")
    db.run("UPDATE monitors SET status='up'")
    db.run("UPDATE monitors SET status='down' WHERE id=?", (bad["id"],))
    db.run("UPDATE monitors SET pages='[{\"url\": \"https://page.example/a\", \"text\": \"\"}]' WHERE id=?", (page["id"],))
    engine._checks(time.time())
    assert sorted(seen) == [(("files", good["id"]), "files"), (("files", page["id"]), "files"), (("pages", page["id"]), "again"), (("up", good["id"]), "checks"), (("up", bad["id"]), "again"), (("up", page["id"]), "checks")]
    engine.stop()


def test_only_one_thread_asks_if_we_are_online(db, tmp_path, monkeypatch):
    engine, asked = Engine(db, str(tmp_path)), []
    monkeypatch.setattr(net, "online", lambda targets=None: asked.append(1) or time.sleep(0.1) or True)
    engine._online = (0.0, True)
    threads = [threading.Thread(target=engine.online) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert len(asked) == 1
    engine.stop()
