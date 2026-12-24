import json
import socketserver
import threading
import time

import pytest

from sitewatchboard import net, notify

MESSAGE = {"event": "down", "title": "DOWN: Café", "body": "HTTP 500\nhttps://example.com", "priority": 5, "monitor": "Café", "url": "https://example.com", "link": "https://board.example/monitors/1", "time": "2026-01-01T00:00:00+00:00"}


def add(db, kind, config):
    return db.run("INSERT INTO channels (type, name, config) VALUES (?, ?, ?)", (kind, kind, json.dumps(config))).lastrowid


def test_ntfy(db, site):
    add(db, "ntfy", {"server": site.url, "topic": "abc", "token": "tk"})
    with db.write() as con:
        notify.queue(con, MESSAGE)
    assert notify.deliver(db) == 1 and not db.all("SELECT * FROM outbox")
    method, path, headers, body = site.seen[0]
    data = json.loads(body)
    assert (method, path, headers["Authorization"]) == ("POST", "/", "Bearer tk")
    assert data["topic"] == "abc" and data["title"] == "DOWN: Café" and data["priority"] == 5 and data["click"] == MESSAGE["link"]


def test_webhook_retries_and_recovers(db, site):
    c = add(db, "webhook", {"url": site.url, "authorization": "Bearer x"})
    with db.write() as con:
        notify.queue(con, MESSAGE)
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
        notify.queue(con, MESSAGE)
    assert notify.deliver(db) == 1 and len(db.all("SELECT * FROM outbox")) == 1
    notify.deliver(db, time.time() + 25 * 3600)
    assert not db.all("SELECT * FROM outbox")


def test_channel_that_is_off_gets_nothing(db):
    db.run("UPDATE channels SET enabled=0 WHERE id=?", (add(db, "webhook", {"url": "http://127.0.0.1:1/"}),))
    with db.write() as con:
        notify.queue(con, MESSAGE)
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
