import re
import time

from sitewatchboard import history
from sitewatchboard.usage import Usage


def proc(folder, stat="cpu  100 0 100 800 0 0 0 0 0 0", available=750):
    (folder / "self").mkdir(exist_ok=True)
    (folder / "stat").write_text(stat + "\ncpu0 1 1 1 1 1 1 1 1 0 0\n")
    (folder / "meminfo").write_text(f"MemTotal:        2097152 kB\nMemFree:  10 kB\nMemAvailable:    {available * 2097152 // 1000} kB\nHugePages_Total:       0\n")
    (folder / "self" / "status").write_text("Name:\tpython\nVmRSS:\t   97280 kB\nThreads:\t9\n")
    return folder


def test_processor_and_memory(tmp_path, monkeypatch):
    monkeypatch.setattr("os.cpu_count", lambda: 2)
    monkeypatch.setattr("time.monotonic", lambda: 1000.0)
    monkeypatch.setattr("time.process_time", lambda: 1.0)
    u = Usage(str(proc(tmp_path)))
    assert u.rows() == [("CPU", "being measured"), ("Memory", "25% of 2.0 GB"), ("SiteWatchBoard", "95 MB")]
    # 1000 more ticks: 200 user + 50 system busy, 600 idle, 50 waiting for the disk, 100 taken by other servers; the guest time (200) is part of user
    proc(tmp_path, "cpu  300 0 150 1400 50 0 0 100 200 0", available=100)
    monkeypatch.setattr("time.process_time", lambda: 2.0)
    u.sample(1010)
    assert u.rows()[0] == ("CPU", "being measured")             # too soon for another sample
    u.sample(1020)
    assert u.rows() == [("CPU", "25% of 2 cores"), ("Memory", "90% of 2.0 GB"), ("SiteWatchBoard", "2.5% CPU · 95 MB")]


def test_only_the_last_five_minutes_count(tmp_path, monkeypatch):
    monkeypatch.setattr("time.monotonic", lambda: 0.0)
    u = Usage(str(proc(tmp_path, "cpu  0 0 0 0 0 0 0 0 0 0")))
    busy = idle = 0
    for i in range(1, 61):                                      # ten minutes at full load, then five quiet ones
        busy, idle = (busy + 100, idle) if i <= 40 else (busy, idle + 100)
        proc(tmp_path, f"cpu  {busy} 0 0 {idle} 0 0 0 0 0 0")
        u.sample(i * 15)
        if i == 40:
            assert u.rows()[0][1].startswith("100% of")
    assert u.rows()[0][1].startswith("0% of") and u.samples[-1][0] - u.samples[0][0] == 300


def test_not_on_linux_or_unreadable(tmp_path):
    assert Usage(str(tmp_path / "missing")).rows() == []
    proc(tmp_path, "nonsense")
    (tmp_path / "meminfo").write_text("MemTotal: many kB\n")
    assert Usage(str(tmp_path)).rows() == []


def test_shown_on_the_card(browser, engine, tmp_path, add):
    add()
    engine.usage = Usage(str(proc(tmp_path)))
    engine.usage.samples[0] = (-1000, 0, 0, 0)
    engine.tick()
    page = browser.text("/")
    card = page[page.index("This monitor"):]
    assert re.search(r"<dt>CPU</dt><dd>20% of \d+ cores?</dd></div><div><dt>Memory</dt><dd>25% of 2.0 GB</dd></div><div><dt>SiteWatchBoard</dt><dd>[\d.]+% CPU · 95 MB</dd></div><div><dt>Disk used</dt>", card)


def test_page_of_this_monitor(browser, db, engine, tmp_path, add):
    add()
    now = time.time()
    folder = proc(tmp_path)
    (folder / "loadavg").write_text("0.12 0.08 0.05 1/200 5\n")
    (folder / "uptime").write_text("180000.5 300000.1\n")
    engine.usage = Usage(str(folder))
    page = browser.text("/this-monitor")
    assert "The first values come five minutes after the start." in page and "Collecting data" in page and "not set" in page and "0.12 · 0.08 · 0.05" in page and "2 d 2 h" in page
    assert '<a href="/this-monitor">This monitor</a>' in browser.text("/")
    for ago in (7200, 6900, 3000, 2700):            # more than an hour is missing in between
        db.run("INSERT INTO usage VALUES (?, 20, 1.5, 40, 1e8, 30, 2e6)", (int(now - ago),))
    db.set(watchdog_url="https://watchdog.example")
    engine.watchdog = (now - 60, "")
    page = browser.text("/this-monitor")
    assert "1 h 5 min" in page and page.count("<tr><td>") == 1 and "average 20%" in page and "answered 1 min ago" in page
    engine.watchdog = (now - 60, "Timeout")
    assert "did not answer" in browser.text("/this-monitor")


def test_use_is_stored_every_five_minutes(db, engine, tmp_path):
    engine.usage, now = Usage(str(proc(tmp_path))), time.time()
    engine.last_usage = now
    engine.tick(now + 10)
    assert not db.all("SELECT * FROM usage")
    engine.tick(now + 301)
    engine.tick(now + 310)
    rows = db.all("SELECT * FROM usage")
    assert len(rows) == 1 and rows[0]["cpu"] is None and round(rows[0]["memory"]) == 25 and rows[0]["disk"] > 0 and rows[0]["size"] > 0
    db.run("INSERT INTO usage (ts) VALUES (?)", (int(now - 31 * 86400),))
    history.cleanup(db, now)
    assert db.one("SELECT count(*) FROM usage")[0] == 1
