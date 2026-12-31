import csv
import datetime as dt
import io
import json

import pytest

from sitewatchboard import graphs
from sitewatchboard.db import MIGRATIONS, Database

TODAY = dt.date(2026, 12, 31)


@pytest.fixture
def fill(db):
    def fill(m, records):
        """records: {days ago: data of the daily check}"""
        with db.write() as con:
            for ago, data in records.items():
                con.execute("INSERT INTO daily VALUES (?, ?, ?)", (m["id"], (TODAY - dt.timedelta(days=ago)).isoformat(), json.dumps(data)))
    return fill


def logins(n):
    return {"log": {"auth": {"login_posts": n}}}


def folder(n):
    return {"wp": {"folder_mb": n}}


def test_counted_things_belong_to_the_day_before(db, add, fill):
    m = add()
    fill(m, {0: logins(5), 1: logins(0), 2: logins(7)})
    r = graphs.build(db, "logins", [m], "30", TODAY)
    g = r["graphs"][0]
    assert r["label"] == "Login attempts per day" and r["counted"] and r["step"] == "day"
    assert g["values"] == {dt.date(2026, 12, 30): 5, dt.date(2026, 12, 29): 0, dt.date(2026, 12, 28): 7}
    assert g["text"] == "12 in total, 4 a day" and "Wed 30 Dec 2026 · 5" in g["svg"]


def test_the_period_has_as_many_days_as_it_says(db, add, fill):
    m = add()
    fill(m, {i: {**logins(1), **folder(10)} for i in range(20)})
    for code, last in (("logins", dt.date(2026, 12, 30)), ("folder_mb", TODAY)):
        r = graphs.build(db, code, [m], "7", TODAY)
        assert len(r["slots"]) == 7 and r["slots"][-1] == last and len(r["graphs"][0]["values"]) == 7


def test_a_size_shows_its_change_and_a_gap_stays_a_gap(db, add, fill):
    m = add()
    fill(m, {0: folder(302.5), 1: folder(301), 3: folder(300)})
    r = graphs.build(db, "folder_mb", [m], "30", TODAY)
    g = r["graphs"][0]
    assert not r["counted"] and len(r["slots"]) == 4 and g["change"] == 2.5
    assert g["text"] == "302.5 MB now, +2.5 MB since 28 Dec 2026" and "Tue 29 Dec 2026 · no value" in g["svg"]


def test_long_times_become_weeks_and_old_months_stay(db, add, fill):
    m = add()
    fill(m, {i: folder(100 + i % 7) for i in range(200)})
    r = graphs.build(db, "folder_mb", [m], "365", TODAY)
    assert r["step"] == "week" and all(d.weekday() == 0 for d in r["slots"])
    assert r["graphs"][0]["values"][dt.date(2026, 12, 21)] == pytest.approx(103)
    db.run("INSERT INTO monthly VALUES (?, '2025-11', 90, 10, 0, 0, 2, 300, 1, 2, ?)", (m["id"], json.dumps({"folder_mb": [150, 3]})))
    r = graphs.build(db, "folder_mb", [m], "all", TODAY)
    assert r["step"] == "month" and r["slots"][0] == dt.date(2025, 11, 1) and r["graphs"][0]["values"][dt.date(2025, 11, 1)] == 50
    assert graphs.build(db, "uptime", [m], "all", TODAY)["graphs"][0]["values"] == {dt.date(2025, 11, 1): 90}
    assert graphs.build(db, "resp", [m], "all", TODAY)["graphs"][0]["values"] == {dt.date(2025, 11, 1): 150}


def test_every_measurement_can_be_drawn(db, add, fill):
    m = add()
    fill(m, {0: {}, 1: folder(3)})
    for _, rows in graphs.choices(True):
        for code, label in rows:
            assert "yesterday" not in label
            graphs.build(db, code, [], "all", TODAY)
            if code not in graphs.ACCOUNT:
                graphs.build(db, code, [m], "all", TODAY)


def test_what_is_switched_off_is_not_drawn(db, add, fill):
    m = add()
    fill(m, {0: folder(3), 1: folder(3)})
    db.run("INSERT INTO monthly VALUES (?, '2025-11', 0, 0, 0, 0, 0, 0, 1, 2, ?)", (m["id"], json.dumps({"folder_mb": [150, 3]})))
    db.set(off=["folder"])
    r = graphs.build(db, "folder_mb", [m], "all", TODAY)
    assert r["graphs"] == [] and r["empty"] == [m["name"]]


@pytest.mark.parametrize("values", [[5], [0, 0], [100, 100], [300.6, 301], [0.001, 0.004], [-3, 4], [1e6, 2e6]])
def test_the_scale_has_room_for_every_value(values):
    low, high = graphs.room(values)
    assert low < high and low <= min(values) and high >= max(values) and high - low >= 0.0199 * max(values)


def test_numbers_are_short():
    assert [graphs.show(v, "MB") for v in (1234.5, 34.25, 8.80, 0.10, 0.009, 0, -0.1)] == ["1,234 MB", "34.2 MB", "8.8 MB", "0.1 MB", "0.009 MB", "0 MB", "-0.1 MB"]
    assert [graphs.show(v, "%") for v in (99.96, 99.999, 100, 88.0, 0.29)] == ["99.96%", "99.99%", "100%", "88%", "0.29%"] and graphs.show(2.5, "", True) == "+2.5"


def account(db):
    db.run("INSERT INTO connections (name, target) VALUES ('Hosting', 'x@example.com')")
    return db.one("SELECT * FROM connections")


def test_the_figures_of_a_hosting_account_are_stored_once_a_day(db, engine, monkeypatch):
    c = account(db)
    for gb in (8.5, 8.8):
        monkeypatch.setattr(engine.ssh, "account", lambda c, gb=gb: {"disk_gb": gb, "disk_pct": 40.0, "files": 10})
        engine.run_account(c["id"])
    monkeypatch.setattr(engine.ssh, "account", lambda c: {"error": "no answer"})
    engine.run_account(c["id"])
    assert [json.loads(r["data"]) for r in db.all("SELECT data FROM account_daily")] == [{"disk_gb": 8.8, "disk_pct": 40.0, "files": 10}]
    r = graphs.build(db, "disk_gb", [c], "30", dt.date.fromisoformat(db.day()))
    assert r["graphs"][0]["text"] == "8.8 GB now"
    db.run("DELETE FROM connections")
    assert not db.all("SELECT * FROM account_daily")


def test_the_update_keeps_the_last_figures_of_an_account(tmp_path, monkeypatch):
    from sitewatchboard import db as module
    path = str(tmp_path / "old.db")
    monkeypatch.setattr(module, "MIGRATIONS", MIGRATIONS[:9])
    old = Database(path)
    for name, data in (("A", '{"disk_gb": 8.8}'), ("B", '{"error": "no"}'), ("C", None)):
        old.run("INSERT INTO connections (name, target, last_day, last_data) VALUES (?, 'x', '2026-12-31', ?)", (name, data))
    monkeypatch.undo()
    assert [tuple(r) for r in Database(path).all("SELECT day, data FROM account_daily")] == [("2026-12-31", '{"disk_gb": 8.8}')]


def test_the_page_and_the_csv(browser, db, add, fill):
    one, two = add(name="One"), add(name="=Two", url="https://two.example.com")
    today = dt.date.fromisoformat(db.day())
    for m, n in ((one, 3), (two, 1234)):
        for ago in (0, 1):
            db.run("INSERT INTO daily VALUES (?, ?, ?)", (m["id"], (today - dt.timedelta(days=ago)).isoformat(), json.dumps(logins(n))))
    page = browser.text("/graphs")
    assert "2,468 in total, 1,234 a day" in page and page.count("<figure>") == 2 and 'href="/graphs"' in page
    assert browser.text(f"/graphs?what=logins&where=m{one['id']}&same=1").count("<figure>") == 1
    rows = list(csv.reader(io.StringIO(browser.text("/graphs.csv?what=logins"))))
    assert rows[0] == ["Day", "'=Two", "One"] and [r[1:] for r in rows[1:]] == [["1234", "3"]] * 2
    assert "Nothing stored for this choice" in browser.text("/graphs?what=folder_mb")
    for bad in ("what=nothing", "period=5", "where=m999", "where=x"):
        assert browser.get(f"/graphs?{bad}").status_code == 404
