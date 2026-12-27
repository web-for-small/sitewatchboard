"""Broken links and the contact form: a real walk through a small website on this computer."""
import json
import time

import pytest
from conftest import Site

from sitewatchboard import health, links, net

FORM = '<form><input name="n"><input type="email" name="e"><textarea name="m"></textarea><button>Send</button></form>'


def page(text, status=200, kind="text/html; charset=utf-8"):
    return lambda handler, body: (status, {"Content-Type": kind}, text.encode())


@pytest.fixture
def two(site, monkeypatch):
    """The website, and another one it links to. Both count as public."""
    monkeypatch.setattr(net, "is_public", lambda address: not address.startswith("::"))
    other = Site()
    site.status, site.body = 404, b"no"
    site.routes["/"] = page(f'''<base href="/"><a href="about/#team">About</a> <a href="/shop?add-to-cart=5">Buy</a> <a href="?p=7">Old</a> <a href="mailto:a@b.example">Mail</a> <a href="#top">Top</a><a href="/wp-login.php?action=logout">Out</a>
        <a href="{other.url}good">Good</a><a href="{other.url}gone">Gone</a><a href="{other.url}refused">Shop</a> <a rel="nofollow sponsored" href="{other.url}ad">Ad</a><img src="/logo.png"><a href="http://">Nothing</a>''')
    site.routes["/about/"] = page('<a href="/">Home</a><a href="/missing">Missing</a><a href="/missing/?x=1">Filter</a>')
    site.routes["/logo.png"] = page("x", kind="image/png")
    other.routes = {"/good": page("ok"), "/refused": page("no robots", 403)}
    other.status = 404
    yield site, other
    other.close()


def walk(site, old=None, day="2026-05-01", full=True):
    return links.inspect(site.url, old, 1000.0, day, full, 0)


def paths(server):
    return [s[1] for s in server.seen]


def test_walk(two):
    site, other = two
    first = walk(site)
    # "?p=7" is an address of its own, and this small server answers it with the homepage
    assert set(first["bad"]) == {site.url + "missing", other.url + "gone", "http://"} and first["bad"][site.url + "missing"] == {"why": "HTTP 404", "first": "2026-05-01", "last": "2026-05-01", "days": 1, "pages": [site.url + "about/"]}
    assert first["unsure"] == [[other.url + "refused", "HTTP 403", site.url]] and first["pages"] == 3 and not first["cut"]
    assert not [p for p in paths(site) if "cart" in p or "logout" in p or "x=1" in p] and "/ad" not in paths(other) and paths(site).count("/about/") == 1
    assert links.summary(first) == {"broken": 0, "once": 3, "unsure": 1, "pages": 3, "links": first["links"], "cut": False, "full": 1000.0}


def test_only_the_second_day_makes_a_link_broken(two):
    site, other = two
    first = walk(site)
    assert links.summary(walk(site, first))["broken"] == 0         # the same day again proves nothing
    other.routes["/gone"] = page("back")
    site.seen.clear()
    other.seen.clear()
    second = walk(site, first, "2026-05-02", full=False)
    assert set(second["bad"]) == {site.url + "missing", "http://"} and links.summary(second)["broken"] == 2 and second["bad"][site.url + "missing"]["first"] == "2026-05-01"
    assert paths(other) == ["/gone"] and "/logo.png" not in paths(site) and second["full"] == first["full"] and second["unsure"] == first["unsure"]
    site.routes["/about/"] = page("the link was removed")
    assert set(walk(site, second, "2026-05-03", full=False)["bad"]) == {"http://"}


def test_what_is_not_known_stays(two):
    site, _ = two
    first = walk(site)
    site.routes["/about/"] = page("busy", 503)
    second = walk(site, first, "2026-05-02", full=False)
    assert site.url + "missing" not in second["bad"]        # the whole page is gone, and the next full walk reports that
    site.status = 429
    site.routes.clear()
    third = walk(site, first, "2026-05-02", full=False)
    assert third["bad"] == first["bad"]


def test_a_closed_homepage_says_nothing_about_links(two):
    site, _ = two
    site.routes["/"] = page("oops", 500)
    assert walk(site) is None


def test_limits(two, monkeypatch):
    site, _ = two
    site.routes["/"] = page("".join(f'<a href="/p{i}">x</a>' for i in range(30)))
    site.status = 200
    monkeypatch.setattr(links, "PAGES", 5)
    found = walk(site)
    assert found["cut"] and len(paths(site)) <= 31
    monkeypatch.setattr(links, "LINKS", 10)
    site.seen.clear()
    assert walk(site)["cut"] and len(paths(site)) <= 11
    monkeypatch.setattr(links, "SECONDS", 0)
    assert walk(site) is None           # no time at all: nothing is known


def test_a_website_that_refuses_is_left_alone(two):
    site, other = two
    site.routes["/"] = page("".join(f'<a href="{other.url}r{i}">x</a>' for i in range(20)))
    other.status = 429
    found = walk(site)
    assert len(paths(other)) == links.REFUSALS and len(found["unsure"]) == 20 and not found["bad"]


def test_no_way_into_the_private_network(site, monkeypatch):
    """A website must not be able to make this monitor open addresses at home."""
    inside = Site()
    site.routes["/"] = page(f'<a href="{inside.url}secret">x</a>')
    found = links.inspect(site.url, None, 1.0, "2026-05-01", True, 0)
    assert not inside.seen and found["unsure"][0][1] == "Leads into a private network"
    monkeypatch.setattr(links, "_public", lambda url: True)     # on a public website such a link is broken for everybody
    monkeypatch.setattr(links.Walk, "_read", lambda self, url: self.seen.add(url) or self.found.setdefault(inside.url, {"pages": [url], "page": False}) and [])
    found = links.inspect(site.url, None, 1.0, "2026-05-01", True, 0)
    assert not inside.seen and found["bad"][inside.url]["why"] == "Leads into a private network"
    inside.close()


@pytest.mark.parametrize("status, error, own, verdict", [
    (200, "", False, "ok"), (404, "", False, "bad"), (410, "", True, "bad"), (403, "", True, "unsure"), (999, "", False, "unsure"), (400, "", False, "unsure"), (500, "", False, "bad"), (503, "", False, "unsure"), (503, "", True, "bad"),
    (0, "DNS: a.example was not found", False, "bad"), (0, "Connection timed out", False, "unsure"), (0, "Connection timed out", True, "bad"), (0, "SSL certificate problem: certificate has expired", False, "bad"),
    (0, "SSL certificate problem: unable to get local issuer certificate", False, "unsure"), (0, "Too many redirects", False, "unsure")])
def test_verdicts(status, error, own, verdict):
    assert links.judge(status, error, own) == verdict


def test_broken_html_is_no_problem():
    for text in ("<a href='/x'", "<![foo[<a href=/x>", "<a href=/x><a href=/x", "\0<a href='http://[::1'>x</a>", "<" * 5000, "<a href>x</a><img src>"):
        links.Page("https://a.example/", text)
    assert links.Page("https://a.example/a/b", '<a href="../c?x=1&amp;y=2#z">').links == {"https://a.example/c?x=1&y=2": False}


# ---------- the contact form ----------
def test_contact_form(site):
    site.body = FORM.encode()
    assert health.contact_form(site.url) == {"problem": ""}
    for other in ('<form><input type="search"></form>', '<form><input name="n"><input type="email"></form>', "<textarea></textarea>", '<form><input type="hidden"><input type="hidden"><input type="submit"></form>', "[contact-form-7 id=5]", '<form><textarea name="comment"></textarea></form>'):
        site.body = other.encode()
        assert health.contact_form(site.url) == {"problem": "The contact form is missing on its page"}, other
    site.status = 404
    assert health.contact_form(site.url) == {"problem": "The page with the contact form does not open: HTTP 404"}


# ---------- in the app ----------
def test_from_the_walk_to_the_dashboard(two, engine, db, add, browser, channel, monkeypatch):
    site, other = two
    m = add(url=site.url, name="My-shop")
    monkeypatch.setattr(engine, "walker", type("Now", (), {"submit": lambda self, job: job()})())
    monkeypatch.setattr(links, "inspect", lambda *a, real=links.inspect, **k: real(*a[:5], 0, None))
    db.run("INSERT INTO daily VALUES (?, ?, ?)", (m["id"], db.day(), json.dumps({"http": {"status": 200}})))
    now = time.time()
    engine._links(now)
    assert engine.result(m["id"], "links") == (None, 0)             # not before the website answered once
    db.run("UPDATE monitors SET status='up'")
    engine._links(now)
    data, due = engine.result(m["id"], "links")
    assert len(data["bad"]) == 3 and now < due <= now + 2 * 86400 and "Once so far" in browser.text(f"/monitors/{m['id']}") and not json.loads(db.one("SELECT problems FROM monitors")[0])
    seen = len(site.seen)
    engine._links(now + 60)
    assert len(site.seen) == seen
    yesterday = db.day(now - 86400)
    for b in data["bad"].values():
        b.update(first=yesterday, last=yesterday)
    db.run("UPDATE results SET data=?, due=1", (json.dumps(data),))
    engine._links(now)
    page = browser.text(f"/monitors/{m['id']}")
    assert "/missing" in page and "/about/" in page and "Once so far" not in page and "1 could not be checked" in page and "3 broken links" in browser.text("/")
    assert not channel()                                             # information only: no message on the phone
    browser.post(f"/monitors/{m['id']}/links")
    assert engine.result(m["id"], "links")[1] == 0
    browser.post("/settings/measurements", {"measure-tls": "on"})
    db.run("UPDATE results SET due=0")
    seen = len(site.seen)
    engine._links(now)
    assert len(site.seen) == seen and "broken links" not in browser.text("/") and "/missing" not in browser.text(f"/monitors/{m['id']}")


def test_a_new_address_forgets_the_old_links(db, add):
    from sitewatchboard import forms
    m = add(url="https://a.example")
    db.run("INSERT INTO results VALUES (?, 'links', 5, '{}')", (m["id"],))
    forms.save_monitor(db, {"name": "x"}, m)
    assert db.one("SELECT 1 FROM results")
    forms.save_monitor(db, {"url": "https://b.example/"}, m)
    assert not db.one("SELECT 1 FROM results")
