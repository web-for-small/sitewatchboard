"""The alert rules: what is found, how serious it is, and what people can change."""
import json

import pytest
from test_users import person, world  # noqa: F401

from sitewatchboard import health, rules
from sitewatchboard.db import MIGRATIONS, Database

SITE = {"id": 1, "kind": "site", "group_id": None}


def found(record, before=None, m=SITE, rule_list=None):
    return {p[0]: p[2] for p in rules.evaluate(rule_list or [rules.Rule(a) for a in rules.ALERTS], m, record, before)}


def test_the_list_is_sound():
    codes = [a.code for a in rules.ALERTS]
    assert len(codes) == len(set(codes)) and {a.severity for a in rules.ALERTS} == set(rules.SEVERITIES)
    for a in rules.ALERTS:
        assert a.metric in rules.METRICS if a.metric else a.event or a.code.startswith("down") or a.code in ("page", "page-files", "report"), a.code
        assert not a.metric or (a.op in rules.OPS and a.limit is not None and a.text and rules.METRICS[a.metric].where == a.where), a.code


def test_a_healthy_website_has_no_alerts():
    good = {"http": {"status": 200, "ttfb_ms": 100, "sec_headers": 6, "spam_words": 0}, "tls_days": 21, "domain_days": 60, "uptime_24h": 99.9, "resp_24h": 200, "outages_7d": 0, "blacklist": {"listed": []},
            "mail": {"mx": True, "spf": True, "dmarc": "none"}, "wp": {"php": "8.3.1", "core_checksums_ok": True, "cron_overdue": 0}, "php_errors": 0, "php_fatals": 0,
            "psi": {"mobile": {"score": 90, "page_kb": 900}}, "log": {"http_5xx": 0, "auth": {"login_posts": 1}}}
    assert found(good, good) == {} == found({}) and found({}, m=None) == {}


@pytest.mark.parametrize("record, expected", [
    ({"tls_days": 20}, {"tls-early": "info"}), ({"tls_days": 13}, {"tls": "warning"}), ({"tls_days": 6}, {"tls-soon": "critical"}), ({"tls_days": 14}, {"tls-early": "info"}),
    ({"domain_days": 59}, {"domain-early": "info"}), ({"domain_days": 29}, {"domain": "warning"}), ({"domain_days": 0}, {"domain-soon": "critical"}),
    ({"uptime_24h": 99.5}, {"uptime-low": "info"}), ({"uptime_24h": 98.9}, {"uptime": "warning"}), ({"outages_7d": 3}, {"unstable": "warning"}), ({"resp_24h": 3000}, {"slow": "warning"}),
    ({"http": {"error": "HTTP"}}, {"unreachable": "critical"}), ({"http": {"sec_headers": 2, "ttfb_ms": 2000}}, {"headers": "info", "ttfb": "info"}),
    ({"wp": {"core_checksums_ok": False}}, {"core-files": "critical"}), ({"blacklist": {"listed": ["zen"]}}, {"blacklist": "warning"}),
    ({"mail": {"mx": True, "spf": False, "dmarc": None}}, {"spf": "info", "dmarc": "info"}), ({"mail": {"mx": False, "spf": False, "dmarc": None}}, {}), ({"mail": {"error": "x"}}, {}),
    ({"wp": {"core_updates": 1, "core_update_type": "minor"}, "core_waiting_days": 20}, {"core-minor": "warning"}),
    ({"wp": {"core_updates": 1, "core_update_type": "major"}, "core_waiting_days": 13}, {"core-new": "info"}), ({"wp": {"core_updates": 1, "core_update_type": "major"}, "core_waiting_days": 14}, {"core-major": "warning"}),
    ({"updates_waiting": {"plugin:a": 2}}, {"updates-new": "info"}), ({"updates_waiting": {"plugin:a": 3}}, {"updates": "warning"}),
    ({"wp": {"php": "8.1.30", "cron_overdue": 5, "new_users": 5, "autoload_kb": 1000}}, {"php-old": "info", "cron": "info", "new-users": "info", "autoload": "info"}),
    ({"wp": {"php": "8.2.37"}}, {"php-old": "info"}), ({"wp": {"php": "8.3.0"}}, {}),
    ({"php_fatals": 1, "php_errors": 5, "log": {"http_5xx": 20}}, {"fatal": "warning", "5xx": "warning", "php": "info"}),
    ({"log": {"auth": {"login_posts": 50, "register_posts": 50}}}, {"logins": "info"}), ({"wp": {"registration_open": True}, "log": {"auth": {"register_posts": 50}}}, {"signups": "info"}),
    ({"wp": {"registration_open": True}, "log": {"auth": {"register_posts": 231, "register_blocked": 228}}}, {}),
    ({"wp": {"registration_open": True}, "log": {"auth": {"register_posts": 231, "register_blocked": 181}}}, {"signups": "info"}),
    ({"wp": {"logins_failed": 45, "logins_ok": 5}}, {"logins": "info"}), ({"wp": {"logins_failed": 50}}, {}), ({"wp": {"mails_failed": 1, "errors_shown": True}}, {"mails": "warning", "errors-shown": "info"}),
    ({"wp": {"plugins_changed": ["a"], "uploads_php": 1}}, {"plugin-files": "critical", "uploads-php": "warning"}), ({"wp": {"plugins_changed": [], "plugins_closed": [], "plugins_old": [], "uploads_php": 0, "mails_failed": 0, "search_hidden": False, "errors_shown": False}}, {}),
    ({"wp": {"plugins_closed": ["a"], "plugins_old": ["b"], "search_hidden": True}}, {"plugin-closed": "warning", "plugin-old": "info", "hidden": "warning"}),
    ({"psi": {"mobile": {"score": 49, "page_kb": 5000}}}, {"speed-low": "info", "heavy": "info"}), ({"plugin_error": "x"}, {"no-data": "info"}), ({"ssh_error": "x"}, {"no-data": "info"}),
    ({"links": {"broken": 0, "once": 4}}, {}), ({"links": {"broken": 1}}, {"links": "info"}), ({"form": {"problem": ""}}, {}), ({"form": {"problem": "gone"}}, {"form": "warning"}),
    ({"mail_test": {"state": "lost", "fails": 1}}, {}), ({"mail_test": {"state": "not sent", "why": "x", "fails": 2}}, {"mail-lost": "warning"}), ({"mail_test": {"state": "spam", "fails": 0}}, {"mail-spam": "info"})])
def test_every_built_in_alert(record, expected):
    assert found(record) == expected


def test_blocked_sign_ups_are_a_value_of_their_own():
    value = lambda code, **auth: rules.METRICS[code].read({"log": {"auth": auth}}, {})
    assert (value("signups", register_posts=231, register_blocked=228), value("signups_blocked", register_posts=231, register_blocked=228)) == (3, 228)
    assert value("signups", register_posts=7) == 7 and value("signups", register_posts=1, register_blocked=2) == 0
    assert value("signups") is None and value("signups_blocked") is None


def test_notes_of_plugins_are_not_php_errors():
    line = lambda msg, n, fatal=False: {"msg": msg, "n": n, "fatal": fatal}
    note, warning = line("Payment gateway with handle 'x' has been deactivated in Cart and Checkout blocks", 34), line("PHP Warning:  Cannot modify header information", 4)
    values = lambda record: tuple(rules.METRICS[code].read(record, {}) for code in ("php_errors", "log_notes", "php_fatals"))
    shop = {"php_errors": 38, "php_fatals": 0, "php_error_groups": [note, warning]}
    assert values(shop) == (4, 34, 0) and found(shop) == {}
    shop = {"php_errors": 40, "php_fatals": 1, "php_error_groups": [line("Something of a plugin: Fatal error", 1, True), note, warning, line("WordPress database error Lost connection for query SELECT 1", 1)]}
    assert values(shop) == (6, 34, 1) and found(shop) == {"fatal": "warning", "php": "info"}
    assert values({"php_errors": 7}) == (7, 0, None) and values({"php_errors": 1, "php_error_groups": [note]})[0] == 0
    assert values({}) == (None, None, None) and values({"php_error_groups": [note]}) == (None, None, None)


def test_changes_since_yesterday():
    today, before = {"http": {"spam_words": 5}, "psi": {"mobile": {"score": 80}}}, {"http": {"spam_words": 1}, "psi": {"mobile": {"score": 95}}}
    assert found(today, before) == {"spam": "critical", "speed": "warning"} and found(today) == {}


def test_a_score_that_drops():
    scores = lambda **k: {"psi": {"mobile": {"score": 90, "access": 100, "practice": 100, "seo": 100, **k}}}
    assert found(scores(seo=91, access=91, practice=20), scores()) == {}
    assert found(scores(seo=66, access=90), scores()) == {"seo-drop": "warning", "access-drop": "warning"}
    assert found(scores(seo=66), scores(seo=66)) == {} and found(scores(seo=66), {"psi": {"mobile": {"score": 90}}}) == {} and found(scores(seo=66)) == {}
    text = [p[1] for p in rules.evaluate([rules.Rule(a) for a in rules.ALERTS], SITE, scores(seo=66, access=80), scores())]
    assert "SEO score dropped from 100 to 66: check that search engines may still show the homepage" in text and "Accessibility score dropped from 100 to 80" in text


def test_hosting_accounts():
    assert found({"disk_pct": 84.9}, m=None) == {} and found({"disk_pct": 85}, m=None) == {"disk": "warning"} and found({"disk_pct": 96}, m=None) == {"disk-full": "critical"}
    assert found({"error": "x"}, m=None) == {"account": "warning"} and found({"error": "x", "disk_pct": 99}) == {}


def test_messages():
    text = lambda record, before=None: [p[1] for p in rules.evaluate([rules.Rule(a) for a in rules.ALERTS], SITE, record, before)]
    assert text({"php_fatals": 1}) == ["1 fatal PHP error yesterday"] and text({"php_fatals": 2}) == ["2 fatal PHP errors yesterday"]
    assert text({"wp": {"plugins_closed": list("abcdefg")}}) == ["Removed from wordpress.org, look for a replacement: a, b, c, d, e and 2 more"]
    today = {"wp": {"plugins_to_update": ["old", "new"]}}
    health.add_waiting(today, [today] * 3)
    today["updates_waiting"]["plugin:new"] = 1
    assert text(today) == ["Update waiting for 4 days: old"]
    assert text({"psi": {"mobile": {"score": 70}}}, {"psi": {"mobile": {"score": 90}}}) == ["Mobile speed score dropped from 90 to 70"]


def test_the_start_date_stays_and_silence_keeps_what_was_known():
    rule_list = [rules.Rule(a) for a in rules.ALERTS]
    first = rules.evaluate(rule_list, SITE, {"tls_days": 13, "php_fatals": 1}, None, (), 100)
    later = rules.evaluate(rule_list, SITE, {"tls_days": 12, "plugin_error": "x"}, None, first, 200)
    assert [(p[0], p[3]) for p in later] == [("tls", 100), ("fatal", 100), ("no-data", 200)]
    assert [p[0] for p in rules.evaluate(rule_list, SITE, {"tls_days": 50}, None, later, 300)] == []


# ---------- changing them ----------
FORM = {"name": "Too slow", "metric": "resp_24h", "op": "above", "value": "500", "severity": "critical", "scope": "", "enabled": "on"}


def measured(db, m, **record):
    db.run("INSERT OR REPLACE INTO daily VALUES (?, '2026-05-01', ?)", (m["id"], json.dumps(record)))


def codes(db, m):
    return {p[0]: p[2] for p in json.loads(db.one("SELECT problems FROM monitors WHERE id=?", (m["id"],))[0])}


def test_change_a_built_in_alert(browser, db, add):
    m = add()
    measured(db, m, tls_days=25)
    page = browser.post("/alerts/tls/edit", {"value": "30", "severity": "critical", "scope": "", "enabled": "on"}).get_data(as_text=True)
    assert "open for 1: example.com" in page and codes(db, m) == {"tls": "critical"} and "changed" in page
    assert "SSL certificate expires in 25 days" in browser.text("/") and "1 with problems" in browser.text("/")
    browser.post("/alerts/tls/edit", {"value": "30", "severity": "critical", "scope": ""})
    assert codes(db, m) == {}
    browser.post("/alerts/tls/reset")
    assert not db.one("SELECT 1 FROM rules") and codes(db, m) == {}


def test_own_alert(browser, db, add):
    a, b = add(url="https://a.example"), add(url="https://b.example")
    for m in (a, b):
        measured(db, m, resp_24h=812)
    browser.post("/alerts/new", {**FORM, "scope": f"m{a['id']}"})
    code = db.one("SELECT code FROM rules")[0]
    assert codes(db, a) == {code: "critical"} and codes(db, b) == {} and "Too slow: 812 ms" in browser.text("/")
    browser.post(f"/alerts/{code}/edit", {**FORM, "value": "812,5"})
    assert codes(db, a) == {} and db.one("SELECT value FROM rules")[0] == 812.5
    browser.post(f"/alerts/{code}/edit", {**FORM, "op": "below", "value": "900", "severity": "info"})
    assert codes(db, a) == codes(db, b) == {code: "info"}
    browser.post(f"/alerts/{code}/reset")
    assert codes(db, a) == {} and browser.get(f"/alerts/{code}/edit").status_code == 404


def test_alert_for_one_group(browser, db, add):
    browser.post("/settings/groups", {"action": "add", "name": "Customers"})
    a, b = add(url="https://a.example", group_id=1), add(url="https://b.example")
    for m in (a, b):
        measured(db, m, resp_24h=812)
    browser.post("/alerts/new", {**FORM, "scope": "g1"})
    assert len(codes(db, a)) == 1 and codes(db, b) == {}
    assert "only for this group" in browser.post("/settings/groups", {"action": "delete", "id": "1"}).get_data(as_text=True) and db.one("SELECT 1 FROM groups")


@pytest.mark.parametrize("wrong", [{"metric": "nope"}, {"op": "is"}, {"value": "much"}, {"value": "nan"}, {"value": "-1"}, {"severity": "huge"}, {"scope": "g9"}, {"scope": "m9"}, {"scope": "x1"}, {"scope": "m1 OR 1=1"}, {"name": ""}])
def test_wrong_values_are_refused(browser, db, wrong):
    browser.post("/alerts/new", {**FORM, **wrong})
    assert not db.one("SELECT 1 FROM rules")


def test_an_alert_only_fits_its_own_kind(browser, db, add):
    m = add("push")
    browser.post("/alerts/tls/edit", {"value": "9", "severity": "info", "scope": f"m{m['id']}", "enabled": "on"})
    assert not db.one("SELECT 1 FROM rules")
    browser.post("/alerts/down-job/edit", {"severity": "info", "scope": f"m{m['id']}", "enabled": "on"})
    assert db.one("SELECT monitor_id FROM rules")[0] == m["id"]


def test_down_alert_can_be_limited(engine, db, add, channel):
    a, b, job = add(url="https://a.example"), add(url="https://b.example"), add("push")
    db.run("INSERT INTO rules (code, severity, monitor_id) VALUES ('down', 'warning', ?)", (a["id"],))
    db.run("INSERT INTO rules (code, severity, enabled) VALUES ('down-job', 'critical', 0)")
    for m in (a, b, job):
        engine.record(m, False, None, "HTTP 500", instant=True)
    assert [(x["title"], x["severity"], x["priority"]) for x in channel()] == [("DOWN: a.example", "warning", 4)]
    assert db.one("SELECT count(*) FROM monitors WHERE status='down'")[0] == 3


def test_a_changed_alert_is_not_news(engine, db, add, channel, monkeypatch):
    m = add()
    monkeypatch.setattr(health, "collect", lambda *a, **k: {"http": {"status": 200}, "resp_24h": 1, "tls_days": 25})
    engine.run_daily(m["id"], True)
    db.run("INSERT INTO rules (code, severity, value) VALUES ('tls', 'warning', 30)")
    engine.refresh_alerts()
    assert codes(db, m) == {"tls": "warning"} and not channel()
    engine.run_daily(m["id"], False)
    assert not channel()
    engine.run_daily(m["id"], True)             # still open the next morning
    assert [x["title"] for x in channel()] == ["WARNING: example.com"]


def test_information_is_sent_once(engine, db, add, channel, monkeypatch):
    m = add()
    db.run("UPDATE channels SET severities='[\"info\"]'")
    monkeypatch.setattr(health, "collect", lambda *a, **k: {"http": {"status": 200}, "domain_days": 50})
    for _ in range(3):
        engine.run_daily(m["id"], True)
    assert [(x["title"], x["priority"]) for x in channel()] == [("INFO: example.com", 2)]


# ---------- personal notifications ----------
HOOK = {"name": "Hook", "url": "https://hook.example/", "severity-critical": "on"}


def test_notifications_are_personal(browser, db, person, world):  # noqa: F811
    looker, other = person("looker", monitor=[world["mine"]]), person("other", monitor=[world["other"]])
    looker.client.post("/notifications/new?type=webhook", data={"csrf": looker.token("/account"), **HOOK, "pick-tls": "always", "pick-down": "never", "pick-nope": "always"})
    c = db.one("SELECT c.*, u.username FROM channels c JOIN users u ON u.id = c.user_id WHERE c.name='Hook'")
    assert c["username"] == "looker" and json.loads(c["severities"]) == ["critical"] and json.loads(c["picks"]) == {"tls": "always", "down": "never"}
    assert "critical, 1 always, 1 never" in looker.text("/notifications") and "hook.example" in looker.text(f"/notifications/{c['id']}/edit")
    for someone in (other, browser):
        assert "Hook" not in someone.text("/notifications") and someone.get(f"/notifications/{c['id']}/edit").status_code == 404
        for action in ("test", "toggle", "delete"):
            assert someone.client.post(f"/notifications/{c['id']}/{action}", data={"csrf": someone.token("/account")}).status_code == 404
    db.run("UPDATE channels SET last_error='broken' WHERE id=?", (c["id"],))
    assert "Hook (looker)" in browser.text("/") and "getting through: Hook." in looker.text("/") and "getting through" not in other.text("/")


def test_names_of_hidden_websites_do_not_leak(db, browser, person, world):  # noqa: F811
    looker = person("looker", monitor=[world["mine"]])
    browser.post("/alerts/new", {**FORM, "name": "Secret-rule", "scope": f"m{world['other']}"})
    browser.post("/alerts/new", {**FORM, "name": "Mine-rule", "scope": f"m{world['mine']}"})
    page = looker.text("/notifications/new?type=ntfy")
    assert "Mine-rule" in page and "Secret-rule" not in page and "Hosting account" not in page and looker.get("/alerts").status_code == 404


def test_limits(browser, db, monkeypatch):
    assert "Choose at least one" in browser.post("/notifications/new?type=webhook", {"name": "Hook", "url": "https://hook.example/"}).get_data(as_text=True)
    for _ in range(11):
        page = browser.post("/notifications/new?type=webhook", HOOK).get_data(as_text=True)
    assert "10 already" in page and db.one("SELECT count(*) FROM channels")[0] == 10
    from sitewatchboard import notify
    monkeypatch.setattr(notify, "send", lambda *a: None)
    for _ in range(11):
        page = browser.post("/notifications/1/test").get_data(as_text=True)
    assert "many tests" in page


def test_upgrade_from_before(tmp_path, monkeypatch):
    from sitewatchboard import db as module
    path = str(tmp_path / "old.db")
    monkeypatch.setattr(module, "MIGRATIONS", MIGRATIONS[:3])
    old = Database(path)
    for name, role in (("limited", "user"), ("first", "admin"), ("second", "admin")):
        old.run("INSERT INTO users (username, role, stamp, created) VALUES (?, ?, 'x', 1)", (name, role))
    old.run("INSERT INTO channels (type, name, config) VALUES ('ntfy', 'Phone', '{}')")
    old.run("INSERT INTO monitors (kind, name, created, since, acks) VALUES ('site', 'A', 1, 1, ?)", (json.dumps({"alarm:domain": 1, "notice:domain": 2, "notice:updates": 3, "notice:cron": 4, "notice:ssh_error": 5, "down": 6}),))
    monkeypatch.undo()
    new = Database(path)
    c = new.one("SELECT c.*, u.username FROM channels c JOIN users u ON u.id = c.user_id")
    assert c["username"] == "first" and json.loads(c["severities"]) == ["critical", "warning"]
    assert json.loads(new.one("SELECT acks FROM monitors")[0]) == {"alert:domain": 1, "alert:domain-early": 2, "alert:updates-new": 3, "alert:cron": 4, "alert:no-data": 5, "down": 6}
