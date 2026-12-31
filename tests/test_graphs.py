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
    fill(m, {i: {**folder(100 + i % 7), **logins(1)} for i in range(500)})
    assert graphs.build(db, "folder_mb", [m], "365", TODAY)["step"] == "day"
    assert graphs.build(db, "logins", [m], "365", TODAY)["step"] == "week" and graphs.build(db, "logins", [m], "365", TODAY, together=True)["step"] == "day"
    r = graphs.build(db, "folder_mb", [m], "all", TODAY)
    assert r["step"] == "week" and all(d.weekday() == 0 for d in r["slots"])
    assert r["graphs"][0]["values"][dt.date(2026, 12, 21)] == pytest.approx(103)
    db.run("INSERT INTO monthly VALUES (?, '2025-03', 90, 10, 0, 0, 2, 300, 1, 2, ?)", (m["id"], json.dumps({"folder_mb": [150, 3]})))
    r = graphs.build(db, "folder_mb", [m], "all", TODAY)
    assert r["step"] == "month" and r["slots"][0] == dt.date(2025, 3, 1) and r["graphs"][0]["values"][dt.date(2025, 3, 1)] == 50
    assert graphs.build(db, "uptime", [m], "all", TODAY)["graphs"][0]["values"] == {dt.date(2025, 3, 1): 90}
    assert graphs.build(db, "resp", [m], "all", TODAY)["graphs"][0]["values"] == {dt.date(2025, 3, 1): 150}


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


def test_uptime_and_response_per_hour(db, add):
    m, now = add(), 1798700000
    hour = now // 3600 * 3600
    for ago, failed, ms in ((0, 0, 300), (1, 15, 100), (3, 0, 200), (30, 0, 900)):
        db.run("INSERT INTO hourly VALUES (?, ?, 30, ?, 10, ?, 1, 2)", (m["id"], hour - ago * 3600, failed, ms * 10))
    r = graphs.build(db, "uptime", [m], "1", TODAY, now=now)
    assert r["step"] == "hour" and len(r["slots"]) == 4 and r["graphs"][0]["values"] == {hour: 100, hour - 3600: 50, hour - 3 * 3600: 100}
    r = graphs.build(db, "resp", [m], "7", TODAY, now=now)
    assert len(r["slots"]) == 31 and r["graphs"][0]["values"][hour - 30 * 3600] == 900
    rows = list(graphs.table(r))
    assert rows[0][0] == "Hour" and rows[-1] == [dt.datetime.fromtimestamp(hour, db.tz()).strftime("%Y-%m-%d %H:%M"), 300]
    assert graphs.build(db, "resp", [m], "30", TODAY, now=now)["step"] == "day"


def test_every_value_gets_a_dot_when_there_is_room(db, add, fill):
    m = add()
    fill(m, {i: folder(100 + i) for i in range(20)})
    svg = graphs.build(db, "folder_mb", [m], "30", TODAY)["graphs"][0]["svg"]
    assert svg.count('r="2.5"') == 40           # for the wide and for the narrow graph
    fill(m, {i: folder(100 + i) for i in range(20, 300)})
    assert graphs.build(db, "folder_mb", [m], "365", TODAY)["graphs"][0]["svg"].count('r="2.5"') == 0


def test_several_websites_in_one_graph(db, add, fill):
    sites = [add(name=f"Site <{i}>", url=f"https://s{i}.example.com") for i in range(10)]
    for i, m in enumerate(sites):
        fill(m, {0: folder(100 * i + 1), 1: folder(100 * i + 1)} if i else {2: folder(5)})
    r = graphs.build(db, "folder_mb", sites, "30", TODAY, together=True)
    assert [len(t["keys"]) for t in r["together"]] == [8, 2] and "svg" not in r["graphs"][0]
    first = r["together"][0]
    assert len({colour for colour, _, _ in first["keys"]}) == 8 and first["keys"][1][1:] == ("Site <1>", "101 MB now, no change")
    assert "Site <" not in first["svg"] and "701 MB  Site &lt;7&gt;\n601 MB  Site &lt;6&gt;" in first["svg"]
    for code in ("logins", "uptime", "seo"):
        assert graphs.build(db, code, sites, "all", TODAY, together=True)["together"] == []


def test_names_beside_the_lines_do_not_overlap():
    from sitewatchboard.charts import _apart
    for wanted in ([50] * 8, [300] * 8, [4] * 8, [10, 200, 12, 11], [298, 5, 299]):
        found = _apart(wanted, 4, 302, 14)
        order = sorted(found)
        assert order[0] >= 4 and order[-1] <= 302 and all(b - a >= 13.99 for a, b in zip(order, order[1:], strict=False))


def test_tick_several_websites(browser, db, add):
    sites = [add(name=f"Shop-{i}", url=f"https://s{i}.example.com") for i in range(3)]
    for m in sites:
        db.run("INSERT INTO daily VALUES (?, ?, ?)", (m["id"], db.day(), json.dumps(logins(2))))
    two = f"where=m{sites[0]['id']}&where=m{sites[2]['id']}"
    page = browser.text(f"/graphs?{two}")
    assert page.count("<figure>") == 2 and "2 chosen" in page and page.count(" checked>") == 2
    page = browser.text(f"/graphs?{two}&together=1")
    assert page.count("<figure>") == 1 and page.count("<li><i style") == 2 and f"/graphs.csv?what=logins&amp;period=30&amp;{two.replace('&', '&amp;')}&amp;together=1" in page
    assert browser.text(f"/graphs.csv?{two}").splitlines()[0] == "Day,Shop-0,Shop-2"
    assert browser.text("/graphs?where=").count("<figure>") == 3 and browser.get(f"/graphs?{two}&where=m999").status_code == 404


@pytest.mark.parametrize("count", [1, 2, 3, 8, 24, 31, 168, 400])
def test_dates_below_a_graph(count):
    slots = [TODAY + dt.timedelta(days=i) for i in range(count)]
    for most in (3, 5, 7):
        places = [i for i, _ in graphs._marks("day", slots, None, most)]
        assert places[0] == 0 and places[-1] == count - 1 and len(places) == len(set(places)) <= most and len({b - a for a, b in zip(places, places[1:-1], strict=False)}) <= 1


def test_own_dates(db, add, fill):
    m, day = add(), lambda n: dt.date(2026, 12, n)
    fill(m, {i: {**folder(100 + i), **logins(i)} for i in range(20)})
    build = lambda code, *dates: graphs.build(db, code, [m], "own", TODAY, dates=dates)
    assert build("folder_mb", day(20), day(22))["graphs"][0]["values"] == {day(20): 111, day(21): 110, day(22): 109}
    # counted on the day after, but the dates mean the day when it happened
    assert build("logins", day(20), day(22))["graphs"][0]["values"] == {day(20): 10, day(21): 9, day(22): 8}
    assert build("folder_mb", None, day(13))["slots"] == [day(12), day(13)] and build("folder_mb", day(30), None)["slots"] == [day(30), day(31)]
    assert len(build("folder_mb", None, None)["slots"]) == 20 and build("folder_mb", dt.date(2025, 1, 1), dt.date(2025, 2, 1))["graphs"] == []


def test_own_dates_take_old_months_and_hours(db, add):
    m, day = add(), lambda n: dt.date(2026, 12, n)
    db.run("INSERT INTO monthly VALUES (?, '2025-03', 90, 10, 0, 0, 2, 300, 1, 2, '{}')", (m["id"],))
    build = lambda *dates: graphs.build(db, "uptime", [m], "own", TODAY, dates=dates)
    r = build(dt.date(2025, 3, 10), dt.date(2025, 3, 20))
    assert r["step"] == "month" and list(r["graphs"][0]["values"].values()) == [90] and build(dt.date(2025, 4, 1), day(1))["graphs"] == []
    midnight = lambda n: int(dt.datetime.combine(day(n), dt.time(), db.tz()).timestamp())
    for n in range(1, 31):
        db.run("INSERT INTO uptime (monitor_id, day, up_s, down_s) VALUES (?, ?, 100, 0)", (m["id"], day(n).isoformat()))
        if n > 9:
            for hour in range(24):
                db.run("INSERT INTO hourly VALUES (?, ?, 30, 0, 10, 100, 1, 2)", (m["id"], midnight(n) + hour * 3600))
    r = build(day(20), day(21))
    assert r["step"] == "hour" and len(r["slots"]) == 48 and r["slots"][0] == midnight(20) and r["slots"][-1] == midnight(22) - 3600
    assert build(day(10), day(23))["step"] == "hour" and build(day(10), day(24))["step"] == "day"
    assert build(day(5), day(12))["step"] == "day"          # the hours of the first days are gone


def test_own_dates_on_the_page(browser, db, add):
    m, today = add(), dt.date.fromisoformat(db.day())
    for ago in range(9):
        db.run("INSERT INTO daily VALUES (?, ?, ?)", (m["id"], (today - dt.timedelta(days=ago)).isoformat(), json.dumps(folder(50 + ago))))
    a, b = (today - dt.timedelta(days=5)).isoformat(), (today - dt.timedelta(days=3)).isoformat()
    for first, last in ((a, b), (b, a)):            # the wrong way round works too
        address = f"what=folder_mb&period=own&from={first}&to={last}"
        page = browser.text(f"/graphs?{address}")
        assert f'name="from" value="{a}"' in page and f'name="to" value="{b}"' in page and f"&amp;from={a}&amp;to={b}" in page
        assert [r.split(",")[0] for r in browser.text(f"/graphs.csv?{address}").splitlines()[1:]] == [a, (today - dt.timedelta(days=4)).isoformat(), b]
    assert len(browser.text("/graphs.csv?what=folder_mb&period=own&from=nonsense").splitlines()) == 10
    assert len(browser.text(f"/graphs.csv?what=folder_mb&period=7&from={a}&to={b}").splitlines()) == 8        # dates only count for "Own dates"
    db.run("INSERT INTO uptime (monitor_id, day, up_s, down_s) VALUES (?, ?, 100, 0)", (m["id"], db.day()))
    for edge in ("0001-01-01", "9999-12-31"):
        for code in ("folder_mb", "uptime", "logins"):
            assert browser.get(f"/graphs?what={code}&period=own&from={edge}&to={edge}").status_code == 200
            assert browser.get(f"/graphs?what={code}&period=own&to={edge}").status_code == 200


@pytest.mark.parametrize("hours", [1, 20, 24, 25, 48, 72, 100, 168, 336])
def test_hours_below_a_graph_are_all_different(hours):
    for most in (3, 5, 7):
        texts = [text for _, text in graphs._marks("hour", [1798675200 + i * 3600 for i in range(hours)], dt.UTC, most)]
        assert len(texts) == len(set(texts)), texts
