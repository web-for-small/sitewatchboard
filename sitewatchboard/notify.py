"""Alerts: one outbox in the database, sent by ntfy, email or webhook, with retries."""
import json
import smtplib
import ssl
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from . import net

RETRY = (60, 120, 300, 600, 1800)       # seconds between tries, then every 30 minutes
GIVE_UP = 24 * 3600
LIMIT = 60                              # seconds for one message, from the connection to the last answer
TEST_LIMIT = 20


def wants(channel, code, severity):
    """Does this channel take this alert? A choice for the single alert beats its severity."""
    pick = json.loads(channel["picks"]).get(code)
    return pick == "always" if pick else severity in json.loads(channel["severities"])


def queue(con, monitor_id, items, build):
    """Put a message in the outbox of every channel that wants at least one of the items.

    `items`: tuples that start with (code, severity). `build` gets the ones for this channel and returns the message
    or None. People only hear about what they may see; hosting accounts (monitor_id 0) are for administrators."""
    rows = con.execute("""SELECT c.* FROM channels c JOIN users u ON u.id = c.user_id WHERE c.enabled=1 AND (u.role='admin' OR (? != 0 AND
                          (u.all_monitors=1 OR EXISTS (SELECT 1 FROM user_monitors x WHERE x.user_id=u.id AND x.monitor_id=?))))""", (monitor_id, monitor_id)).fetchall()
    for channel in rows:
        chosen = [i for i in items if wants(channel, *i[:2])]
        message = build(chosen) if chosen else None
        if message:
            add(con, channel["id"], message)


def add(con, channel_id, message):
    now = time.time()
    con.execute("INSERT INTO outbox (channel_id, message, created, next_try) VALUES (?, ?, ?, ?)", (channel_id, json.dumps(message), now, now))


def one_line(text):
    return " ".join(str(text).split())


def send_ntfy(config, message):
    body = {"topic": config["topic"], "title": one_line(message["title"]), "message": message["body"][:3500], "priority": message.get("priority", 3),
            "tags": [{"down": "red_circle", "up": "white_check_mark", "solved": "white_check_mark", "health": "warning"}.get(message["event"], "bell")]}
    if message.get("link"):
        body["click"] = message["link"]
    headers = {"Content-Type": "application/json"}
    if config.get("token"):
        headers["Authorization"] = f"Bearer {config['token']}"
    r = net.fetch(config.get("server") or "https://ntfy.sh", "POST", headers, json.dumps(body).encode(), timeout=20, redirects=0)
    if r.status >= 300:
        raise net.NetError(f"ntfy answered HTTP {r.status}")


def send_webhook(config, message):
    headers = {"Content-Type": "application/json"}
    if config.get("authorization"):
        headers["Authorization"] = config["authorization"]
    r = net.fetch(config["url"], "POST", headers, json.dumps(message).encode(), timeout=20, redirects=0)
    if r.status >= 300:
        raise net.NetError(f"The webhook answered HTTP {r.status}")


class _Answers:
    """What the mail server says, up to a sensible amount: endless answers would fill the memory."""

    def __init__(self, file):
        self.file, self.left = file, 200_000

    def readline(self, size=-1):
        line = self.file.readline(size)
        self.left -= len(line)
        if self.left < 0:
            raise OSError("the answer is too long")
        return line

    def close(self):
        self.file.close()


class _SMTP(smtplib.SMTP):
    """Connects to exactly the address that was checked."""

    def _get_socket(self, host, port, timeout):
        return net.connect(host, port, timeout)

    def getreply(self):
        if self.file is None:
            self.file = _Answers(self.sock.makefile("rb"))
        return super().getreply()


class _SMTPS(smtplib.SMTP_SSL, _SMTP):
    pass


def send_email(config, message):
    mail = EmailMessage()
    mail["Subject"], mail["From"], mail["To"] = one_line(message["title"])[:200], config["sender"], config["to"]
    mail["Date"], mail["Message-ID"] = formatdate(), make_msgid(domain=config["sender"].rsplit("@", 1)[-1].strip("> "))
    mail.set_content(message["body"] + (f"\n\n{message['link']}" if message.get("link") else "") + "\n")
    host, port, security = config["host"], int(config["port"]), config.get("security", "starttls")
    context = ssl.create_default_context()
    with _SMTPS(host, port, timeout=20, context=context) if security == "ssl" else _SMTP(host, port, timeout=20) as server:
        if security == "starttls":
            server.starttls(context=context)
        if config.get("user"):
            server.login(config["user"], config.get("password", ""))
        server.send_message(mail)


SENDERS = {"ntfy": send_ntfy, "email": send_email, "webhook": send_webhook}


def send(channel, message, trusted, limit=LIMIT):
    with net.public_only(not trusted), net.time_limit(limit):
        SENDERS[channel["type"]](json.loads(channel["config"]), message)


def explain(error):
    if isinstance(error, smtplib.SMTPAuthenticationError):
        return "The mail server refused the user name or password"
    if isinstance(error, smtplib.SMTPNotSupportedError):
        return "The mail server does not support this security or login setting"
    if isinstance(error, smtplib.SMTPRecipientsRefused):
        return "The mail server refused the recipient"
    if isinstance(error, smtplib.SMTPResponseException):
        text = error.smtp_error.decode("utf-8", "replace") if isinstance(error.smtp_error, bytes) else str(error.smtp_error)
        return f"The mail server answered {error.smtp_code} {text}"[:200]
    return net.describe(error)


def deliver(db, now=None, user=None):
    """Send everything that is due (for this person). Returns the number of messages sent."""
    now, sent, broken = now or time.time(), 0, set()
    # at most 20 for each channel, so a long queue of a broken one leaves room for the others
    rows = db.all("""SELECT * FROM (SELECT o.*, c.type, c.config, u.role, row_number() OVER (PARTITION BY o.channel_id ORDER BY o.id) AS place FROM outbox o JOIN channels c ON c.id = o.channel_id
                     JOIN users u ON u.id = c.user_id WHERE o.next_try <= ? AND u.id = coalesce(?, u.id)) WHERE place <= 20 ORDER BY id""", (now, user))
    for row in rows:
        if row["channel_id"] in broken:
            continue
        try:
            send(row, json.loads(row["message"]), row["role"] == "admin")
        except Exception as e:  # one broken channel must never stop the others
            error = explain(e)
            broken.add(row["channel_id"])
            with db.write() as con:
                con.execute("UPDATE channels SET last_error=? WHERE id=?", (error, row["channel_id"]))
                if now - row["created"] > GIVE_UP:
                    con.execute("DELETE FROM outbox WHERE id=?", (row["id"],))
                else:
                    wait = RETRY[min(row["tries"], len(RETRY) - 1)]
                    con.execute("UPDATE outbox SET tries=tries+1, next_try=? WHERE id=?", (now + wait, row["id"]))
            continue
        sent += 1
        with db.write() as con:
            con.execute("DELETE FROM outbox WHERE id=?", (row["id"],))
            con.execute("UPDATE channels SET last_ok=?, last_error='' WHERE id=?", (now, row["channel_id"]))
    return sent
