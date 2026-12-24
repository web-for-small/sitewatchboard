import io
import json
import re
import zipfile

import pytest
from conftest import CODE, SETUP, Browser

from sitewatchboard import forms
from sitewatchboard.web import create_app

USER = "SELECT * FROM users"
PAGES = ["/account", "/users", "/users/new", "/", "/monitors/new", "/monitors/new?kind=push", "/monitors/new?kind=port", "/alerts", "/alerts/new", "/alerts/down/edit", "/alerts/tls/edit", "/notifications", "/notifications/new", "/notifications/new?type=ntfy", "/notifications/new?type=email", "/notifications/new?type=webhook", "/hosting", "/hosting/new", "/archive", "/settings"]


def one(db, sql="SELECT * FROM monitors ORDER BY id DESC"):
    return db.one(sql)


# ---------- first start and login ----------
def test_nothing_is_open_before_setup(app):
    b = Browser(app)
    for page in PAGES:
        assert b.get(page).location == "/setup"
    assert "setup code is wrong" in b.post("/setup", {**SETUP, "code": "WRONG"}).get_data(as_text=True)
    for bad in ({"password": "short", "repeat": "short"}, {"repeat": "different"}, {"timezone": "../etc/passwd"}, {"username": " "}):
        b.post("/setup", {**SETUP, **bad})
        assert b.get("/").location == "/setup"


def test_setup_code_cannot_be_guessed(app):
    b = Browser(app)
    for _ in range(10):
        b.post("/setup", {**SETUP, "code": "AAAA"})
    assert "Too many wrong codes" in b.post("/setup", SETUP).get_data(as_text=True)


def test_setup_works_once(app, browser, db):
    assert one(db, USER)["username"] == "anna" and "correct horse" not in one(db, USER)["password_hash"]
    other = Browser(app)
    assert other.get("/setup").location == "/"
    other.post("/setup", {**SETUP, "username": "eve"})
    assert one(db, USER)["username"] == "anna" and db.one("SELECT count(*) FROM users")[0] == 1


def test_every_page_needs_the_login(app, browser):
    stranger = Browser(app)
    for page in PAGES:
        assert stranger.get(page).location == "/login", page
        assert browser.get(page).status_code == 200, page
    for path in ("/settings/export", "/monitors/1/pause", "/account/password", "/download/site-metrics.php"):
        r = stranger.post(path, follow=False)
        assert r.status_code in (302, 405) and b"sitewatchboard_export" not in r.data


def test_login_logout_and_limit(app, browser):
    b = Browser(app)
    assert "wrong" in b.post("/login", {"username": "anna", "password": "nope"}).get_data(as_text=True)
    assert "Dashboard" in b.post("/login", {"username": "anna", "password": "correct horse"}).get_data(as_text=True)
    b.post("/logout")
    assert b.get("/").location == "/login"
    for _ in range(10):
        b.post("/login", {"username": "anna", "password": "nope"})
    r = b.post("/login", {"username": "anna", "password": "correct horse"})
    assert r.status_code == 429 and b.get("/").location == "/login"


def test_forms_from_other_websites_are_refused(app, browser, db, add):
    m = add()
    r = browser.client.post(f"/monitors/{m['id']}/pause", data={})
    assert r.status_code == 302 and one(db)["state"] == "active"
    browser.client.post(f"/monitors/{m['id']}/pause", data={"csrf": "x"})
    assert one(db)["state"] == "active"


def test_password_change_logs_out_other_devices(app, browser, db):
    other = Browser(app)
    other.post("/login", {"username": "anna", "password": "correct horse"})
    assert other.get("/").status_code == 200
    assert "current password is wrong" in browser.post("/account/password", {"current": "x", "password": "new password 1", "repeat": "new password 1"}).get_data(as_text=True)
    assert "Password changed" in browser.post("/account/password", {"current": "correct horse", "password": "new password 1", "repeat": "new password 1"}).get_data(as_text=True)
    assert other.get("/").location == "/login" and browser.get("/").status_code == 200


def test_security_headers_and_cookie(app, browser):
    r = browser.get("/")
    assert "default-src 'none'" in r.headers["Content-Security-Policy"] and r.headers["Cache-Control"] == "no-store"
    assert not re.search(r"<script(?![^>]*src=)|\son\w+=", r.get_data(as_text=True))
    b = Browser(app)
    plain, secure = b.get("/login").headers["Set-Cookie"], Browser(app).get("/login", base_url="https://board.example").headers["Set-Cookie"]
    assert "HttpOnly" in plain and "SameSite=Lax" in plain and "Secure" not in plain and "Secure" in secure


def test_https_warning(app):
    b = Browser(app)
    assert "not using HTTPS" in b.get("/setup", base_url="http://board.example").get_data(as_text=True)
    for fine in ("https://board.example", "http://192.168.1.5:8080", "http://localhost", "http://[::1]:8080"):
        assert "not using HTTPS" not in b.get("/setup", base_url=fine).get_data(as_text=True)


def test_proxy_headers_only_count_when_configured(db, engine, monkeypatch):
    header = {"X-Forwarded-Proto": "https"}
    assert "Secure" not in Browser(create_app(db, engine, CODE)).get("/setup", headers=header).headers["Set-Cookie"]
    monkeypatch.setenv("SWB_PROXY", "1")
    assert "Secure" in Browser(create_app(db, engine, CODE)).get("/setup", headers=header).headers["Set-Cookie"]


# ---------- websites ----------
def test_add_a_website(browser, db, site):
    page = browser.post("/monitors/new", {"url": site.url, "name": "My shop", "source": "none", "interval_s": "300", "measures": "1", "measure-tls": "on"}).get_data(as_text=True)
    m = one(db)
    assert "My shop answered in" in page and m["status"] == "up" and "tls" not in json.loads(m["skip"]) and {"dmarc", "speed"} <= set(json.loads(m["skip"]))
    assert "My shop" in browser.text("/")
    assert "already monitored as My shop" in browser.post("/monitors/new", {"url": site.url, "source": "none", "interval_s": "300"}).get_data(as_text=True)


def test_a_broken_address_is_shown_before_saving(browser, db, site):
    site.status = 404
    form = {"url": site.url, "name": "Shop <b>", "source": "none", "interval_s": "300", "keyword": "x"}
    page = browser.post("/monitors/new", form).get_data(as_text=True)
    assert "The check failed: HTTP 404" in page and "Save anyway" in page and not one(db) and "Shop &lt;b&gt;" in page
    browser.post("/monitors/new", {**form, "anyway": "1"})
    assert one(db)["name"] == "Shop <b>" and one(db)["status"] == "pending"
    for path in ("/", f"/monitors/{one(db)['id']}"):
        assert "Shop <b>" not in browser.text(path) and "Shop &lt;b&gt;" in browser.text(path)


@pytest.mark.parametrize("bad, message", [({"url": ""}, "Address is missing"), ({"url": "ftp://x.com"}, "must start with"), ({"interval_s": "5"}, "between 60 and 3600"), ({"source": "x"}, "choose one"),
                                          ({"source": "plugin", "secret": "short"}, "at least 32"), ({"source": "ssh"}, "Choose the hosting account"), ({"name": "x" * 81}, "too long")])
def test_wrong_input(browser, db, site, bad, message):
    page = browser.post("/monitors/new", {"url": site.url, "source": "none", "interval_s": "300", **bad}).get_data(as_text=True)
    assert message in page and not one(db)


def test_edit(browser, db, engine, site, add, monkeypatch):
    m = add(url=site.url, name="Old", source="plugin", secret="s" * 40)
    engine.run_check(m["id"])
    page = browser.text(f"/monitors/{m['id']}/edit")
    assert "s" * 40 not in page and "Leave empty to keep it" in page
    form = {"url": site.url, "name": "New", "source": "plugin", "secret": "", "interval_s": "600"}
    browser.post(f"/monitors/{m['id']}/edit", form)
    now = one(db)
    assert (now["name"], now["secret"], now["interval_s"], now["status"]) == ("New", "s" * 40, 600, "up")
    browser.post(f"/monitors/{m['id']}/edit", {**form, "source": "none"})
    assert one(db)["secret"] == ""
    browser.post(f"/monitors/{m['id']}/edit", {**form, "source": "none", "keyword": "Welcome"})
    assert one(db)["keyword"] == "Welcome" and one(db)["status"] == "up"


def test_pause_resume_check_archive_restore_delete(browser, db, site, add):
    m = add(url=site.url, name="Shop")
    act = lambda a, **kw: browser.post(f"/monitors/{m['id']}/{a}", kw).get_data(as_text=True)
    assert "is paused" in act("pause") and one(db)["state"] == "paused" and "PAUSED" in browser.text("/")
    assert "monitored again" in act("resume") and one(db)["status"] == "up"
    assert "Checking now" in act("check")
    assert "history is kept" in act("archive") and "Shop" not in browser.text("/").split("<main")[1].replace("Shop is in the archive", "")
    assert "Shop" in browser.text("/archive") and db.one("SELECT count(*) FROM checks")[0] > 0
    assert browser.get(f"/monitors/{m['id']}/edit").status_code == 404
    assert "is back" in act("restore") and one(db)["state"] == "active"
    assert browser.client.post(f"/monitors/{m['id']}/delete", data={"csrf": browser.token(), "sure": "on"}).status_code == 404    # only from the archive
    act("archive")
    assert "Tick the box" in act("delete") and one(db)
    assert "were deleted" in act("delete", sure="on") and not one(db) and not db.one("SELECT count(*) FROM checks")[0]
    assert browser.get(f"/monitors/{m['id']}").status_code == 404


def test_port(browser, db, site):
    browser.post("/monitors/new?kind=port", {"name": "Server", "host": "127.0.0.1", "port": str(site.port), "interval_s": "300"})
    m = one(db)
    assert m["status"] == "up" and f"127.0.0.1:{site.port}" in browser.text("/") and browser.get(f"/monitors/{m['id']}").status_code == 200
    assert "The check failed" in browser.post("/monitors/new?kind=port", {"name": "Bad", "host": "127.0.0.1", "port": "1", "interval_s": "300"}).get_data(as_text=True)


def test_job_and_reports(app, browser, db):
    page = browser.post("/monitors/new?kind=push", {"name": "Backup", "every": "26", "unit": "hours"}).get_data(as_text=True)
    m = one(db)
    path = f"/api/push/{m['token']}"
    assert m["interval_s"] == 93600 and f"http://localhost{path}" in page
    assert 'value="26"' in browser.text(f"/monitors/{m['id']}/edit")
    c = app.test_client()       # no login
    assert c.get(path + "?status=up&msg=OK&ping=12").json == {"ok": True}
    assert one(db)["status"] == "up" and one(db)["last_ms"] == 12
    assert c.post(path, json={"status": "down", "msg": "full", "details": {"Size": "4 GB", "<i>": "<script>"}}).json == {"ok": True}
    page = browser.text("/")
    assert "4 GB" in page and "<script>" not in page and "full" in page
    assert c.post(path, data={"status": "up"}).json == {"ok": True}
    for wrong in ({"json": [1]}, {"json": {"status": "maybe"}}, {"json": {"details": 5}}):
        assert c.post(path, **wrong).status_code == 400
    assert c.get(path + "?ping=abc").status_code == 200 and c.get(path + "?ping=nan").status_code == 200
    assert c.get("/api/push/unknown").status_code == 404
    for _ in range(60):
        c.get("/api/push/unknown")
    assert c.get("/api/push/unknown").status_code == 429


# ---------- alerts ----------
def test_alert_channels(browser, db, site):
    page = browser.text("/notifications/new?type=ntfy")
    assert re.search(r'name="topic" value="board-[0-9a-f]{16}"', page)
    browser.post("/notifications/new?type=webhook", {"name": "Hook", "severity-critical": "on", "url": site.url, "authorization": "Bearer top-secret"})
    c = one(db, "SELECT * FROM channels")
    page = browser.text(f"/notifications/{c['id']}/edit")
    assert "top-secret" not in page and "Leave empty to keep it" in page
    assert "Test sent" in browser.post(f"/notifications/{c['id']}/test").get_data(as_text=True)
    assert site.seen[-1][2]["Authorization"] == "Bearer top-secret" and json.loads(site.seen[-1][3])["event"] == "test"
    site.status = 500
    assert "HTTP 500" in browser.post(f"/notifications/{c['id']}/test").get_data(as_text=True)
    assert "not getting through" in browser.text("/")
    browser.post(f"/notifications/{c['id']}/toggle")
    assert "not getting through" not in browser.text("/") and "Nobody gets alerts yet" in browser.text("/")
    # a stored password stays with its server
    browser.post(f"/notifications/{c['id']}/edit", {"name": "Hook", "severity-critical": "on", "url": site.url})
    assert "top-secret" in one(db, "SELECT * FROM channels")["config"]
    browser.post(f"/notifications/{c['id']}/edit", {"name": "Hook", "severity-critical": "on", "url": "https://other.example/"})
    assert "top-secret" not in one(db, "SELECT * FROM channels")["config"]
    browser.post(f"/notifications/{c['id']}/delete")
    assert not one(db, "SELECT * FROM channels")


def test_email_password_needs_protection(browser, db):
    form = {"name": "Mail", "host": "mail.example.com", "port": "25", "security": "none", "user": "u", "password": "p", "sender": "a@example.com", "to": "b@example.com", "severity-critical": "on"}
    assert "travel unprotected" in browser.post("/notifications/new?type=email", form).get_data(as_text=True)
    assert "one email address" in browser.post("/notifications/new?type=email", {**form, "security": "ssl", "to": "a@b.com, c@d.com"}).get_data(as_text=True)
    browser.post("/notifications/new?type=email", {**form, "security": "ssl"})
    assert json.loads(one(db, "SELECT * FROM channels")["config"])["security"] == "ssl"


# ---------- hosting ----------
def test_hosting(browser, db, engine, add, monkeypatch):
    monkeypatch.setattr(engine.ssh, "account", lambda c: {"disk_gb": 9.0, "disk_pct": 91.0, "files": 5, "db_mb": 1})
    assert "ssh-ed25519" in browser.text("/hosting/new")
    form = {"name": "Host", "target": "user@server.example.com", "port": "22", "php": "php", "script": "bin/site-metrics.php"}
    for bad in ({"target": "-oProxyCommand=x@y.com"}, {"target": "server.example.com"}, {"php": "php; rm -rf /"}, {"script": "../x"}, {"script": "$(id)"}):
        browser.post("/hosting/new", {**form, **bad})
        assert not one(db, "SELECT * FROM connections"), bad
    browser.post("/hosting/new", form)
    c = one(db, "SELECT * FROM connections")
    engine.run_account(c["id"])
    assert "91.0%" in browser.text("/") and "Hosting account is 91.0% full" in browser.text("/")
    add(source="ssh", connection_id=c["id"], docroot="example.com", logname="example.com")
    assert "still use this" in browser.post(f"/hosting/{c['id']}/delete").get_data(as_text=True)
    assert "connection works" in browser.post(f"/hosting/{c['id']}/test").get_data(as_text=True)
    with pytest.raises(forms.FormError):
        add(url="https://b.example", source="ssh", connection_id=c["id"], docroot="a; id")


def test_downloads(browser):
    z = zipfile.ZipFile(io.BytesIO(browser.get("/download/sitewatchboard-connector.zip").data))
    assert "sitewatchboard-connector/sitewatchboard-connector.php" in z.namelist()
    assert b"<?php" in browser.get("/download/site-metrics.php").data
    assert browser.get("/download/engine.py").status_code == 404


# ---------- settings ----------
SETTINGS = {"board_name": "Board", "timezone": "Europe/Rome", "daily_time": "05:15", "public_url": "https://board.example/", "fails_to_alert": "2", "reminder_hours": "0", "watchdog_url": "", "psi_key": "KEY-1"}


def test_settings(browser, db):
    browser.post("/settings", SETTINGS)
    assert db.get("timezone") == "Europe/Rome" and db.get("fails_to_alert") == 2 and db.get("public_url") == "https://board.example" and db.get("psi_key") == "KEY-1"
    assert "KEY-1" not in browser.text("/settings")
    browser.post("/settings", {**SETTINGS, "psi_key": ""})
    assert db.get("psi_key") == "KEY-1"
    browser.post("/settings", {**SETTINGS, "psi_key": "", "forget_psi": "on"})
    assert db.get("psi_key") == ""
    for bad in ({"daily_time": "25:00"}, {"timezone": "Mars"}, {"fails_to_alert": "0"}, {"watchdog_url": "nope://x"}):
        browser.post("/settings", {**SETTINGS, "board_name": "Changed", **bad})
        assert db.get("board_name") == "Board", bad


def test_groups(browser, db, add):
    names = lambda: [r["name"] for r in db.all("SELECT name FROM groups ORDER BY position, id")]
    act = lambda action, **kw: browser.post("/settings/groups", {"action": action, **kw}).get_data(as_text=True)
    for n in ("Mine", "Customers", "Demos"):
        act("add", name=n)
    assert "already a group" in act("add", name="mine")
    ids = {r["name"]: r["id"] for r in db.all("SELECT * FROM groups")}
    act("up", id=ids["Demos"])
    act("up", id=ids["Mine"])
    assert names() == ["Mine", "Demos", "Customers"]
    act("rename", id=ids["Demos"], name="Tests")
    m = add(group_id=ids["Demos"])
    page = browser.text("/")
    assert page.index("Tests") < page.index("Customers") and "No websites in this group yet" in page
    act("delete", id=ids["Demos"])
    assert names() == ["Mine", "Customers"] and one(db)["id"] == m["id"] and "Other websites" in browser.text("/")


def test_export_and_import(browser, db, add, tmp_path, engine):
    forms.add_group(db, "Mine")
    db.run("INSERT INTO connections (name, target) VALUES ('Host', 'user@server.example.com')")
    add(url="https://a.example", group_id=1, source="plugin", secret="s" * 40, keyword="hi", interval_s=600, skip=["dmarc"])
    add(url="https://b.example", source="ssh", connection_id=1, docroot="b.example")
    add("port", name="SSH")
    job = add("push", name="Backup")
    db.run("UPDATE monitors SET state='paused' WHERE id=?", (job["id"],))
    csrf = browser.token()
    plain = browser.client.post("/settings/export", data={"csrf": csrf}).get_data(as_text=True)
    full = browser.client.post("/settings/export", data={"csrf": csrf, "secrets": "on"}).get_data(as_text=True)
    assert "s" * 40 not in plain and job["token"] not in plain and "s" * 40 in full and job["token"] in full
    before = [tuple(r) for r in db.all("SELECT kind, name, state, url, host, port, keyword, interval_s, source, skip, secret, docroot, group_id, connection_id, token FROM monitors ORDER BY id")]
    upload = lambda text: browser.client.post("/settings/import", data={"csrf": browser.token(), "file": (io.BytesIO(text.encode()), "x.json")}, follow_redirects=True).get_data(as_text=True)
    assert "0 added, 4 already here" in upload(full)
    for table in ("monitors", "groups", "connections"):
        db.run(f"DELETE FROM {table}")
    assert "4 added, 0 already here" in upload(full)
    after = [tuple(r) for r in db.all("SELECT kind, name, state, url, host, port, keyword, interval_s, source, skip, secret, docroot, group_id, connection_id, token FROM monitors ORDER BY id")]
    assert before == after
    for table in ("monitors", "groups", "connections"):
        db.run(f"DELETE FROM {table}")
    page = upload(plain)
    assert "paste the plugin secret again" in page and "new report address" in page
    for bad in ("", "[]", "{}", '{"sitewatchboard_export":1,"monitors":[5]}', "[" * 100000):
        assert "not a SiteWatchBoard export" in upload(bad) or "damaged" in upload(bad)


def test_a_bad_import_changes_nothing(browser, db):
    data = {"sitewatchboard_export": 1, "groups": ["G"], "monitors": [{"kind": "site", "url": "https://ok.example", "interval_s": 120, "source": "none"}, {"kind": "site", "url": "file:///etc/passwd", "interval_s": 120, "source": "none"}]}
    page = browser.client.post("/settings/import", data={"csrf": browser.token(), "file": (io.BytesIO(json.dumps(data).encode()), "x.json")}, follow_redirects=True).get_data(as_text=True)
    assert "Nothing was imported" in page and not one(db) and not one(db, "SELECT * FROM groups")


def test_full_dashboard(browser, db, add, engine, channel):
    """Everything the daily check can deliver has to appear without breaking the page."""
    m = add(source="plugin", secret="s" * 40)
    record = {"http": {"status": 200, "ttfb_ms": 100, "total_ms": 200, "html_kb": 10, "sec_headers": 2, "sec_headers_max": 6, "server": "<x>", "cache": "", "spam_words": 0}, "domain": "example.com", "domain_days": 20, "tls_days": 18,
              "mail": {"mx": True, "spf": False, "dmarc": None}, "blacklist": {"ip": "1.2.3.4", "listed": []}, "uptime_24h": 99.95, "resp_24h": 120, "psi": {"mobile": {"score": 45, "lcp_ms": 4000, "cls": 0.1, "page_kb": 900}, "desktop": {"error": "x"}},
              "wp": {"version": "7.0", "php": "8.3", "core_updates": 1, "core_update_type": "major", "core_update_version": "8.0", "plugins_to_update": ["a"], "themes_to_update": ["b"], "core_checksums_ok": None}, "php_errors": 7, "php_fatals": 1,
              "php_error_groups": [{"msg": "<b>bad</b>", "n": 3, "fatal": True}], "log": {"requests": 100, "mb": 5, "http_4xx": 1, "http_5xx": 2, "auth": {"login_posts": 60, "login_ok": 1, "register_posts": 0, "unique_ips": 4}},
              "updates_waiting": {"plugin:a": 1, "theme:b": 2}, "core_waiting_days": 3}
    for day in (db.day(), "2026-01-01"):
        db.run("INSERT INTO daily VALUES (?, ?, ?)", (m["id"], day, json.dumps(record)))
    engine.refresh_alerts()
    for path in ("/", f"/monitors/{m['id']}"):
        page = browser.text(path)
        assert "&lt;b&gt;bad&lt;/b&gt;" in page and "<b>bad" not in page and "Domain name expires in 20 days" in page and "60 login" in page
    db.run("UPDATE daily SET data=?", (json.dumps({"http": {"error": "Connection refused"}, "domain": None, "tls_days": None, "domain_days": None, "mail": {}, "blacklist": {}, "uptime_24h": None, "resp_24h": None}),))
    assert "Connection refused" in browser.text(f"/monitors/{m['id']}")


def test_folded_groups(browser, db, add):
    forms.add_group(db, "Customers")
    add(name="Inside", group_id=1)
    add(url="https://b.example", name="Alone")
    db.run("UPDATE monitors SET problems='[[\"spam\", \"Broken\", \"critical\", 1]]', status='up' WHERE name='Inside'")
    fold = lambda page: {k: (bool(o), dot) for k, o, dot in re.findall(r'<details class="fold" data-fold="(\w+)"( open)?><summary><span class="dot (\w*)">', page)}
    assert {k: v[0] for k, v in fold(browser.text("/")).items()} == {"g1": True, "g0": True, "messages": True, "servers": True, "outages": True}
    browser.client.set_cookie("folded", 'g1.outages.<script>.g99')
    page = browser.text("/")
    assert fold(page)["g1"] == (False, "bad") and fold(page)["outages"][0] is False and fold(page)["g0"][0] and fold(page)["messages"] == (True, "bad")
    assert "1 with problems" in page and "<script>" not in page and page.count("<details") == page.count("</details>")


def test_the_urgent_renewal_is_on_top(db, engine, add):
    from sitewatchboard.board import Board
    m = add()
    for tls, domain, top, level in ((62, 41, "domain 41 d", "ok"), (62, 29, "domain 29 d", "warn"), (5, 4, "domain 4 d", "bad"), (5, 41, "SSL 5 d", "bad"), (12, 6, "domain 6 d", "bad"), (62, None, "SSL 62 d", "ok"), (None, None, "SSL n/a", "na")):
        db.run("INSERT OR REPLACE INTO daily VALUES (?, '2026-05-01', ?)", (m["id"], json.dumps({"tls_days": tls, "domain_days": domain})))
        engine.refresh_alerts()
        m, board = one(db, "SELECT * FROM monitors"), Board(db, engine)
        cell = board.cells(m, {"tls_days": tls, "domain_days": domain}, board.open_alerts("m1", m), False)[-1]
        assert (cell[1], cell[3]) == (top, level)


def test_health_address(app, engine):
    c = app.test_client()
    assert c.get("/healthz").status_code == 503
    engine.tick()
    assert c.get("/healthz").json == {"ok": True}


def test_made_for_phones(browser, app, add):
    add()
    page = browser.text("/")
    assert 'name="viewport"' in page and 'id="menu"' in page and page.index('id="menu"') < page.index("<nav>")
    manifest = app.test_client().get("/static/app.webmanifest")         # the browser asks for these without a login
    assert "manifest-src 'self'" in browser.get("/").headers["Content-Security-Policy"] and manifest.status_code == 200
    for icon in json.loads(manifest.data)["icons"]:
        r = app.test_client().get("/static/" + icon["src"])
        size = int.from_bytes(r.data[16:20], "big")
        assert r.data[:4] == b"\x89PNG" and icon["sizes"] == f"{size}x{size}"
    assert 'class="phone"' in browser.text("/monitors/1")


def test_a_closed_row_says_what_is_wrong(browser, db, add):
    add()
    assert 'class="c notes none"' in browser.text("/")
    db.run("UPDATE monitors SET problems='[[\"tls\", \"Expires\", \"warning\", 1]]'")
    assert 'class="c notes"' in browser.text("/")
    db.run("UPDATE monitors SET problems='[[\"tls\", \"Expires\", \"info\", 1]]'")
    assert 'class="c notes none"' in browser.text("/")
    db.run("UPDATE monitors SET problems='[]', status='down', last_msg='HTTP 500', first_fail=1")
    assert 'class="c notes"' in browser.text("/")
