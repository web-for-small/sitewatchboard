import glob
import sqlite3
import subprocess
import sys
import threading

import pytest

from sitewatchboard import accounts, history
from sitewatchboard import db as module
from sitewatchboard.db import Database


def test_upgrade_makes_a_backup_first(tmp_path, monkeypatch):
    path = str(tmp_path / "a.db")
    Database(path).set(board_name="Before")
    monkeypatch.setattr(module, "MIGRATIONS", [*module.MIGRATIONS, "ALTER TABLE groups ADD COLUMN color TEXT;"])
    new = Database(path)
    assert new.get("board_name") == "Before" and new.one("SELECT color FROM groups") is None
    copies = glob.glob(path + ".before-schema-11-*")
    assert len(copies) == 1 and Database(path) and len(glob.glob(path + ".before-*")) == 1
    monkeypatch.undo()
    with pytest.raises(SystemExit, match="newer version"):
        Database(path)
    assert Database(copies[0]).get("board_name") == "Before"


def test_a_failed_upgrade_changes_nothing(tmp_path, monkeypatch):
    path = str(tmp_path / "a.db")
    Database(path)
    monkeypatch.setattr(module, "MIGRATIONS", [*module.MIGRATIONS, "CREATE TABLE extra (x); CREATE TABLE groups (y);"])
    with pytest.raises(Exception, match="already exists"):
        Database(path)
    monkeypatch.undo()
    assert Database(path).one("SELECT count(*) FROM sqlite_master WHERE name='extra'")[0] == 0


def test_failed_write_is_undone(db):
    with pytest.raises(ZeroDivisionError):
        with db.write() as con:
            con.execute("INSERT INTO groups (name) VALUES ('x')")
            1 / 0
    assert not db.all("SELECT * FROM groups")


def test_many_threads(db):
    def work(n):
        for i in range(50):
            db.run("INSERT INTO groups (name) VALUES (?)", (f"{n}-{i}",))
    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert db.one("SELECT count(*) FROM groups")[0] == 400


def test_cleanup(db, add):
    import time
    m, now = add(), time.time()
    for age in (1, 13, 15):
        db.run("INSERT INTO checks VALUES (?, ?, 1, 5, '')", (m["id"], now - age * 86400))
    history.cleanup(db)
    assert db.one("SELECT count(*) FROM checks")[0] == 2


def test_commands(tmp_path):
    import os
    env = {**os.environ, "SWB_DATA": str(tmp_path), "SWB_PORT": "1", "PYTHONPATH": os.path.dirname(os.path.dirname(module.__file__))}
    run = lambda *a: subprocess.run([sys.executable, "-m", "sitewatchboard", *a], capture_output=True, text=True, env=env)
    assert run("version").stdout.startswith("1.") and run("nope").returncode == 2 and run("healthcheck").returncode == 1
    assert run("reset-password").returncode == 1
    db = Database(str(tmp_path / "sitewatchboard.db"))
    with db.write() as con:
        accounts.add_user(con, "anna", "admin", "x")
        accounts.add_user(con, "Bob Smith")
    db.run("UPDATE users SET totp_secret='A' WHERE id=1")
    r = run("reset-password")
    assert r.returncode == 0 and "User name: anna\nNew password: " in r.stdout and "Two-step login was turned off" in r.stdout
    assert "User name: Bob Smith" in run("reset-password", "bob", "smith").stdout and run("reset-password", "eve").returncode == 1


def test_the_first_login_survives_the_change_to_several_users(tmp_path):
    path = str(tmp_path / "old.db")
    con = sqlite3.connect(path)
    con.executescript(module.MIGRATIONS[0] + "PRAGMA user_version=1;")
    con.executemany("INSERT INTO settings VALUES (?, ?)", [("username", '"Ann\u00e9"'), ("password_hash", '"scrypt:1$x"'), ("session_epoch", "4"), ("board_name", '"B"')])
    con.commit()
    con.close()
    db = Database(path)
    u = db.all("SELECT * FROM users")
    assert len(u) == 1 and (u[0]["username"], u[0]["password_hash"], u[0]["role"], len(u[0]["stamp"])) == ("Ann\u00e9", "scrypt:1$x", "admin", 16)
    assert [r["key"] for r in db.all("SELECT key FROM settings")] == ["board_name"]
