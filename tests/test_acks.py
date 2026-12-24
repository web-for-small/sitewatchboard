"""Acknowledged messages move out of the way, stop their reminders and come back when they should."""
import json
import re
import time

import pytest
from test_users import person, world  # noqa: F401

from sitewatchboard import acks, engine as engine_module

DAY = 86400


def record(**data):
    return {"http": {"status": 200}, "domain": "example.com", "tls_days": 80, "domain_days": 300, **data}


@pytest.fixture
def daily(db, engine, add, monkeypatch):
    """Run the daily check with made-up results."""
    m = add(name="Shop")

    def daily(scheduled=True, **data):
        monkeypatch.setattr(engine_module.health, "collect", lambda *a, **k: record(**data))
        engine.run_daily(m["id"], scheduled)
        return m
    return daily


def parts(page):
    """(down now, open messages, acknowledged) as text."""
    main = re.sub(r"<[^>]+>", " ", page.split("<main")[1].replace("Down now</h2>", "@DOWN").replace('<div class="tiles">', "@TILES").replace('<div id="messages">', "@OPEN").replace('<details class="more seen">', "@SEEN").replace('data-fold="servers"', ">@END<"))
    cut = lambda a, *ends: re.split("|".join(ends), main.split(a)[1])[0] if a in main else ""
    return cut("@DOWN", "@TILES"), cut("@OPEN", "@SEEN", "@END"), cut("@SEEN", "@END")


def ack(browser, code, target="m1", action="add"):
    return browser.post("/acknowledge", {"target": target, "code": code, "action": action}).get_data(as_text=True)


def test_notice_moves_away_and_back(browser, daily):
    daily(domain_days=41)
    page = browser.text("/")
    down, messages, seen = parts(page)
    assert not down and "Domain name expires in 41 days" in messages and "1 for information" in messages and not seen and "Everything is OK" in page
    assert page.index('class="tiles"') < page.index('id="site-1"') < page.index('id="messages"')        # not on the top any more
    page = ack(browser, "alert:domain-early")
    down, messages, seen = parts(page)
    assert "Nothing new" in messages and "expires in 41 days" not in messages and "expires in 41 days" in seen and "by anna" in seen and "Everything is OK" in page and "1 acknowledged" in page
    assert "(acknowledged)" in browser.text("/monitors/1")
    daily(domain_days=40)                       # the same message with a new number stays away
    assert "expires in 40 days" in parts(browser.text("/"))[2]
    assert "expires in 40 days" in parts(ack(browser, "alert:domain-early", action="undo"))[1]


def test_it_returns_when_it_gets_worse(browser, daily, channel):
    daily(domain_days=31)
    ack(browser, "alert:domain-early")
    daily(domain_days=29)
    assert "expires in 29 days" in parts(browser.text("/"))[1] and len(channel()) == 1
    ack(browser, "alert:domain")
    daily(domain_days=28)
    assert len(channel()) == 1                  # acknowledged: no daily alert
    daily(domain_days=6)
    assert "expires in 6 days" in parts(browser.text("/"))[1] and len(channel()) == 2


def test_it_returns_after_being_solved(browser, daily, channel):
    daily(php_fatals=2)
    assert "1 with warnings" in browser.text("/")
    assert "with warnings" not in ack(browser, "alert:fatal")
    daily(php_fatals=3)
    assert len(channel()) == 1
    daily()
    assert channel()[-1]["title"].startswith("SOLVED") and not any(parts(browser.text("/"))[2:])
    daily(php_fatals=1)
    assert "1 fatal PHP error" in parts(browser.text("/"))[1] and len(channel()) == 3


def test_only_new_alarms_are_sent(browser, daily, channel):
    daily(php_fatals=2)
    ack(browser, "alert:fatal")
    daily(php_fatals=2, tls_days=10)
    assert "SSL certificate" in channel()[-1]["body"] and "fatal" not in channel()[-1]["body"]


def test_nothing_stays_hidden_for_good(db, browser, daily, channel, monkeypatch):
    daily(domain_days=20)
    ack(browser, "alert:domain")
    entry = json.loads(db.one("SELECT acks FROM monitors")[0])["alert:domain"]
    assert round((entry["until"] - entry["at"]) / DAY) == 7
    entry["until"] = time.time() - 1
    db.run("UPDATE monitors SET acks=?", (json.dumps({"alert:domain": entry}),))
    assert "expires in 20 days" in parts(browser.text("/"))[1]
    daily(domain_days=19)
    assert len(channel()) == 2


def test_missing_wordpress_data_does_not_forget(db, browser, daily):
    daily(wp={"version": "7", "plugins_to_update": ["a"]})
    ack(browser, "alert:updates-new")
    daily(plugin_error="No answer")
    assert "alert:updates-new" in db.one("SELECT acks FROM monitors")[0]
    daily(wp={"version": "7"})
    assert "alert:updates-new" not in db.one("SELECT acks FROM monitors")[0]


def test_down_is_on_top_and_reminders_stop(db, engine, browser, add, channel):
    m, now = add(name="Shop"), time.time()
    for i in range(3):
        engine.record(db.one("SELECT * FROM monitors"), False, None, "HTTP 500", now + i)
    page = browser.text("/")
    assert "HTTP 500" in parts(page)[0] and "HTTP 500" not in parts(page)[1] and "1 with problems" in page
    page = ack(browser, "down")
    assert not parts(page)[0] and "HTTP 500" in parts(page)[2] and "1 with problems" in page      # it is still down, and says so
    engine._reminders(now + 7 * 3600)
    assert [a["event"] for a in channel()] == ["down"]
    engine._reminders(now + 8 * DAY)
    assert channel()[-1]["title"].startswith("STILL DOWN")
    engine.record(db.one("SELECT * FROM monitors"), True, 5, "HTTP 200", now + 8 * DAY + 60)
    assert channel()[-1]["title"].startswith("UP") and db.one("SELECT acks FROM monitors WHERE id=?", (m["id"],))[0] == "{}"


def test_hosting_account(db, engine, browser, channel, monkeypatch):
    db.run("INSERT INTO connections (name, target) VALUES ('Host', 'user@server.example.com')")
    monkeypatch.setattr(engine.ssh, "account", lambda c: {"disk_gb": 9.0, "disk_pct": 91.0, "files": 5, "db_mb": 1})
    engine.run_account(1)
    assert "1 with warnings" in browser.text("/")
    page = ack(browser, "alert:disk", "c1")
    assert "91.0% full" in parts(page)[2] and "with warnings" not in page
    engine.run_account(1)
    assert len(channel()) == 1


def test_acknowledge_all(browser, daily):
    daily(domain_days=20, php_fatals=9, cert=1, wp={"cron_overdue": 9, "new_users": 9})
    down, messages, seen = parts(browser.post("/acknowledge", {"action": "all"}).get_data(as_text=True))
    assert "Nothing new" in messages and "2 for information" in messages and "2 acknowledged" in seen
    assert "4 acknowledged" in parts(browser.post("/acknowledge", {"action": "all-info"}).get_data(as_text=True))[2]


def test_wrong_requests_change_nothing(db, browser, daily):
    daily(domain_days=41)
    for target, code in (("m1", "alert:domain"), ("m9", "alert:domain-early"), ("x1", "down"), ("", ""), ("m1", "down")):
        assert "gone already" in ack(browser, code, target)
    assert db.one("SELECT acks FROM monitors")[0] == "{}"


def test_limited_people(db, browser, person, world):  # noqa: F811
    db.run("UPDATE monitors SET problems='[[\"tls\", \"Alarm-text\", \"warning\", 1]]', status='up' WHERE kind='site'")
    looker, helper = person("looker", monitor=[world["mine"]]), person("helper", monitor=[world["mine"]], may=["ack"])
    assert ">Acknowledge<" not in looker.text("/")
    assert looker.client.post("/acknowledge", data={"csrf": looker.token("/account"), "target": f"m{world['mine']}", "code": "alert:tls"}).status_code == 404
    send = lambda **kw: helper.client.post("/acknowledge", data={"csrf": helper.token("/account"), **kw})
    send(target=f"m{world['other']}", code="alert:tls")
    send(target="c1", code="alert:account")
    assert not db.one("SELECT 1 FROM monitors WHERE acks != '{}'") and db.one("SELECT acks FROM connections")[0] == "{}"
    send(action="all")
    assert [r["id"] for r in db.all("SELECT id FROM monitors WHERE acks != '{}'")] == [world["mine"]]
    assert "by helper" in browser.text("/") and "by helper" not in looker.text("/") and "acknowledged" in looker.text("/")


def test_information_stays_away_longer(db, browser, daily):
    daily(domain_days=41, tls_days=10)
    ack(browser, "alert:domain-early")
    ack(browser, "alert:tls")
    saved = json.loads(db.one("SELECT acks FROM monitors")[0])
    assert [round((saved[c]["until"] - saved[c]["at"]) / DAY) for c in ("alert:domain-early", "alert:tls")] == [acks.DAYS_INFO, acks.DAYS] == [30, 7]
