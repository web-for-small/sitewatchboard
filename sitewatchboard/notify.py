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


def queue(con, message, channel_id=None):
    """Put a message in the outbox of every enabled channel (or of one channel)."""
    now = time.time()
    where, args = ("id=?", (channel_id,)) if channel_id else ("enabled=1", ())
    for row in con.execute(f"SELECT id FROM channels WHERE {where}", args).fetchall():
        con.execute("INSERT INTO outbox (channel_id, message, created, next_try) VALUES (?, ?, ?, ?)", (row[0], json.dumps(message), now, now))


def one_line(text):
    return " ".join(str(text).split())


def send_ntfy(config, message):
    body = {"topic": config["topic"], "title": one_line(message["title"]), "message": message["body"][:3500], "priority": message.get("priority", 3),
            "tags": [{"down": "red_circle", "up": "white_check_mark", "health": "warning"}.get(message["event"], "bell")]}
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


def send_email(config, message):
    mail = EmailMessage()
    mail["Subject"], mail["From"], mail["To"] = one_line(message["title"])[:200], config["sender"], config["to"]
    mail["Date"], mail["Message-ID"] = formatdate(), make_msgid(domain=config["sender"].rsplit("@", 1)[-1].strip("> "))
    mail.set_content(message["body"] + (f"\n\n{message['link']}" if message.get("link") else "") + "\n")
    host, port, security = config["host"], int(config["port"]), config.get("security", "starttls")
    net.resolve(host, port)
    context = ssl.create_default_context()
    server = smtplib.SMTP_SSL(host, port, timeout=20, context=context) if security == "ssl" else smtplib.SMTP(host, port, timeout=20)
    with server:
        if security == "starttls":
            server.starttls(context=context)
        if config.get("user"):
            server.login(config["user"], config.get("password", ""))
        server.send_message(mail)


SENDERS = {"ntfy": send_ntfy, "email": send_email, "webhook": send_webhook}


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


def deliver(db, now=None):
    """Send everything that is due. Returns the number of messages sent."""
    now, sent = now or time.time(), 0
    rows = db.all("SELECT o.*, c.type, c.config FROM outbox o JOIN channels c ON c.id = o.channel_id WHERE o.next_try <= ? ORDER BY o.id LIMIT 50", (now,))
    for row in rows:
        try:
            SENDERS[row["type"]](json.loads(row["config"]), json.loads(row["message"]))
        except Exception as e:  # one broken channel must never stop the others
            error = explain(e)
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
