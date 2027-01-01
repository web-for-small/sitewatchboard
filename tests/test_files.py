"""Style and script files that a page needs but that are gone."""
import json
import time

import pytest

from sitewatchboard import links, net

GONE = lambda h, b: (404, {}, b"")  # noqa: E731
FINE = lambda h, b: (200, {}, b"x")  # noqa: E731
HOME = b"""<link rel='stylesheet' href='/a.css?ver=1'><link rel="icon" href="/icon.png"><script src="/b.js"></script><script src="/b.js"></script>
<script type="litespeed/javascript" data-src="/late.js"></script><script data-src="/never.js"></script><img src="/photo.jpg"><script>var x = 1</script>
<script src="https://other.example/c.js"></script>"""


@pytest.fixture
def shop(site, add):
    site.body = HOME
    for path in ("/a.css", "/b.js", "/late.js"):
        site.routes[path] = FINE
    for path in ("/icon.png", "/photo.jpg", "/never.js"):
        site.routes[path] = GONE
    return add(url=site.url, name="My-shop")


def stored(db):
    return json.loads(db.one("SELECT data FROM results WHERE kind='files'")["data"])


def test_only_style_and_script_files_of_this_website(site, shop):
    assert links.files([site.url], {}) == {"files": 3, "bad": {}}
    assert sorted(s[1] for s in site.seen) == ["/", "/a.css?ver=1", "/b.js", "/late.js"]
    site.routes["/late.js"] = site.routes["/a.css"] = GONE
    assert links.files([site.url], {})["bad"] == {site.url + "a.css?ver=1": {"why": "HTTP 404", "page": site.url}, site.url + "late.js": {"why": "HTTP 404", "page": site.url}}


@pytest.mark.parametrize("status, bad", [(200, False), (403, False), (429, False), (404, True), (410, True), (500, True)])
def test_a_refusal_proves_nothing(site, shop, status, bad):
    site.routes["/b.js"] = lambda h, b: (status, {}, b"")
    assert bool(links.files([site.url], {})["bad"]) == bad


def test_what_was_not_seen_stays_as_it_was(site, shop):
    page, file = site.url + "contact/", site.url + "form.js"
    old = {file: {"why": "HTTP 404", "page": page}, site.url + "old.js": {"why": "HTTP 404", "page": site.url}, site.url + "x.js": {"why": "HTTP 404", "page": site.url + "not-watched/"}}
    site.routes["/contact/"] = lambda h, b: (500, {}, b"")
    assert links.files([site.url, page], old)["bad"] == {file: old[file]}      # that page did not open
    site.routes["/contact/"] = lambda h, b: (200, {}, b"<script src=/form.js></script>")
    site.routes["/form.js"] = FINE
    assert links.files([site.url, page], old) == {"files": 4, "bad": {}}
    site.status = 500
    assert links.files([site.url], old) is None


def test_the_limits(site, shop, monkeypatch):
    site.status, site.body = 200, b"".join(b"<script src='/%d.js'></script>" % i for i in range(links.PARTS + 20))
    before = len(site.seen)
    assert links.files([site.url], {})["files"] == links.PARTS + 20 and len(site.seen) - before == links.PARTS + 1
    monkeypatch.setattr(links, "PARTS_SECONDS", -1)
    assert links.files([site.url], {}) is None


def test_alert_after_two_failures_and_all_clear(engine, db, site, shop, browser, channel):
    engine.run_files(shop["id"])
    assert "3 OK" in browser.text(f"/monitors/{shop['id']}") or not db.one("SELECT 1 FROM daily")
    site.routes["/a.css"] = GONE
    engine.run_files(shop["id"])
    assert not channel() and time.time() + 290 < engine.next_files[shop["id"]] < time.time() + 301
    assert "Once so far" in browser.text(f"/monitors/{shop['id']}") and "1 style or script file" not in browser.text("/")
    engine.run_files(shop["id"])
    engine.run_files(shop["id"])
    assert [x["title"] for x in channel()] == ["FILES MISSING: My-shop"] and channel()[0]["severity"] == "warning"
    assert "a.css?ver=1: HTTP 404" in channel()[0]["body"] and "1 style or script file does not load" in channel()[0]["body"]
    assert "1 style or script file does not load" in browser.text("/") and "a.css?ver=1" in browser.text(f"/monitors/{shop['id']}")
    browser.post("/acknowledge", {"target": f"m{shop['id']}", "code": "files", "action": "add"})
    assert "files" in json.loads(db.one("SELECT acks FROM monitors")[0])
    site.routes["/a.css"] = FINE
    engine.run_files(shop["id"])
    assert [x["title"] for x in channel()][1:] == ["FILES BACK: My-shop"] and json.loads(db.one("SELECT acks FROM monitors")[0]) == {}
    assert "1 style or script file" not in browser.text("/") and stored(db)["bad"] == {}


def test_one_failure_is_forgotten(engine, db, site, shop, channel):
    for route in (GONE, FINE, GONE, FINE):
        site.routes["/b.js"] = route
        engine.run_files(shop["id"])
    assert not channel() and stored(db)["fails"] == 0


def test_reminder(engine, db, site, shop, channel, monkeypatch):
    site.routes["/b.js"], start = GONE, time.time()
    for after in (0, 300, 1200, 300 + 6 * 3600):
        monkeypatch.setattr(time, "time", lambda after=after: start + after)
        engine.run_files(shop["id"])
    assert [x["title"].split(":")[0] for x in channel()] == ["FILES MISSING", "FILES STILL MISSING"]


def test_quiet_during_maintenance_and_without_a_connection(engine, db, site, shop, channel, monkeypatch):
    site.routes["/b.js"], now = GONE, time.time()
    db.run("INSERT INTO maintenance (starts, ends, repeat) VALUES (?, ?, '')", (now - 60, now + 600))
    for _ in range(3):
        engine.run_files(shop["id"])
    assert not channel() and stored(db)["fails"] == 0
    db.run("DELETE FROM maintenance")
    monkeypatch.setattr(net, "online", lambda targets=None: False)
    engine._online = (0, True)
    for _ in range(3):
        engine.run_files(shop["id"])
    assert not channel() and stored(db)["fails"] == 0


def test_when_it_runs(engine, db, shop, add, browser, monkeypatch):
    seen, now = [], time.time()
    for name in ("run_check", "run_pages"):
        monkeypatch.setattr(engine, name, lambda i: None)
    for name in ("_daily", "_links"):
        monkeypatch.setattr(engine, name, lambda now: None)
    monkeypatch.setattr(engine, "run_files", seen.append)
    add("port")
    for status, at, times in (("down", 0, 0), ("up", 0, 1), ("up", 899, 1), ("up", 901, 2)):
        db.run("UPDATE monitors SET status=?", (status,))
        engine.tick(now + at)
        assert len(seen) == times
    db.run("UPDATE monitors SET skip='[\"page_files\"]'")
    engine.tick(now + 2000)
    assert len(seen) == 2


def test_switched_off_or_no_alert_wanted(engine, db, site, shop, browser, channel):
    site.routes["/b.js"] = GONE
    for _ in range(2):
        engine.run_files(shop["id"])
    assert "1 style or script file" in browser.text("/")
    db.run("UPDATE monitors SET skip='[\"page_files\"]'")
    assert "1 style or script file" not in browser.text("/") and "b.js" not in browser.text(f"/monitors/{shop['id']}")
    db.run("UPDATE monitors SET skip='[]', state='paused'")
    assert "1 style or script file" not in browser.text("/")
