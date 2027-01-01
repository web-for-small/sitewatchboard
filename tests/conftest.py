import http.server
import json
import os
import re
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sitewatchboard import engine as engine_module  # noqa: E402
from sitewatchboard import net  # noqa: E402
from sitewatchboard.db import Database  # noqa: E402
from sitewatchboard.engine import Engine  # noqa: E402
from sitewatchboard.web import create_app  # noqa: E402

CODE = "ABCD-EFGH-JKLM"


class Site:
    """A real web server on this computer that behaves as the test tells it to."""

    def __init__(self):
        self.status, self.body, self.headers, self.delay, self.seen, self.routes = 200, b"<h1>Welcome</h1>", {}, 0, [], {}
        site = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                site.seen.append((self.command, self.path, dict(self.headers), body))
                time.sleep(site.delay)
                route = site.routes.get(self.path.split("?")[0])
                status, headers, body = route(self, body) if route else (site.status, site.headers, site.body)
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            do_GET = do_POST = answer

            def log_message(self, *args):
                pass
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def site(monkeypatch):
    monkeypatch.setenv("SWB_ALLOW_PRIVATE", "1")
    s = Site()
    yield s
    s.close()


@pytest.fixture
def db(tmp_path):
    return Database(str(tmp_path / "test.db"))


class Now:
    """Runs background work straight away, so tests do not have to wait."""

    def submit(self, job):
        job()

    def shutdown(self, **_):
        pass


@pytest.fixture
def engine(db, tmp_path, monkeypatch):
    monkeypatch.setattr(net, "online", lambda targets=None: True)
    e = Engine(db, str(tmp_path))
    e.checks = e.again = e.slow = e.parts = Now()
    return e


class Browser:
    """Test client that picks up the form protection like a real browser."""

    def __init__(self, app):
        self.client = app.test_client()

    def get(self, path, **kw):
        return self.client.get(path, **kw)

    def token(self, path="/login"):
        page = self.client.get(path, follow_redirects=True).get_data(as_text=True)
        return re.search(r'name="csrf" value="([^"]+)"', page).group(1)

    def post(self, path, data=None, follow=True, **kw):
        return self.client.post(path, data={"csrf": self.token(), **(data or {})}, follow_redirects=follow, **kw)

    def text(self, path):
        r = self.client.get(path, follow_redirects=True)
        assert r.status_code == 200, (path, r.status_code)
        return r.get_data(as_text=True)


@pytest.fixture
def app(db, engine):
    a = create_app(db, engine, CODE)
    a.testing = True
    return a


SETUP = {"code": CODE.lower(), "username": "anna", "password": "correct horse", "repeat": "correct horse", "board_name": "Anna's sites", "timezone": "Europe/London"}


@pytest.fixture
def browser(app):
    b = Browser(app)
    r = b.post("/setup", SETUP)
    assert "How do you want to be alerted?" in r.get_data(as_text=True)
    return b


@pytest.fixture
def add(db):
    from sitewatchboard import forms

    def add(kind="site", **data):
        base = {"site": {"url": "https://example.com", "interval_s": 120, "source": "none", "want_mail": 1}, "port": {"name": "Server", "host": "example.com", "port": 22, "interval_s": 120},
                "push": {"name": "Backup", "interval_s": 3600}}[kind]
        return db.one("SELECT * FROM monitors WHERE id=?", (forms.save_monitor(db, forms.monitor(db, {**base, **data}, kind)),))
    return add


@pytest.fixture
def add_monitor(add):
    return add


@pytest.fixture
def channel(db):
    from sitewatchboard import accounts
    with db.write() as con:
        row = con.execute("SELECT id FROM users WHERE role='admin'").fetchone()
        owner = row[0] if row else accounts.add_user(con, "owner", "admin", "x")
        con.execute("INSERT INTO channels (type, name, config, user_id) VALUES ('webhook', 'Hook', ?, ?)", (json.dumps({"url": "http://127.0.0.1:1/"}), owner))
    return lambda: [json.loads(r["message"]) for r in db.all("SELECT message FROM outbox ORDER BY id")]


__all__ = ["engine_module"]
