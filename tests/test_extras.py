"""Important pages, the test email, planned maintenance."""
import datetime as dt
import imaplib
import json
import re
import socketserver
import threading
import time

import pytest
from test_engine import BAD, OK, feed, reload
from test_users import person, world  # noqa: F401

from sitewatchboard import forms, health, mailbox, maintenance, net


def problems(db):
    return [p[0] for p in json.loads(db.one("SELECT problems FROM monitors ORDER BY id")[0])]


# ---------- important pages ----------
def test_important_pages(engine, db, add, site, browser, channel):
    m = add(url=site.url, name="My-shop", pages="/checkout/ Place order\n\n/about/")
    assert json.loads(m["pages"]) == [{"url": site.url + "checkout/", "text": "Place order"}, {"url": site.url + "about/", "text": ""}]
    site.routes["/checkout/"] = lambda h, b: (200, {}, b"Place order")
    assert "Not checked yet" in browser.text(f"/monitors/{m['id']}")
    engine.run_pages(m["id"])
    assert "Not checked yet" not in browser.text(f"/monitors/{m['id']}") and not channel()
    site.routes["/checkout/"] = lambda h, b: (200, {}, b"Your basket is empty")
    engine.run_pages(m["id"])
    engine.run_pages(m["id"])
    assert not channel() and engine.next_pages[m["id"]] < time.time() + 31
    engine.run_pages(m["id"])
    engine.run_pages(m["id"])
    assert [x["title"] for x in channel()] == ["PAGE DOWN: My-shop"] and "checkout/" in channel()[0]["body"] and "Place order" in channel()[0]["body"]
    page = browser.text("/")
    assert "Nothing else. What is down" in page and "Nothing needs attention" not in page
    assert "Page down" in page and "Down now" in page and "checkout/" in page and reload(db, m)["status"] != "down"
    browser.post("/acknowledge", {"target": f"m{m['id']}", "code": f"page:{site.url}checkout/", "action": "add"})
    assert "Down now" not in browser.text("/")
    site.routes["/checkout/"] = lambda h, b: (200, {}, b"Place order")
    engine.run_pages(m["id"])
    assert channel()[-1]["title"] == "PAGE UP: My-shop" and json.loads(reload(db, m)["acks"]) == {} and len(channel()) == 2


def test_reminder_for_a_page(engine, db, add, site, channel, monkeypatch):
    m = add(url=site.url, pages="/a/")
    site.status, start = 500, time.time()
    for after in (0, 30, 60, 90, 3600, 60 + 6 * 3600, 90 + 6 * 3600):
        monkeypatch.setattr(time, "time", lambda after=after: start + after)
        engine.run_pages(m["id"])
    assert [x["title"].split(":")[0] for x in channel()] == ["PAGE DOWN", "PAGE STILL DOWN"]


def test_pages_wait_for_the_website_and_the_connection(engine, db, add, site, channel, monkeypatch):
    m, seen = add(url=site.url, pages="/a/"), []
    monkeypatch.setattr(engine, "run_check", lambda i: None)
    monkeypatch.setattr(engine, "_daily", lambda now: None)
    monkeypatch.setattr(engine, "_links", lambda now: None)
    monkeypatch.setattr(engine, "run_pages", lambda i, real=engine.run_pages: seen.append(i) or real(i))
    now = time.time()
    for status, times in (("down", 0), ("up", 1), ("up", 1)):
        db.run("UPDATE monitors SET status=?", (status,))
        engine.tick(now)
        assert len(seen) == times
    engine.tick(now + 901)
    assert len(seen) == 2
    site.status = 500
    monkeypatch.setattr(net, "online", lambda targets=None: False)
    engine._online = (0, True)
    for _ in range(4):
        engine.run_pages(m["id"])
    assert not channel()


@pytest.mark.parametrize("data, message", [({"pages": "\n".join(f"/{i}" for i in range(11))}, "At most 10"), ({"pages": "ftp://a.example/"}, "https://"), ({"contact_page": "javascript:alert(1)"}, "not valid")])
def test_wrong_pages(db, add, data, message):
    with pytest.raises(forms.FormError, match=message):
        add(**data)


def test_pages_are_tried_before_saving(browser, db, site):
    site.routes["/contact/"] = lambda h, b: (200, {}, b"<h1>No form</h1>")
    data = {"url": site.url, "name": "Shop", "source": "none", "interval_s": "300", "measures": "1", "measure-form": "on"}
    site.routes["/gone/"] = lambda h, b: (404, {}, b"")
    page = browser.post("/monitors/new", {**data, "pages": "/gone/"}).get_data(as_text=True)
    assert "/gone/: HTTP 404" in page and ">/gone/</textarea>" in page and not db.one("SELECT 1 FROM monitors")
    assert "contact form is missing" in browser.post("/monitors/new", {**data, "contact_page": "/contact/"}).get_data(as_text=True)
    assert "Added" in browser.post("/monitors/new", {**data, "contact_page": "/contact/", "anyway": "1"}).get_data(as_text=True)
    m = db.one("SELECT * FROM monitors")
    assert m["contact_page"] == site.url + "contact/"
    seen = len(site.seen)
    assert "Saved" in browser.post(f"/monitors/{m['id']}/edit", {**data, "contact_page": m["contact_page"]}).get_data(as_text=True) and len([s for s in site.seen[seen:] if "contact" in s[1]]) == 0


def test_limited_people_cannot_change_pages(person, world, db):  # noqa: F811
    db.run("UPDATE monitors SET pages='[{\"url\": \"https://mine.example/a\", \"text\": \"\"}]', contact_page='https://mine.example/c', mail_test=1, source='plugin', secret=? WHERE id=?", ("s" * 40, world["mine"]))
    b = person(monitor=[world["mine"]], may=["edit", "check"])
    before = db.one("SELECT * FROM monitors WHERE id=?", (world["mine"],))
    b.post(f"/monitors/{world['mine']}/edit", {"name": "New-name", "interval_s": "600", "pages": "http://127.0.0.1/", "contact_page": "http://127.0.0.1/", "anyway": "1"})
    after = db.one("SELECT * FROM monitors WHERE id=?", (world["mine"],))
    assert after["name"] == "New-name" and all(after[k] == before[k] for k in ("pages", "contact_page", "mail_test", "secret", "backup_id"))
    assert b.get("/maintenance").status_code == 404 and b.get("/settings/mailbox").status_code == 404
    assert b.post(f"/monitors/{world['mine']}/mail").status_code == 404 and b.post(f"/monitors/{world['mine']}/links").status_code == 200


# ---------- the contact form in the daily check ----------
def test_a_missing_form_is_told(engine, db, add, site, channel, monkeypatch):
    m = add(url=site.url, contact_page="/contact/")
    for name in ("domain_days", "mail_records", "blacklist"):
        monkeypatch.setattr(health, name, lambda *a: {} if name != "domain_days" else None)
    site.routes["/contact/"] = lambda h, b: (200, {}, b"<form><textarea></textarea></form>")
    engine.run_daily(m["id"])
    assert "form" not in problems(db)
    site.routes["/contact/"] = lambda h, b: (200, {}, b"[contact-form]")
    engine.run_daily(m["id"], False)
    assert "form" in problems(db) and "contact form is missing" in channel()[-1]["body"]


# ---------- the test email ----------
class Mailbox(socketserver.StreamRequestHandler):
    """A small IMAP server."""
    folders, password, marked = {}, "right", []

    def handle(self):
        say = lambda text: self.wfile.write(text.encode() + b"\r\n")
        say("* OK ready")
        chosen = None
        while line := self.rfile.readline().decode().strip():
            tag, command, *rest = line.split(" ", 2)
            rest, command = rest[0] if rest else "", command.upper()
            if command == "CAPABILITY":
                say("* CAPABILITY IMAP4rev1 UIDPLUS")
            elif command == "LOGIN" and self.password not in rest:
                say(f"{tag} NO [AUTHENTICATIONFAILED] Wrong password")
                continue
            elif command == "LIST":
                say('* LIST (\\HasNoChildren) "/" INBOX')
                say('* LIST (\\HasNoChildren \\Junk) "/" "Spam mails"')
                say('* LIST (\\Noselect) "/" "Junk"')
            elif command == "SELECT":
                chosen = rest.strip('"')
                say("* 1 EXISTS")
            elif command == "UID" and rest.startswith("SEARCH"):
                code = re.search(r'"(\w+)"', rest)[1]
                say("* SEARCH" + "".join(f" {i}" for i, subject in enumerate(self.folders.get(chosen, []), 1) if code in subject))
            elif command == "UID":
                self.marked.append((chosen, rest))
            elif command == "LOGOUT":
                say("* BYE")
            say(f"{tag} OK done")


@pytest.fixture
def box(monkeypatch):
    monkeypatch.setenv("SWB_ALLOW_PRIVATE", "1")
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Mailbox)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()

    class Plain(imaplib.IMAP4):             # the same without SSL
        def _create_socket(self, timeout):
            return net.connect(self.host, self.port, timeout or 20)
    monkeypatch.setattr(mailbox, "Client", Plain)
    Mailbox.folders, Mailbox.marked = {"INBOX": ["Hello"], "Spam mails": []}, []
    yield {"address": "box@example.com", "host": "127.0.0.1", "port": server.server_address[1], "user": "box", "password": "right"}
    server.shutdown()
    server.server_close()


def test_mailbox(box):
    Mailbox.folders = {"INBOX": ["Hello", "SiteWatchBoard test aaaa"], "Spam mails": ["SiteWatchBoard test bbbb"]}
    assert mailbox.look(box, ["aaaa", "bbbb", "cccc"]) == {"aaaa": "inbox", "bbbb": "spam"}
    assert {(folder, what.split()[1]) for folder, what in Mailbox.marked} == {("INBOX", "2"), ("Spam mails", "1")}      # only our own emails
    assert mailbox.look(box) == {}
    with pytest.raises(net.NetError, match="Wrong password"):
        mailbox.look({**box, "password": "wrong"})
    with pytest.raises(net.NetError, match="refused"):
        mailbox.look({**box, "port": 1})
    with pytest.raises(net.NetError):
        mailbox.look({**box, "password": "pässword"})


@pytest.fixture
def mailing(engine, db, add, box, monkeypatch):
    """A website with the test email switched on. `sent`: the codes it was asked to send."""
    m, sent = add(source="plugin", secret="s" * 40, mail_test="on"), []
    db.set(mailbox=box)
    db.run("UPDATE monitors SET status='up'")
    db.run("INSERT INTO daily VALUES (?, ?, ?)", (m["id"], db.day(), json.dumps({"http": {"status": 200}})))
    answer = {"problem": ""}
    monkeypatch.setattr(health, "send_test_email", lambda url, secret, address, code: sent.append(code) or answer["problem"])

    def run(now):
        monkeypatch.setattr(time, "time", lambda: now)
        engine.last_mailbox = 0
        engine._mail_tests(now)
        return (engine.result(m["id"], "mail")[0] or {}).get("result")
    return m, sent, answer, run


def test_the_test_email_arrives(mailing, engine, db, browser):
    m, sent, _, run = mailing
    now = time.time()
    assert run(now) is None and len(sent) == 1
    assert run(now + 60) is None and len(sent) == 1
    Mailbox.folders["INBOX"].append(f"SiteWatchBoard test {sent[0]}")
    assert run(now + 120) == {"state": "inbox", "why": "", "fails": 0, "at": now + 120, "seconds": 120}
    assert "arrived after 2 min" in browser.text(f"/monitors/{m['id']}") and problems(db) == []
    run(now + 5 * 86400)
    assert len(sent) == 1
    run(now + 8 * 86400)
    assert len(sent) == 2
    Mailbox.folders["Spam mails"].append(f"SiteWatchBoard test {sent[1]}")
    assert run(now + 8 * 86400 + 60)["state"] == "spam" and problems(db) == ["mail-spam"]


def test_a_lost_email_is_sent_again_before_the_alert(mailing, db, channel):
    _, sent, _, run = mailing
    now = time.time()
    run(now)
    assert run(now + 3601)["fails"] == 1 and problems(db) == [] and len(sent) == 1
    run(now + 7300)
    assert len(sent) == 2
    assert run(now + 11000)["fails"] == 2 and problems(db) == ["mail-lost"] and "did not arrive" in channel()[-1]["body"]
    run(now + 3 * 86400)
    Mailbox.folders["INBOX"].append(f"SiteWatchBoard test {sent[2]}")
    assert run(now + 3 * 86400 + 60)["fails"] == 0 and problems(db) == [] and channel()[-1]["event"] == "solved"


def test_a_website_deleted_while_its_email_is_on_the_way(mailing, engine, db, monkeypatch):
    m, sent, _, run = mailing
    now = time.time()
    run(now)
    gone = lambda *a: db.run("DELETE FROM monitors WHERE id=?", (m["id"],)) and None or {sent[0]: "inbox"}
    monkeypatch.setattr(mailbox, "look", gone)
    engine.run_mailbox()
    assert not db.one("SELECT 1 FROM results")


def test_switched_off_while_the_email_is_on_the_way(mailing, engine, db, monkeypatch):
    m, _, _, _ = mailing
    monkeypatch.setattr(health, "send_test_email", lambda *a: db.run("UPDATE monitors SET mail_test=0") and None or "")
    engine.run_mail_test(m["id"])
    assert not db.one("SELECT 1 FROM results")


def test_a_website_that_cannot_send(mailing, engine, db):
    _, sent, answer, run = mailing
    now, answer["problem"] = time.time(), "SMTP connect() failed"
    assert run(now)["state"] == "not sent"
    run(now + 3601)
    assert "SMTP connect() failed" in db.one("SELECT problems FROM monitors")[0]
    db.run("UPDATE monitors SET mail_test=0")           # switched off: the old result must not stay as an alert
    assert "mail_test" not in engine.stored(db.one("SELECT id FROM monitors")[0])


def test_a_closed_mailbox_blames_nobody(mailing, db, browser):
    _, sent, _, run = mailing
    now = time.time()
    db.set(mailbox={**db.get("mailbox"), "password": "wrong"})
    run(now)
    run(now + 3700)
    assert run(now + 3800) is None and problems(db) == [] and "The test mailbox does not open" in browser.text("/")


def test_what_the_plugin_is_asked(site):
    import hashlib
    import hmac
    route = "/wp-json/sitewatchboard/v1/mail-test"
    site.routes[route] = lambda h, b: (200, {}, b'{"sent": true, "error": ""}')
    assert health.send_test_email(site.url, "k" * 32, "box@example.com", "ab" * 8) == ""
    _, _, headers, body = site.seen[-1]
    assert json.loads(body) == {"to": "box@example.com", "code": "ab" * 8}
    assert headers["X-SWB-Sig"] == hmac.new(b"k" * 32, f"{headers['X-SWB-Time']}\nPOST\n/sitewatchboard/v1/mail-test\n".encode() + body, hashlib.sha256).hexdigest()
    site.routes[route] = lambda h, b: (200, {}, b'{"sent": false, "error": "no\\nserver"}')
    assert health.send_test_email(site.url, "k" * 32, "a@b.example", "ab" * 8) == "no server"
    site.routes[route] = lambda h, b: (404, {}, b"")
    site.status = 404
    assert "1.2.0 or newer" in health.send_test_email(site.url, "k" * 32, "a@b.example", "ab" * 8)
    for nonsense in (b"[]", b"{}", b'{"sent": 1}', b"[" * 100000):
        site.routes[route] = lambda h, b, n=nonsense: (200, {}, n)
        assert health.send_test_email(site.url, "k" * 32, "a@b.example", "ab" * 8)


def test_mailbox_page(browser, db, box):
    form = {**box, "port": str(box["port"])}
    assert "Wrong password" in browser.post("/settings/mailbox", {**form, "password": "wrong"}).get_data(as_text=True) and not db.get("mailbox")
    page = browser.post("/settings/mailbox", form).get_data(as_text=True)
    assert "The mailbox opens" in page and db.get("mailbox")["password"] == "right" and 'value="right"' not in page
    browser.post("/settings/mailbox", {**form, "password": "", "address": "other@example.com"})
    assert db.get("mailbox")["address"] == "other@example.com" and db.get("mailbox")["password"] == "right"
    assert "Password is missing" in browser.post("/settings/mailbox", {**form, "password": "", "host": "imap.example.com"}).get_data(as_text=True)
    browser.post("/settings/mailbox", {"action": "remove"})
    assert db.get("mailbox") == {}


# ---------- planned maintenance ----------
def plan(db, starts, ends, repeat="", **scope):
    db.run("INSERT INTO maintenance (starts, ends, repeat, group_id, monitor_id) VALUES (?, ?, ?, ?, ?)", (starts, ends, repeat, scope.get("group_id"), scope.get("monitor_id")))


def test_no_alarm_and_no_downtime_during_the_work(engine, db, add, channel):
    m, noon = add(name="My-shop"), dt.datetime(2026, 3, 10, 12, tzinfo=dt.timezone.utc).timestamp()
    plan(db, noon + 60, noon + 660)
    feed(engine, db, m, noon, [OK] + [BAD] * 21, 30)
    row = reload(db, m)
    assert row["status"] == "up" and row["last_msg"] == "Maintenance: HTTP 500" and not channel() and not db.all("SELECT * FROM outages")
    up = db.one("SELECT * FROM uptime")
    assert (up["checks"], up["failed"], up["down_s"]) == (2, 1, 0)          # the failure before the work
    feed(engine, db, m, noon + 660, [BAD, BAD, BAD])
    assert [x["title"] for x in channel()] == ["DOWN: My-shop"] and db.one("SELECT started FROM outages")[0] == noon + 660


def test_a_running_alarm_is_quiet_during_the_work(engine, db, add, channel):
    m, t = add(), time.time() - 100000
    feed(engine, db, m, t, [BAD, BAD, BAD])
    plan(db, t + 100, t + 40000, monitor_id=m["id"])
    engine._reminders(t + 30000)
    assert len(channel()) == 1
    feed(engine, db, m, t + 30000, [OK])
    assert channel()[-1]["title"].startswith("UP")


def test_jobs_and_pages_and_daily_checks_rest_too(engine, db, add, site, channel, monkeypatch):
    now = time.time()
    m, job = add(url=site.url, pages="/a/"), add("push", name="Backup", interval_s=3600)
    plan(db, now - 60, now + 9000)
    engine._overdue_reports(now + 4000)
    engine.report(job["token"], False, "disk full")
    site.status = 500
    for _ in range(4):
        engine.run_pages(m["id"])
    runs = []
    monkeypatch.setattr(engine, "run_daily", lambda i, scheduled: runs.append(scheduled))
    engine._daily(now)
    assert not channel() and not runs and reload(db, job)["status"] != "down"
    engine.forced.add(m["id"])
    engine._daily(now)
    assert runs == [False]                      # "Check now" still works
    engine._overdue_reports(now + 9001)
    assert len(channel()) == 1


def test_who_is_covered(db, add):
    forms.add_group(db, "Mine")
    a, b, now = add(url="https://a.example", group_id=1), add(url="https://b.example"), time.time()
    plan(db, now - 10, now + 10, group_id=1)
    assert maintenance.current(db, a, now) == now + 10 and maintenance.current(db, b, now) is None and maintenance.current(db, a, now + 10) is None
    plan(db, now - 10, now + 50)
    assert maintenance.current(db, a, now) == now + 50 and maintenance.seconds(db, a, now - 100, now + 1000) == 60 and maintenance.seconds(db, a, now, now + 20) == 20


def test_repeated_work_keeps_its_clock_time(db, add):
    db.set(timezone="Europe/London")
    m, at = add(), lambda month, day, hour, minute=0: dt.datetime(2026, month, day, hour, minute, tzinfo=db.tz()).timestamp()
    plan(db, at(3, 1, 23, 30), at(3, 1, 23, 30) + 3600, "daily")
    for month, day in ((3, 10), (7, 10), (12, 1)):
        assert maintenance.current(db, m, at(month, day, 23, 45)) and maintenance.current(db, m, at(month, day, 0, 15)) == at(month, day, 0, 30) and not maintenance.current(db, m, at(month, day, 1)), month
    assert not maintenance.current(db, m, at(3, 1, 0, 15))          # before the first time
    db.run("DELETE FROM maintenance")
    plan(db, at(3, 1, 2), at(3, 1, 4), "weekly")                    # a Sunday
    assert maintenance.current(db, m, at(7, 5, 3)) == at(7, 5, 4) and not maintenance.current(db, m, at(7, 6, 3))
    w = db.one("SELECT * FROM maintenance")
    assert maintenance.next_time(w, db.tz(), at(7, 6, 3)) == (at(7, 12, 2), at(7, 12, 4)) and maintenance.seconds(db, m, at(6, 1, 0), at(7, 1, 0)) == 4 * 7200


def test_maintenance_page(browser, db, add, engine):
    m = add(name="My-shop")
    db.run("UPDATE monitors SET status='up', last_check=?, last_ok=NULL", (time.time(),))
    job = add("push", name="Backup")
    for page in (browser.text(f"/monitors/{m['id']}/detail"), browser.text(f"/monitors/{m['id']}")):
        assert page.count(f'<a class="btn" href="/maintenance?monitor={m["id"]}">Maintenance</a>') == 1 == page.count(f'<a class="btn" href="/monitors/{m["id"]}/report">Report</a>')
    page = browser.text(f"/monitors/{job['id']}")
    assert f"/maintenance?monitor={job['id']}" in page and ">Report</a>" not in page
    db.run("DELETE FROM monitors WHERE id=?", (job["id"],))
    assert f'value="m{m["id"]}" selected' in browser.text(f"/maintenance?monitor={m['id']}")
    form = {"scope": f"m{m['id']}", "when": "now", "minutes": "60", "repeat": "", "note": "New server"}
    page = browser.post("/maintenance", form).get_data(as_text=True)
    assert "Now, until" in page and "New server" in page
    board = browser.text("/")
    assert "Maintenance until" in board and "MAINTENANCE" in board and "1 in maintenance" in board and "Maintenance until" in browser.text(f"/monitors/{m['id']}")
    browser.post("/maintenance/1/end")
    assert "MAINTENANCE" not in browser.text("/") and "<summary>Over</summary>" in browser.text("/maintenance")
    db.set(timezone="Europe/London")
    summer = f"{dt.date.today().year + (dt.date.today().month > 6)}-07-01T22:00"
    if summer < dt.date.today().isoformat():
        pytest.skip("no July in the next 12 months")
    browser.post("/maintenance", {**form, "scope": "", "when": "later", "start": summer, "repeat": "weekly"})
    w = db.one("SELECT * FROM maintenance WHERE repeat='weekly'")
    assert dt.datetime.fromtimestamp(w["starts"], dt.timezone.utc).hour == 21 and w["monitor_id"] is None
    browser.post(f"/maintenance/{w['id']}/end")
    assert not db.one("SELECT 1 FROM maintenance WHERE repeat='weekly'")
    for bad in ({"minutes": "5"}, {"minutes": "1440", "repeat": "daily"}, {"when": "later", "start": "x"}, {"when": "later", "start": "2020-01-01T10:00"}, {"scope": "m99"}, {"scope": "x1"}, {"repeat": "yearly"}):
        browser.post("/maintenance", {**form, **bad})
    assert db.one("SELECT count(*) FROM maintenance")[0] == 1
    assert browser.post("/maintenance/99/end").status_code == 404
