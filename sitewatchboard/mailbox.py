"""The test mailbox: did the test email of a website arrive, and where?

The website sends an email with a code in its subject. This looks for the code in the inbox and in the spam folder
over IMAP, and removes that one email again. Nothing else in the mailbox is read or changed."""
import imaplib
import re
import ssl

from . import net

SPAM = {"junk", "spam", "bulk mail", "junk e-mail", "junk email", "junk mail"}
LIMIT = 60          # seconds for one look


class Client(imaplib.IMAP4_SSL):
    """Connects to exactly the address that was checked."""

    def __init__(self, host, port):
        super().__init__(host, port, ssl_context=ssl.create_default_context(), timeout=20)

    def _create_socket(self, timeout):
        return self.ssl_context.wrap_socket(net.connect(self.host, self.port, timeout), server_hostname=self.host)


def folders(box):
    """[(name as the server writes it, is it for spam?)]: the inbox and the spam folders."""
    out = [("INBOX", False)]
    _, lines = box.list()
    for line in lines or ():
        line = b" ".join(line) if isinstance(line, tuple) else line or b""
        if m := re.match(rb'\((.*?)\) (?:"(?:\\.|[^"])*"|NIL) (.+)$', line):
            name = m[2].decode("ascii", "replace").strip()
            last = re.split(r"[./\\]", name.strip('"'))[-1].lower()
            if (rb"\junk" in m[1].lower() or last in SPAM) and rb"\noselect" not in m[1].lower():
                out.append((name, True))
    return out[:6]


def look(config, codes=()):
    """{code: "inbox" or "spam"} for the test emails that are there. Raises NetError with a message for people."""
    found = {}
    try:
        with net.time_limit(LIMIT):
            box = Client(config["host"], config["port"])
            try:
                box.login(config["user"], config["password"])
                for name, spam in folders(box) if codes else ():
                    if box.select(name)[0] != "OK":
                        continue
                    for code in codes:
                        answer, data = box.uid("SEARCH", "SUBJECT", f'"{code}"')
                        ids = data[0].split() if answer == "OK" and data and data[0] else []
                        if ids:
                            found.setdefault(code, "spam" if spam else "inbox")
                            box.uid("STORE", b",".join(ids).decode(), "+FLAGS.SILENT", r"(\Seen \Deleted)")
                            if "UIDPLUS" in box.capabilities:       # a plain EXPUNGE would also remove what somebody else marked
                                box.uid("EXPUNGE", b",".join(ids).decode())
            finally:
                try:
                    box.logout()
                except (OSError, imaplib.IMAP4.error):
                    pass
    except imaplib.IMAP4.error as e:
        text = " ".join(str(e.args[0].decode("utf-8", "replace") if e.args and isinstance(e.args[0], bytes) else e).split())[:150]
        raise net.NetError(f"The mailbox answered: {text}") from None
    except (OSError, ValueError) as e:
        raise net.NetError(net.describe(e) if isinstance(e, OSError) else "The mailbox user name or password has characters that are not possible here") from None
    return found
