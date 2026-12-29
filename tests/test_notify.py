import json
import socket
import socketserver
import ssl
import subprocess
import threading
import time

import pytest

from sitewatchboard import accounts, net, notify

MESSAGE = {"event": "down", "title": "DOWN: Café", "body": "HTTP 500\nhttps://example.com", "priority": 5, "monitor": "Café", "url": "https://example.com", "link": "https://board.example/monitors/1", "time": "2026-01-01T00:00:00+00:00"}


def add(db, kind, config, who="anna", role="admin", **more):
    with db.write() as con:
        row = con.execute("SELECT id FROM users WHERE username=?", (who,)).fetchone()
        user = row[0] if row else accounts.add_user(con, who, role, "x")
        return con.execute("INSERT INTO channels (type, name, config, user_id, severities, picks) VALUES (?, ?, ?, ?, ?, ?)",
                           (kind, kind, json.dumps(config), user, json.dumps(more.get("severities", ["critical", "warning"])), json.dumps(more.get("picks", {})))).lastrowid


def queue(con, message=None, monitor=0, items=(("down", "critical"),)):
    notify.queue(con, monitor, items, lambda chosen: message or {**MESSAGE, "body": ",".join(i[0] for i in chosen)})


def test_ntfy(db, site):
    add(db, "ntfy", {"server": site.url, "topic": "abc", "token": "tk"})
    with db.write() as con:
        queue(con, MESSAGE)
    assert notify.deliver(db) == 1 and not db.all("SELECT * FROM outbox")
    method, path, headers, body = site.seen[0]
    data = json.loads(body)
    assert (method, path, headers["Authorization"]) == ("POST", "/", "Bearer tk")
    assert data["topic"] == "abc" and data["title"] == "DOWN: Café" and data["priority"] == 5 and data["click"] == MESSAGE["link"]


def test_webhook_retries_and_recovers(db, site):
    c = add(db, "webhook", {"url": site.url, "authorization": "Bearer x"})
    with db.write() as con:
        queue(con, MESSAGE)
    now = time.time()
    site.status = 500
    assert notify.deliver(db, now) == 0
    assert db.one("SELECT last_error FROM channels WHERE id=?", (c,))[0] == "The webhook answered HTTP 500"
    assert notify.deliver(db, now + 30) == 0 and len(site.seen) == 1        # waits a minute first
    site.status = 200
    assert notify.deliver(db, now + 61) == 1
    assert db.one("SELECT last_error FROM channels WHERE id=?", (c,))[0] == "" and json.loads(site.seen[1][3]) == MESSAGE


def test_gives_up_after_a_day_and_does_not_block_others(db, site):
    add(db, "webhook", {"url": "http://127.0.0.1:1/"})
    add(db, "webhook", {"url": site.url})
    with db.write() as con:
        queue(con, MESSAGE)
    assert notify.deliver(db) == 1 and len(db.all("SELECT * FROM outbox")) == 1
    notify.deliver(db, time.time() + 25 * 3600)
    assert not db.all("SELECT * FROM outbox")


def test_channel_that_is_off_gets_nothing(db):
    db.run("UPDATE channels SET enabled=0 WHERE id=?", (add(db, "webhook", {"url": "http://127.0.0.1:1/"}),))
    with db.write() as con:
        queue(con, MESSAGE)
    assert not db.all("SELECT * FROM outbox")


class Mail(socketserver.StreamRequestHandler):
    """Just enough of a mail server."""

    def handle(self):
        say = lambda t: self.wfile.write(t.encode() + b"\r\n")
        say("220 test")
        while line := self.rfile.readline().decode().strip():
            word = line.split()[0].upper()
            if word == "EHLO":
                say("250-test")
                say("250 AUTH PLAIN")
            elif word == "AUTH":
                say("535 wrong")
            elif word == "DATA":
                say("354 go")
                data = []
                while (row := self.rfile.readline().decode().rstrip("\r\n")) != ".":
                    data.append(row)
                self.server.mails.append("\n".join(data))
                say("250 ok")
            elif word == "QUIT":
                say("221 bye")
                return
            else:
                say("250 ok")


@pytest.fixture
def mail(monkeypatch):
    monkeypatch.setenv("SWB_ALLOW_PRIVATE", "1")
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Mail)
    server.daemon_threads, server.mails = True, []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def test_email(mail):
    config = {"host": "127.0.0.1", "port": mail.server_address[1], "security": "none", "sender": "board@example.com", "to": "anna@example.com"}
    notify.send_email(config, {**MESSAGE, "title": "DOWN: x\r\nBcc: evil@example.com"})
    sent = mail.mails[0]
    assert "Subject: DOWN: x Bcc: evil@example.com" in sent and "\nBcc:" not in sent and "To: anna@example.com" in sent and MESSAGE["link"] in sent
    with pytest.raises(Exception) as e:
        notify.send_email({**config, "user": "u", "password": "p"}, MESSAGE)
    assert notify.explain(e.value) == "The mail server refused the user name or password"
    with pytest.raises(Exception) as e:
        notify.send_email({**config, "security": "starttls"}, MESSAGE)
    assert "does not support" in notify.explain(e.value)


def test_private_targets_are_refused(site, monkeypatch):
    monkeypatch.delenv("SWB_ALLOW_PRIVATE")
    with pytest.raises(net.NetError, match="private network"):
        notify.send_webhook({"url": site.url}, MESSAGE)


def boxes(db):
    return {r["type"] + str(r["channel_id"]): json.loads(r["message"])["body"] for r in db.all("SELECT o.*, c.type FROM outbox o JOIN channels c ON c.id = o.channel_id")}


def test_each_channel_gets_its_own_choice(db):
    hook = {"url": "http://127.0.0.1:1/"}
    add(db, "webhook", hook, severities=["critical"])
    add(db, "webhook", hook, severities=["critical", "warning", "info"], picks={"tls": "never"})
    add(db, "webhook", hook, severities=[], picks={"cron": "always"})
    add(db, "webhook", hook, severities=["info"], picks={"cron": "never"})
    with db.write() as con:
        queue(con, items=(("down", "critical"), ("tls", "warning"), ("cron", "info")))
    assert boxes(db) == {"webhook1": "down", "webhook2": "down,cron", "webhook3": "cron"}


def test_people_only_hear_about_their_websites(db, add_monitor):
    mine, other = add_monitor(url="https://mine.example")["id"], add_monitor(url="https://other.example")["id"]
    hook = {"url": "http://127.0.0.1:1/"}
    add(db, "webhook", hook)
    add(db, "webhook", hook, who="owner", role="user")
    add(db, "webhook", hook, who="all", role="user")
    db.run("INSERT INTO user_monitors SELECT id, ? FROM users WHERE username='owner'", (mine,))
    db.run("UPDATE users SET all_monitors=1 WHERE username='all'")
    for monitor, heard in ((mine, {1, 2, 3}), (other, {1, 3}), (0, {1})):
        db.run("DELETE FROM outbox")
        with db.write() as con:
            queue(con, monitor=monitor)
        assert {r["channel_id"] for r in db.all("SELECT channel_id FROM outbox")} == heard
    db.run("DELETE FROM users WHERE username='anna'")
    assert not db.all("SELECT 1 FROM channels WHERE id=1") and not db.all("SELECT 1 FROM outbox")


def test_limited_users_never_reach_the_private_network(db, site, add_monitor):
    add(db, "webhook", {"url": site.url}, who="owner", role="user")
    add(db, "email", {"host": "127.0.0.1", "port": site.port, "security": "none", "sender": "a@b.example", "to": "a@b.example"}, who="owner", role="user")
    add(db, "webhook", {"url": site.url})
    db.run("UPDATE users SET all_monitors=1")
    with db.write() as con:
        queue(con, monitor=add_monitor()["id"])
    assert notify.deliver(db, user=1) == 0 and not site.seen
    errors = [r[0] for r in db.all("SELECT last_error FROM channels WHERE id < 3")]
    assert errors == ["127.0.0.1 is on a private network."] * 2
    assert notify.deliver(db, user=2) == 1 and net.allow_private()


def test_a_broken_channel_is_tried_once_per_round(db, monkeypatch):
    add(db, "webhook", {"url": "http://127.0.0.1:1/"})
    tried = []
    monkeypatch.setattr(notify, "send", lambda *a: tried.append(1) or 1 / 0)
    with db.write() as con:
        queue(con)
        queue(con)
    notify.deliver(db)
    assert len(tried) == 1


# ---------- mail servers that never stop answering ----------
def drip(sock, piece=b"2"):
    try:
        while True:
            sock.sendall(piece)
            if len(piece) < 100:
                time.sleep(0.1)
    except OSError:
        pass


@pytest.fixture
def slow_mail(tmp_path, monkeypatch):
    """A mail server that behaves until a certain point and then talks for ever."""
    monkeypatch.setenv("SWB_ALLOW_PRIVATE", "1")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", tmp_path / "key", "-out", tmp_path / "cert", "-days", "2", "-subj", "/CN=localhost",
                    "-addext", "subjectAltName=DNS:localhost"], check=True, capture_output=True)
    real = ssl.create_default_context
    monkeypatch.setattr(notify.ssl, "create_default_context", lambda: real(cafile=str(tmp_path / "cert")))
    servers = []

    def serve(point, piece=b"2"):
        server = socket.create_server(("127.0.0.1", 0))
        servers.append(server)

        def talk():
            c = server.accept()[0]
            if point == "greeting":
                return drip(c, piece)
            c.sendall(b"220 hello\r\n")
            c.recv(999)
            if point == "hello":
                return drip(c, piece)
            c.sendall(b"250-hello\r\n250 STARTTLS\r\n")
            c.recv(999)
            c.sendall(b"220 go\r\n")
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(tmp_path / "cert", tmp_path / "key")
            return drip(tls.wrap_socket(c, server_side=True), piece)
        threading.Thread(target=talk, daemon=True).start()
        config = {"host": "localhost", "port": server.getsockname()[1], "security": "none" if point == "hello" else "starttls", "sender": "a@b.example", "to": "a@b.example"}
        return {"type": "email", "config": json.dumps(config)}
    yield serve
    for server in servers:
        server.close()


@pytest.mark.parametrize("point", ["greeting", "hello", "starttls"])
def test_a_mail_server_cannot_hold_the_line(slow_mail, point):
    started = time.monotonic()
    with pytest.raises(net.NetError, match="took too long"):
        notify.send(slow_mail(point), MESSAGE, True, limit=0.7)
    assert time.monotonic() - started < 4


def test_a_mail_server_cannot_fill_the_memory(slow_mail):
    with pytest.raises(Exception, match="the answer is too long"):
        notify.send(slow_mail("greeting", b"220-more\r\n" * 5000), MESSAGE, True, limit=8)


def test_time_limit_closes_what_it_watched(site):
    host, port = "127.0.0.1", site.port
    with net.time_limit(5):
        a = net.connect(host, port, 2)
        kept = net._limit.get().open
        assert len(kept) == 1
    assert not kept and net._limit.get() is None
    a.close()
    with pytest.raises(net.NetError, match="took too long"), net.time_limit(0.05):
        time.sleep(0.3)
        net.connect(host, port, 2)      # too late to start anything


def test_a_slow_person_does_not_hold_up_the_others(db, engine, add_monitor, monkeypatch):
    for who in ("slow", "quick"):
        add(db, "webhook", {"url": f"http://{who}.example/"}, who=who, role="user")
    db.run("UPDATE users SET all_monitors=1")
    free, sent = threading.Event(), []
    monkeypatch.setattr(notify, "send", lambda c, *a: free.wait(10) if "slow" in c["config"] else sent.append(c["config"]))
    with db.write() as con:
        queue(con, monitor=add_monitor()["id"])
    try:
        engine.send_due()
        engine.send_due()               # the slow one is still busy and is not started twice
        end = time.time() + 5
        while (not sent or len(engine.sending) > 1) and time.time() < end:
            time.sleep(0.02)
        assert len(sent) == 1 and engine.sending == {1}
    finally:
        free.set()
        engine.stop()


def test_a_long_queue_of_a_broken_channel_does_not_delay_others(db, site):
    broken, good = add(db, "webhook", {"url": "http://127.0.0.1:1/"}), add(db, "webhook", {"url": site.url})
    with db.write() as con:
        for _ in range(80):
            notify.add(con, broken, MESSAGE)
        notify.add(con, good, MESSAGE)
    assert notify.deliver(db) == 1 and len(site.seen) == 1
