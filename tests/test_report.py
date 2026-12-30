"""The monthly report."""
import datetime as dt
import json
import time

import pytest
from test_users import person, world  # noqa: F401

from sitewatchboard import report

GOOD = {"http": {"status": 200}, "tls_days": 60, "domain_days": 200, "blacklist": {"listed": []}, "links": {"broken": 0, "links": 80, "pages": 9, "once": 0, "unsure": 0, "cut": False, "full": 1}, "form": {"problem": ""}}
WP = {"version": "7.0", "php": "8.3.1", "core_updates": 0, "plugins_to_update": [], "themes_to_update": [], "core_checksums_ok": True, "plugins_changed": []}


@pytest.fixture
def april(db, add):
    """A website in April 2026: updates on the 1st and the 3rd, an outage on the 10th, a backup nearly every day."""
    job = add("push", name="Nightly")
    m = add(name="★ My-shop", backup_id=job["id"], source="plugin", secret="s" * 40)
    at = lambda day, hour=0, month=4: dt.datetime(2026, month, day, hour, tzinfo=dt.timezone.utc).timestamp()
    db.run("UPDATE monitors SET created=?", (at(1, month=3),))

    def store(day, **wp):
        db.run("INSERT INTO daily VALUES (?, ?, ?)", (m["id"], day, json.dumps({**GOOD, "wp": {**WP, **wp}, "log": {"requests": 100, "auth": {"login_posts": 5}}, "psi": {"mobile": {"score": 60 + int(day[-2:]), "access": 100, "seo": 92, "lcp_ms": 2100, "cls": 0.012, "tbt_ms": 40}, "desktop": {"score": 99, "seo": 92}}})))
    store("2026-03-31", plugins_to_update=["seo"])
    for day in range(1, 31):
        db.run("INSERT INTO uptime (monitor_id, day, up_s, down_s, checks, failed, timed, ms_sum) VALUES (?, ?, ?, ?, 288, ?, 288, 28800)", (m["id"], f"2026-04-{day:02d}", 86400 - (3600 if day == 10 else 0), 3600 if day == 10 else 0, 12 if day == 10 else 0))
        if day != 20:
            db.run("INSERT INTO uptime (monitor_id, day, up_s, checks, failed) VALUES (?, ?, 86400, 1, ?)", (job["id"], f"2026-04-{day:02d}", int(day == 21)))
        store(f"2026-04-{day:02d}", version="7.0" if day < 3 else "7.1", themes_to_update=["blue"] if day > 28 else [])
    db.run("INSERT INTO outages (monitor_id, started, ended, reason) VALUES (?, ?, ?, 'HTTP 500')", (m["id"], at(10, 8), at(10, 9)))
    db.run("INSERT INTO outages (monitor_id, started, ended, reason) VALUES (?, ?, ?, 'other month')", (m["id"], at(10, 8, 3), at(10, 9, 3)))
    db.run("INSERT INTO maintenance (starts, ends) VALUES (?, ?)", (at(5), at(5, 2)))
    return m


def test_report(db, april):
    r = report.build(db, april, "2026-04")
    rows = {k: v for _, part in r["sections"] for k, v in part}
    assert (r["title"], r["uptime"], r["partial"], len(r["outages"]), r["backups"]) == ("April 2026", 99.86, False, 1, "28 / 30")
    assert r["updates"] == [("1 April", "seo (plugin)"), ("3 April", "WordPress 7.0 to 7.1")]
    assert rows["Longest outage"] == "1 h 0 min" and rows["Average answer time"] == "100 ms" and rows["Planned work"].startswith("2 h 0 min") and rows["Updates waiting now"] == "1"
    assert rows["WordPress files compared with the original"] == "30 times, no changes" and rows["Login attempts"] == "150" and rows["Requests to the server"] == "3,000" and rows["Speed"] == "phone 90 (61 at the first test of the month), computer 99"
    assert rows["Easy to use for everyone (accessibility)"] == "phone 100" and rows["Basics for search engines (SEO), not the place in Google"] == "phone 92, computer 92" and "Good technical practice" not in rows
    assert rows["Main content visible on a phone"] == "after 2.1 s on average, good is up to 2.5 s" and rows["Layout jumps on a phone"].startswith("0.01 ") and rows["Phone does not react while loading"].startswith("40 ms ")
    assert rows["Links on the website"] == "80 checked, none broken" and rows["Contact form"] == "is on its page" and rows["Domain name paid for"] == "200 more days"


def test_a_website_without_wordpress(db, add):
    m = add()
    db.run("INSERT INTO uptime (monitor_id, day, up_s, checks) VALUES (?, ?, 100, 2)", (m["id"], db.day()))
    r = report.build(db, m, db.day()[:7])
    assert r["uptime"] == 100 and r["partial"] and r["updates"] is None and r["backups"] is None and [name for name, _ in r["sections"]] == ["Availability"]
    assert report.build(db, m, "2020-01")["uptime"] is None


def test_short_interruptions_are_named(db, add, april):
    row = lambda m, month: {k: v for k, v in report.build(db, m, month)["sections"][0][1]}.get("Short interruptions")
    assert row(april, "2026-04") is None        # all the time down belongs to the outage
    db.run("UPDATE uptime SET down_s=300, failed=1 WHERE monitor_id=? AND day='2026-04-12'", (april["id"],))
    assert row(april, "2026-04") == "5 min in all, too short to count as outages"
    m = add(name="Other", url="https://other.example/")
    db.run("INSERT INTO uptime (monitor_id, day, up_s, down_s, checks, failed) VALUES (?, '2026-04-02', 86101, 299, 289, 1)", (m["id"],))
    assert row(m, "2026-04") == "1 failed check, too short to count as an outage"
    db.run("UPDATE uptime SET failed=2 WHERE monitor_id=?", (m["id"],))
    assert row(m, "2026-04") == "2 failed checks, too short to count as an outage"
    db.run("UPDATE uptime SET failed=0, down_s=0 WHERE monitor_id=?", (m["id"],))
    assert row(m, "2026-04") is None


def test_uptime_is_never_rounded_up():
    assert report.percent(999999, 1) == 99.99 and report.percent(0, 0) is None


def test_pages(browser, db, april):
    page = browser.text("/reports")
    assert "April 2026" in page and "My-shop" in page and "99.86%" in page
    page = browser.text(f"/monitors/{april['id']}/report?month=2026-04")
    assert "Website report" in page and "HTTP 500" in page and "other month" not in page and "★" not in page and "Anna&#39;s sites" in page
    db.set(report_from="Web <b>")
    browser.post(f"/monitors/{april['id']}/note", {"month": "2026-04", "note": "New prices\r\n<script>x</script>\0"})
    page = browser.text(f"/monitors/{april['id']}/report?month=2026-04")
    assert "What we did" in page and "<p>New prices</p>" in page and "&lt;script&gt;" in page and "<script>x" not in page and "Web &lt;b&gt;" in page
    browser.post(f"/monitors/{april['id']}/note", {"month": "2026-04", "note": " "})
    assert not db.one("SELECT 1 FROM results")
    for wrong in ("?month=2026-13", "?month=x", "?month=2020-01"):
        assert browser.get(f"/monitors/{april['id']}/report{wrong}").status_code == 404 and browser.get(f"/reports{wrong}").status_code == 404
    assert browser.post(f"/monitors/{april['id']}/note", {"month": "links"}).status_code == 404 and browser.get(f"/monitors/{april['backup_id']}/report").status_code == 404


def test_the_list_has_the_groups_of_the_dashboard(browser, db, add):
    from sitewatchboard import forms
    forms.add_group(db, "Customers")
    forms.add_group(db, "Empty")
    forms.add_group(db, "Mine")
    db.run("UPDATE groups SET position = CASE name WHEN 'Mine' THEN 0 ELSE 5 END")
    for name, group in (("B-site", 1), ("★ A-site", 1), ("Own-site", 3), ("Loose-site", None)):
        m = add(url=f"https://{name.strip('★ ').lower()}.example", name=name, group_id=group)
        db.run("INSERT INTO uptime (monitor_id, day, up_s, checks) VALUES (?, '2026-04-02', 100, 2)", (m["id"],))
    assert [(g["name"], [r[0]["name"] for r in g["rows"]]) for g in report.overview(db, "2026-04")] == [("Mine", ["Own-site"]), ("Customers", ["★ A-site", "B-site"]), ("Other websites", ["Loose-site"])]
    page = browser.text("/reports?month=2026-04")
    assert page.count('<details class="fold"') == 3 == page.count('" open>') and "2 sites" in page and "Empty" not in page
    browser.client.set_cookie("folded", "messages.r1")
    assert browser.text("/reports?month=2026-04").count('" open>') == 2
    db.run("UPDATE monitors SET group_id=NULL")
    assert [g["name"] for g in report.overview(db, "2026-04")] == ["Websites"]


def test_customers_see_only_their_own_report(person, world, db):  # noqa: F811
    for i in (world["mine"], world["other"]):
        db.run("INSERT INTO uptime (monitor_id, day, up_s, checks) VALUES (?, '2026-04-02', 100, 2)", (i,))
    b = person(monitor=[world["mine"]])
    page = b.text("/reports")
    assert "Mine-site" in page and "Other-site" not in page
    assert ">Report</a>" in b.text(f"/monitors/{world['mine']}") and ">Maintenance</a>" not in b.text(f"/monitors/{world['mine']}")
    page = b.text(f"/monitors/{world['mine']}/report?month=2026-04")
    assert "Website report" in page and "What we did" not in page
    assert b.get(f"/monitors/{world['other']}/report?month=2026-04").status_code == 404 and b.post(f"/monitors/{world['mine']}/note", {"month": "2026-04", "note": "x"}).status_code == 404


def test_the_first_day_of_the_month(engine, db, april, channel):
    at = lambda day, hour: dt.datetime(2026, 5, day, hour, tzinfo=dt.timezone.utc).timestamp()
    engine._month_end(at(1, 9))
    assert not channel()                    # information is only sent to those who want it
    db.set(reported_month="")
    db.run("UPDATE channels SET picks='{\"report\": \"always\"}'")
    db.set(public_url="https://board.example")
    engine._month_end(at(1, 3))
    engine._month_end(at(9, 9))
    assert not channel()
    engine._month_end(at(1, 9))
    engine._month_end(at(2, 9))
    assert [(x["title"], x["link"]) for x in channel()] == [("Reports for April 2026 are ready", "https://board.example/reports?month=2026-04")] and "My-shop" in channel()[0]["body"] and "Nightly" not in channel()[0]["body"]


def test_months_come_from_stored_days(db, april):
    assert report.months(db) == ["2026-04"] and time.time() > 0
