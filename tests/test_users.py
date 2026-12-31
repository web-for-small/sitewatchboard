"""Several users: who may see and do what, invitations and two-step login."""
import json
import re
import time

import pytest
from conftest import CODE, Browser

from sitewatchboard import accounts
from sitewatchboard.web import create_app

PASSWORD = "a long password"


def link(page):
    return re.search(r"<pre>http://localhost(/welcome/[^<]+)</pre>", page).group(1)


@pytest.fixture
def person(app, browser):
    """Invite somebody the way an administrator does and log them in."""
    def person(name="owner", **data):
        path = link(browser.post("/users/new", {"username": name, "role": "user", "scope": "some", **data}).get_data(as_text=True))
        b = Browser(app)
        page = b.client.post(path, data={"csrf": b.token(path), "password": PASSWORD, "repeat": PASSWORD}, follow_redirects=True).get_data(as_text=True)
        assert "Your login is ready" in page
        return b
    return person


@pytest.fixture
def world(db, add):
    mine, other = add(url="https://mine.example", name="Mine-site"), add(url="https://other.example", name="Other-site")
    job, secret_job = add("push", name="Mine-job"), add("push", name="Other-job")
    db.run("INSERT INTO connections (name, target, problems) VALUES ('Secret-host', 'user@host.example', '[[\"account\", \"Host-alarm\", \"warning\", 1]]')")
    for m in (mine, other):
        db.run("INSERT INTO outages (monitor_id, started, ended, reason) VALUES (?, ?, ?, ?)", (m["id"], time.time() - 900, time.time() - 600, "Outage-" + m["name"]))
    db.run("UPDATE monitors SET problems='[[\"tls\", \"Other-alarm\", \"warning\", 1]]' WHERE id=?", (other["id"],))
    db.run("INSERT INTO groups (name) VALUES ('Other-customers')")
    db.run("UPDATE monitors SET group_id=1 WHERE id=?", (other["id"],))
    return {"mine": mine["id"], "other": other["id"], "job": job["id"], "secret_job": secret_job["id"]}


# ---------- what a limited person sees ----------
def test_owner_sees_only_their_own_sites(app, browser, person, world, db):
    db.run("UPDATE monitors SET status='up' WHERE id=?", (world["mine"],))
    b = person(monitor=[world["mine"], world["job"]])
    page = b.text("/") + b.text(f"/monitors/{world['mine']}/detail")
    assert "Mine-site" in page and "Mine-job" in page and "Outage-Mine-site" in page
    for hidden in ("Other-", "Other websites", "Secret-host", "Host-alarm", "This monitor", "Nobody gets alerts", "Add website", "Add backup", "/settings", "/users", "Check now", ">Edit<", ">Pause<", ">Archive<"):
        assert hidden not in page, hidden
    assert "1 / 1" in page and "Everything is OK" not in browser.text("/")
    assert "Mine-site" in b.text(f"/monitors/{world['mine']}")
    token = db.one("SELECT token FROM monitors WHERE id=?", (world["job"],))[0]
    assert token in browser.text(f"/monitors/{world['job']}") and token not in b.text(f"/monitors/{world['job']}")
    for hidden in (world["other"], world["secret_job"], 999):
        assert b.get(f"/monitors/{hidden}").status_code == 404 and b.get(f"/monitors/{hidden}/detail").status_code == 404
    db.run("UPDATE monitors SET state='archived' WHERE id=?", (world["mine"],))
    assert b.get(f"/monitors/{world['mine']}").status_code == 404 and "Mine-site" not in b.text("/")


def test_graphs_show_only_what_a_person_may_see(browser, person, world, db):
    for key in ("mine", "other"):
        db.run("INSERT INTO daily VALUES (?, ?, ?)", (world[key], db.day(), '{"log": {"auth": {"login_posts": 4}}}'))
    b = person(monitor=[world["mine"]])
    for path in ("/graphs?what=logins&period=all", "/graphs.csv?what=logins&period=all"):
        page = b.text(path)
        assert "Mine-site" in page and "Other-" not in page and "Hosting account" not in page
        assert "Other-site" in browser.text(path)
    for hidden in (f"where=m{world['other']}", "where=g1", "what=disk_gb"):
        assert b.get(f"/graphs?{hidden}").status_code == 404


def test_every_other_page_is_closed_for_limited_people(app, person, world):
    """Walks through all addresses the app knows, so a page added later is covered as well."""
    b = person(scope="all", may=["check", "pause", "edit"])
    csrf = b.token("/account")
    closed = 0
    for rule in app.url_map.iter_rules():
        if rule.endpoint in accounts.LIMITED | {"static", "push", "healthz", "hosting_report"}:
            continue
        path = rule.rule
        for part, value in (("<int:monitor_id>", "1"), ("<int:channel_id>", "1"), ("<int:connection_id>", "1"), ("<int:user_id>", "1"), ("<int:window_id>", "1"), ("<action>", "delete"), ("<name>", "site-metrics.php"), ("<code>", "tls")):
            path = path.replace(part, value)
        assert "<" not in path
        for method in rule.methods & {"GET", "POST"}:
            r = b.client.open(path, method=method, data={"csrf": csrf} if method == "POST" else None)
            assert r.status_code == 404, (method, path, r.status_code)
            closed += 1
    assert closed >= 25


def test_actions_need_their_permission(app, person, world, db):
    state = lambda: db.one("SELECT state FROM monitors WHERE id=?", (world["mine"],))[0]
    act = lambda b, a, m="mine", **kw: b.client.post(f"/monitors/{world[m]}/{a}", data={"csrf": b.token("/account"), **kw}).status_code
    looker = person("looker", monitor=[world["mine"]])
    for a in ("check", "pause", "archive"):
        assert act(looker, a) == 404
    assert looker.get(f"/monitors/{world['mine']}/edit").status_code == 404 and state() == "active"
    helper = person("helper", monitor=[world["mine"]], may=["pause", "check", "nonsense"])
    assert act(helper, "pause") == 302 and state() == "paused" and act(helper, "resume") == 302 and state() == "active"
    assert act(helper, "archive") == 404 and act(helper, "pause", "other") == 404 and state() == "active"
    assert helper.get(f"/monitors/{world['mine']}/edit").status_code == 404
    page = helper.text(f"/monitors/{world['mine']}/detail")
    assert ">Pause<" in page and re.search("Check now|Checking…</button>", page) and ">Edit<" not in page and ">Archive<" not in page
    everything = person("all", scope="all", may=["pause"])
    db.run("UPDATE monitors SET state='archived' WHERE id=?", (world["mine"],))
    assert act(everything, "restore") == 404 and act(everything, "delete", sure="on") == 404 and state() == "archived"


def test_limited_edit_changes_only_harmless_fields(person, world, db, site):
    db.run("UPDATE monitors SET url=?, source='ssh', connection_id=1, docroot='mine', skip='[\"speed\"]' WHERE id=?", (site.url, world["mine"]))
    b = person(monitor=[world["mine"], world["job"]], may=["edit"])
    path = f"/monitors/{world['mine']}/edit"
    page = b.text(path)
    assert "Secret-host" not in page and "docroot" not in page and 'name="url"' not in page
    before = dict(db.one("SELECT * FROM monitors WHERE id=?", (world["mine"],)))
    b.post(path, {"name": "New name", "keyword": "Welcome", "interval_s": "600", "url": "https://evil.example", "source": "ssh", "connection_id": "1", "docroot": "other", "group_id": "1", "measures": "1", "skip": "[]"})
    after = dict(db.one("SELECT * FROM monitors WHERE id=?", (world["mine"],)))
    assert (after["name"], after["keyword"], after["interval_s"]) == ("New name", "Welcome", 600)
    for key in ("url", "source", "connection_id", "docroot", "group_id", "skip", "secret"):
        assert after[key] == before[key], key
    b.post(f"/monitors/{world['job']}/edit", {"name": "Job", "every": "2", "unit": "days", "token": "x"})
    job = db.one("SELECT * FROM monitors WHERE id=?", (world["job"],))
    assert (job["name"], job["interval_s"]) == ("Job", 172800) and job["token"] != "x"


def test_changes_count_at_once(app, browser, person, world, db):
    b = person(monitor=[world["mine"]])
    user = db.one("SELECT id FROM users WHERE username='owner'")[0]
    browser.post(f"/users/{user}/edit", {"username": "owner", "role": "user", "scope": "some", "monitor": [world["other"], 999]})
    assert "Mine-site" not in b.text("/") and "Other-site" in b.text("/")
    browser.post(f"/users/{user}/edit", {"username": "owner", "role": "user", "scope": "all"})
    assert "Mine-site" in b.text("/") and "Other-site" in b.text("/") and "Secret-host" not in b.text("/")
    browser.post(f"/users/{user}/edit", {"username": "owner", "role": "user", "scope": "some"})
    assert "Nothing to see yet" in b.text("/")
    browser.post(f"/users/{user}/logout")
    assert b.get("/").location == "/login"
    b.post("/login", {"username": "OWNER", "password": PASSWORD})
    assert b.get("/").status_code == 200
    assert "Tick the box" in browser.post(f"/users/{user}/delete").get_data(as_text=True) and b.get("/").status_code == 200
    browser.post(f"/users/{user}/delete", {"sure": "on"})
    assert b.get("/").location == "/login" and not db.one("SELECT 1 FROM user_monitors")
    # a new person can get the same number; the old cookie must not fit
    with db.write() as con:
        assert accounts.add_user(con, "next", "admin") == user
    assert b.get("/").location == "/login"


def test_users_form(browser, db, world):
    browser.post("/users/new", {"username": "Eva", "role": "user", "scope": "some"})
    assert "already a user" in browser.post("/users/new", {"username": "eva", "role": "user", "scope": "some"}).get_data(as_text=True)
    for bad in ({"username": ""}, {"username": "x", "role": "boss"}):
        browser.post("/users/new", {"role": "user", "scope": "some", **bad})
    assert db.one("SELECT count(*) FROM users")[0] == 2
    assert "own administrator rights" in browser.post("/users/1/edit", {"username": "anna", "role": "user", "scope": "all"}).get_data(as_text=True)
    assert "own account" in browser.post("/users/1/delete", {"sure": "on"}).get_data(as_text=True) and db.one("SELECT role FROM users WHERE id=1")[0] == "admin"
    assert "Invited, no password yet" in browser.text("/users")


# ---------- invitations ----------
def test_invitation_works_once_and_expires(app, browser, db):
    page = browser.post("/users/new", {"username": "eva", "role": "admin"}).get_data(as_text=True)
    first = link(page)
    assert first.split("/")[-1] not in json.dumps([tuple(r) for r in db.all("SELECT * FROM users")])        # only a hash is stored
    b = Browser(app)
    assert "wrong" in b.post("/login", {"username": "eva", "password": ""}).get_data(as_text=True)
    second = link(browser.post("/users/2/link").get_data(as_text=True))
    assert b.get(first).status_code == 404 and b.get(second).status_code == 200
    send = lambda path, **kw: b.client.post(path, data={"csrf": b.token(), "password": PASSWORD, "repeat": PASSWORD, **kw}, follow_redirects=True)
    assert "at least 10" in send(second, password="short").get_data(as_text=True)
    assert "Your login is ready" in send(second).get_data(as_text=True) and "Add website" in b.text("/")
    assert Browser(app).get(second).status_code == 404
    third = link(browser.post("/users/2/link").get_data(as_text=True))
    db.run("UPDATE users SET invite_until=? WHERE id=2", (time.time() - 1,))
    assert Browser(app).get(third).status_code == 404


# ---------- two-step login ----------
def test_known_codes():
    """Test values from RFC 6238, last six digits."""
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    for now, code in ((59, "287082"), (1111111109, "081804"), (2000000000, "279037")):
        assert accounts.totp(secret, now // 30) == code and accounts.matching_step(secret, code, now=now) == now // 30
    assert accounts.matching_step(secret, "287082", now=59 + 90) is None and accounts.matching_step(secret, "287082", after=1, now=59) is None


def turn_on(b, password="correct horse"):
    page = b.post("/account/two-step", {"action": "start", "current": password}).get_data(as_text=True)
    secret = re.search(r"<pre>([A-Z2-7]{32})</pre>", page).group(1)
    assert "<svg" in page
    page = b.post("/account/two-step", {"action": "confirm", "code": accounts.totp(secret, int(time.time() // 30))}).get_data(as_text=True)
    codes = re.search(r"<pre>([^<]+)</pre>", page).group(1).split()
    assert len(codes) == 8
    return secret, codes


def test_two_step_login(app, browser, db):
    other = Browser(app)
    other.post("/login", {"username": "anna", "password": "correct horse"})
    assert "current password is wrong" in browser.post("/account/two-step", {"action": "start", "current": "x"}).get_data(as_text=True)
    secret, codes = turn_on(browser)
    assert other.get("/").location == "/login" and browser.get("/").status_code == 200
    b = Browser(app)
    login = lambda: b.post("/login", {"username": "anna", "password": "correct horse"}).get_data(as_text=True)
    assert "authenticator app" in login() and b.get("/").location == "/login"            # the password alone is not enough
    used = db.one("SELECT totp_step FROM users")[0]
    assert "used already" in b.post("/login", {"code": accounts.totp(secret, used)}).get_data(as_text=True)
    assert "Dashboard" in b.post("/login", {"code": accounts.totp(secret, used + 1)}).get_data(as_text=True)
    b.post("/logout")
    login()
    assert "Dashboard" in b.post("/login", {"code": codes[0].lower()}).get_data(as_text=True)
    b.post("/logout")
    login()
    assert "wrong" in b.post("/login", {"code": codes[0]}).get_data(as_text=True)
    assert "wrong" in b.post("/login", {"code": ""}).get_data(as_text=True)
    browser.post("/account/two-step", {"action": "off", "current": "nope"})
    assert db.one("SELECT totp_secret FROM users")[0] == secret
    browser.post("/account/two-step", {"action": "off", "current": "correct horse"})
    assert db.one("SELECT totp_secret FROM users")[0] == ""


def test_codes_cannot_be_guessed_from_many_addresses(app, browser):
    _, codes = turn_on(browser)
    for i in range(11):
        b = Browser(app)
        at = {"REMOTE_ADDR": f"10.0.0.{i + 1}"}
        b.post("/login", {"username": "anna", "password": "correct horse"}, environ_base=at)
        r = b.post("/login", {"code": "000000"}, environ_base=at)
    assert r.status_code == 429


def test_right_logins_do_not_reset_the_limit(app, browser, person):
    """Somebody with a login of their own must not get endless guesses at another one."""
    person()
    b = Browser(app)
    for i in range(10):
        b.post("/login", {"username": "anna", "password": "guess"})
        if i % 3 == 0:
            b.post("/login", {"username": "owner", "password": PASSWORD})
            b.post("/logout")
    assert b.post("/login", {"username": "anna", "password": "correct horse"}).status_code == 429


def test_two_step_can_be_required(app, browser, db, person):
    b = person()
    db.set(require_two_step=1)
    for path in ("/", "/monitors/1"):
        assert b.get(path).location == "/account"
    assert "required here" in b.text("/account")
    turn_on(b, PASSWORD)
    assert b.get("/").status_code == 200
    user = db.one("SELECT id FROM users WHERE username='owner'")[0]
    db.set(require_two_step=0)
    browser.post(f"/users/{user}/no-two-step")
    assert b.get("/").location == "/login" and not db.one("SELECT totp_secret FROM users WHERE id=?", (user,))[0]


def test_a_new_password_link_does_not_skip_the_second_step(app, browser, db, person):
    b = person()
    turn_on(b, PASSWORD)
    path = link(browser.post("/users/2/link").get_data(as_text=True))
    c = Browser(app)
    page = c.client.post(path, data={"csrf": c.token(), "password": "another password", "repeat": "another password"}, follow_redirects=True).get_data(as_text=True)
    assert "Please log in" in page and c.get("/").location == "/login" and b.get("/").location == "/login"
    assert "authenticator app" in c.post("/login", {"username": "owner", "password": "another password"}).get_data(as_text=True)


def test_sessions_end(app, browser, db, monkeypatch):
    real = time.time
    monkeypatch.setattr(accounts.time, "time", lambda: real() + 29 * 86400)
    assert browser.get("/").status_code == 200
    monkeypatch.setattr(accounts.time, "time", lambda: real() + 31 * 86400)
    assert browser.get("/").location == "/login"


def test_no_second_setup(app, browser, db, engine):
    late = Browser(create_app(db, engine, CODE))
    assert late.get("/setup").location == "/"


# ---------- logging out ----------
def copy_of(app, b):
    """Somebody else with the same cookie."""
    c = Browser(app)
    c.client.set_cookie("sitewatchboard", b.client.get_cookie("sitewatchboard").value)
    return c


def test_a_copied_cookie_ends_with_the_logout(app, browser, person, db):
    phone, thief = Browser(app), copy_of(app, browser)
    phone.post("/login", {"username": "anna", "password": "correct horse"})
    assert thief.get("/").status_code == phone.get("/").status_code == 200
    browser.post("/logout")
    assert thief.get("/").status_code == 302 and "Log in" in thief.text("/login")
    assert phone.get("/").status_code == 200                                    # other devices stay logged in
    browser.post("/login", {"username": "anna", "password": "correct horse"})
    assert browser.get("/").status_code == 200 and thief.get("/").status_code == 302
    db.run("UPDATE ended_sessions SET until=1")
    phone.post("/logout")
    assert len(db.all("SELECT 1 FROM ended_sessions")) == 1                      # old entries are removed


def test_logins_from_before_the_update_can_also_be_ended(app, browser):
    with browser.client.session_transaction() as s:
        del s["id"]
    thief = copy_of(app, browser)
    assert thief.get("/").status_code == 200
    browser.post("/logout")
    assert thief.get("/").status_code == 302


# ---------- odd characters ----------
def test_odd_characters_are_refused_and_not_an_error(app, browser, person, world):
    stranger = Browser(app)
    stranger.token()
    for token in ("é", "\u0663", "\x00", "", "x" * 9000):
        for b, path in ((stranger, "/login"), (browser, "/account/password")):
            r = b.client.post(path, data={"csrf": token}, follow_redirects=True)
            assert r.status_code == 200 and "open for too long" in r.get_data(as_text=True)
    page = browser.post("/account/two-step", {"action": "start", "current": "correct horse"}).get_data(as_text=True)
    assert "otpauth" in page or "<svg" in page
    assert "The code is wrong" in browser.post("/account/two-step", {"action": "confirm", "code": "\u0661\u0662\u0663\u0664\u0665\u0666"}).get_data(as_text=True)
    assert browser.get(f"/monitors/{10 ** 20}").status_code == 404
    for number in ("\u00b2", "9" * 5000, "9" * 30, "-1", "1.5"):
        assert browser.post("/users/new", {"username": f"u{len(number)}{number[:1]}", "role": "user", "scope": "some", "monitor": number}).status_code == 200
        assert browser.post("/monitors/new?kind=site", {"url": f"https://n{len(number)}.example", "interval_s": 120, "source": "ssh", "group_id": number, "connection_id": number}).status_code == 200


def test_only_one_test_message_at_a_time(app, browser, db, monkeypatch):
    from sitewatchboard import notify
    browser.post("/notifications/new?type=webhook", {"name": "Hook", "url": "https://hook.example/", "severity-critical": "on"})
    seen = []

    def send(channel, message, trusted, limit):
        seen.append(limit)
        if len(seen) == 1:
            assert "still running" in browser.post("/notifications/1/test").get_data(as_text=True)
    monkeypatch.setattr(notify, "send", send)
    assert "Test sent" in browser.post("/notifications/1/test").get_data(as_text=True) and seen == [notify.TEST_LIMIT]
    assert "Test sent" in browser.post("/notifications/1/test").get_data(as_text=True)      # free again
