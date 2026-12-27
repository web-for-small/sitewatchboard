"""Checks everything people type (or import) before it reaches the database."""
import datetime as dt
import json
import math
import re
import secrets
import time
import urllib.parse

from . import health, history, maintenance, net, rules

INTERVALS = {60: "1 minute", 120: "2 minutes", 300: "5 minutes", 600: "10 minutes", 1800: "30 minutes", 3600: "1 hour"}
UNITS = {"minutes": 60, "hours": 3600, "days": 86400}
FOLDER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*$")
LENGTHS = {30: "30 minutes", 60: "1 hour", 120: "2 hours", 240: "4 hours", 480: "8 hours", 1440: "1 day", 4320: "3 days", 10080: "1 week"}
PAGES = 10          # important pages per website
EMAIL = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+$")


class FormError(Exception):
    pass


def text(data, key, label, limit=200, required=True):
    value = data.get(key)
    value = "" if value is None else str(value).strip()
    if required and not value:
        raise FormError(f"{label} is missing.")
    if len(value) > limit:
        raise FormError(f"{label} is too long (at most {limit} characters).")
    if any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) < 0xE000 for c in value):
        raise FormError(f"{label} contains characters that are not allowed.")
    return value


def number(data, key, label, low, high):
    try:
        value = int(str(data.get(key, "")).strip())
    except ValueError:
        raise FormError(f"{label} must be a whole number.") from None
    if not low <= value <= high:
        raise FormError(f"{label} must be between {low} and {high}.")
    return value


def whole(value):
    """The number of a row, or None for anything else."""
    return int(value) if re.fullmatch(r"[0-9]{1,15}", str(value or "")) else None


def choice(data, key, label, allowed):
    value = data.get(key)
    if value not in allowed:
        raise FormError(f"{label}: choose one of the options.")
    return value


def on(data, key):
    return int(data.get(key) in ("on", "1", 1, True, "true"))


def folder(value, label):
    if value and (not FOLDER.match(value) or ".." in value):
        raise FormError(f"{label}: use letters, numbers, dots, dashes and / only, without a / at the start.")
    return value


def address(value):
    try:
        return net.normal_url(value)
    except net.NetError as e:
        raise FormError(str(e)) from None


def skipped(data):
    """Measurements that are switched off, from a form, an export or an older export."""
    if data.get("measures"):
        return [k for k in health.MEASURES if f"measure-{k}" not in data]
    skip = data.get("skip")
    skip = json.loads(skip) if isinstance(skip, str) else skip
    if isinstance(skip, list):
        return [k for k in health.MEASURES if k in skip]
    return [k for k, flag in (("speed", "want_speed"), ("spf", "want_mail"), ("dmarc", "want_mail")) if flag in data and not on(data, flag)]


def pages(data, base):
    """Important pages as [{"url", "text"}]: one per line, with a text that must be on the page after the address. Also reads what is stored or exported."""
    raw = data.get("pages") or ""
    if isinstance(raw, str) and raw.startswith("["):
        raw = json.loads(raw)
    if isinstance(raw, str):
        raw = [dict(zip(("url", "text"), line.split(None, 1))) for line in raw.splitlines() if line.strip()]
    out = {}
    for item in raw if isinstance(raw, list) else ():
        if not isinstance(item, dict):
            raise FormError("The important pages are damaged.")
        url = on_site(text(item, "url", "Important page", 500), base)
        out[url] = {"url": url, "text": text(item, "text", "Text on an important page", 200, required=False)}
    if len(out) > PAGES:
        raise FormError(f"At most {PAGES} important pages.")
    return list(out.values())


def page_lines(stored):
    """The other way round, for the form."""
    return "\n".join(f"{p['url']} {p['text']}".strip() for p in json.loads(stored)) if str(stored).startswith("[") else stored


def on_site(value, base):
    """An address, or only its end: /checkout/"""
    return address(urllib.parse.urljoin(base, value) if value.startswith("/") else value)


def keep(data):
    """How long results stay, in days."""
    out = {key: number(data, key, label, *history.KEEP[key]) for key, label in (("keep_checks", "Single checks"), ("keep_hours", "Averages per hour"))}
    out["keep_days"] = 0 if on(data, "keep_forever") else number(data, "keep_days", "Days", *history.KEEP["keep_days"])
    if out["keep_hours"] < out["keep_checks"]:
        raise FormError("Averages per hour must stay at least as long as the single checks.")
    return out


def monitor(db, data, kind, old=None):
    """Database columns for a monitor. `data` is a submitted form or an imported entry."""
    out = {"kind": kind, "name": text(data, "name", "Name", 80, required=kind != "site")}
    if kind == "site":
        out["url"] = address(text(data, "url", "Address", 500))
        out["name"] = out["name"] or net.parse_url(out["url"])[1].removeprefix("www.")
        twin = db.one("SELECT id, name, state FROM monitors WHERE url=? AND id != ?", (out["url"], old["id"] if old else 0))
        if twin:
            raise FormError(f"This address is already monitored as {twin['name']}" + (" (in the archive)." if twin["state"] == "archived" else "."))
        group = whole(data.get("group_id"))
        out["group_id"] = group if db.one("SELECT 1 FROM groups WHERE id=?", (group,)) else None
        out["keyword"] = text(data, "keyword", "Required text", 200, required=False)
        out["interval_s"] = number(data, "interval_s", "Check interval", 60, 3600)
        out["skip"] = json.dumps(skipped(data))
        out["source"] = choice(data, "source", "WordPress details", ("none", "plugin", "ssh"))
        out["secret"] = text(data, "secret", "Plugin secret", 200, required=False) or (old["secret"] if old else "")
        out["connection_id"], out["docroot"], out["logname"] = None, "", ""
        if out["source"] == "plugin" and len(out["secret"]) < 32:
            raise FormError("Paste the secret from the WordPress plugin (Settings > SiteWatchBoard). It has at least 32 characters.")
        if out["source"] == "ssh":
            wanted = whole(data.get("connection_id"))
            account = db.one("SELECT * FROM connections WHERE id=?", (wanted,))
            if not account:
                raise FormError("Choose the hosting account for this website, or add one under Hosting first.")
            out["connection_id"] = wanted
            if not account["token"]:       # a report finds the website by its address
                out["docroot"] = folder(text(data, "docroot", "Website folder"), "Website folder")
                out["logname"] = folder(text(data, "logname", "Log name", required=False), "Log name")
        if out["source"] != "plugin":
            out["secret"] = ""
        out["pages"] = json.dumps(pages(data, out["url"]))
        contact = text(data, "contact_page", "Page with the contact form", 500, required=False)
        out["contact_page"] = on_site(contact, out["url"]) if contact else ""
        out["mail_test"] = on(data, "mail_test") if out["source"] == "plugin" else 0
        backup = whole(data.get("backup_id"))
        out["backup_id"] = backup if db.one("SELECT 1 FROM monitors WHERE id=? AND kind='push'", (backup,)) else None
    elif kind == "port":
        try:
            out["host"] = net.clean_host(text(data, "host", "Server", 253))
        except net.NetError as e:
            raise FormError(str(e)) from None
        out["port"] = number(data, "port", "Port", 1, 65535)
        out["interval_s"] = number(data, "interval_s", "Check interval", 60, 3600)
    else:
        unit = choice(data, "unit", "Time unit", UNITS) if "unit" in data else "minutes"
        out["interval_s"] = number(data, "every", "Time without a report", 1, 10000) * UNITS[unit] if "every" in data else number(data, "interval_s", "Time without a report", 60, 366 * 86400)
        if not 60 <= out["interval_s"] <= 366 * 86400:
            raise FormError("Time without a report must be between 1 minute and 1 year.")
    return out


def save_monitor(db, values, old=None):
    """Insert or update. When what we check changes, the live state starts again; the history stays."""
    now = time.time()
    with db.write() as con:
        if old:
            sets = ", ".join(f"{k}=?" for k in values)
            con.execute(f"UPDATE monitors SET {sets} WHERE id=?", (*values.values(), old["id"]))
            if any(values.get(k, old[k]) != old[k] for k in ("url", "host", "port", "keyword")):
                con.execute("UPDATE outages SET ended=?, note='edited' WHERE monitor_id=? AND ended IS NULL", (now, old["id"]))
                con.execute("""UPDATE monitors SET since=?, status='new', fails=0, first_fail=NULL, last_alert=NULL, last_check=NULL, last_ok=NULL,
                               last_ms=NULL, last_msg='' WHERE id=?""", (now, old["id"]))
            if values.get("url", old["url"]) != old["url"]:
                con.execute("DELETE FROM results WHERE monitor_id=? AND kind='links'", (old["id"],))
            return old["id"]
        values = {**values, "created": now, "since": now}
        if values["kind"] == "push":
            values.setdefault("token", secrets.token_urlsafe(24))
        return con.execute(f"INSERT INTO monitors ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", tuple(values.values())).lastrowid


def connection(db, data, old=None):
    """A hosting account that sends reports. Accounts that are read over SSH still work, but only come from older versions."""
    name = text(data, "name", "Name", 80)
    if db.one("SELECT 1 FROM connections WHERE name=? AND id != ?", (name, old["id"] if old else 0)):
        raise FormError("There is already a hosting account with this name.")
    if old["token"] if old else not data.get("target"):
        token = str(data.get("token") or "")
        return {"name": name} if old else {"name": name, "target": "", "token": token if re.fullmatch(r"[A-Za-z0-9_-]{24,100}", token) else secrets.token_urlsafe(24)}
    out = {"name": name, "target": text(data, "target", "SSH login", 200), "port": number(data, "port", "SSH port", 1, 65535),
           "php": text(data, "php", "PHP path"), "script": folder(text(data, "script", "Script path"), "Script path")}
    user, _, host = out["target"].partition("@")
    if not re.match(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$", user) or not host:
        raise FormError("SSH login must look like user@server.example.com")
    try:
        out["target"] = f"{user}@{net.clean_host(host)}"
    except net.NetError as e:
        raise FormError(str(e)) from None
    if not re.match(r"^/?[A-Za-z0-9][A-Za-z0-9._/-]*$", out["php"]):
        raise FormError("PHP path contains characters that are not allowed.")
    return out


def channel(data, kind, old=None):
    """(name, config). Empty password fields keep the stored value."""
    before = json.loads(old["config"]) if old else {}
    name = text(data, "name", "Name", 80)
    if kind == "ntfy":
        topic = text(data, "topic", "Topic", 64)
        if not re.match(r"^[A-Za-z0-9_-]+$", topic):
            raise FormError("The topic can only have letters, numbers, - and _.")
        config = {"server": address(text(data, "server", "Server", required=False) or "https://ntfy.sh"), "topic": topic, "token": text(data, "token", "Token", required=False) or before.get("token", "")}
        same = config["server"] == before.get("server")
        hidden = "token"
    elif kind == "email":
        config = {"host": text(data, "host", "Mail server"), "port": number(data, "port", "Port", 1, 65535), "security": choice(data, "security", "Security", ("starttls", "ssl", "none")),
                  "user": text(data, "user", "User name", required=False), "password": str(data.get("password") or "")[:500] or before.get("password", ""),
                  "sender": text(data, "sender", "From address"), "to": text(data, "to", "To address")}
        try:
            config["host"] = net.clean_host(config["host"])
        except net.NetError as e:
            raise FormError(str(e)) from None
        if not EMAIL.match(config["sender"]) or not EMAIL.match(config["to"]):
            raise FormError("From and To must each be one email address.")
        if config["security"] == "none" and config["user"]:
            raise FormError("Choose STARTTLS or SSL when a user name is set, otherwise the password would travel unprotected.")
        same = config["host"] == before.get("host")
        hidden = "password"
    else:
        config = {"url": address(text(data, "url", "Address", 1000)), "authorization": text(data, "authorization", "Authorization header", 500, required=False) or before.get("authorization", "")}
        same = config["url"] == before.get("url")
        hidden = "authorization"
    # a stored password must not follow to a different server just because the address was edited
    if old and not same and not data.get(hidden):
        config[hidden] = ""
    return name, config


def mailbox(data, old):
    """The mailbox that receives the test emails."""
    out = {"address": text(data, "address", "Email address"), "host": text(data, "host", "Mail server (IMAP)"), "port": number(data, "port", "Port", 1, 65535),
           "user": text(data, "user", "User name"), "password": text(data, "password", "Password", 500, required=False)}
    try:
        out["host"] = net.clean_host(out["host"])
    except net.NetError as e:
        raise FormError(str(e)) from None
    if not EMAIL.match(out["address"]):
        raise FormError("Type one email address.")
    if not out["password"] and old.get("host") == out["host"]:      # a stored password must not follow to a different server
        out["password"] = old.get("password", "")
    if not out["password"]:
        raise FormError("Password is missing.")
    return out


def window(db, data):
    """The row for the table `maintenance`."""
    repeat, minutes = choice(data, "repeat", "Repeat", maintenance.REPEATS), whole(data.get("minutes"))
    if minutes not in LENGTHS:
        raise FormError("Length: choose one of the options.")
    if minutes * 60 > maintenance.LONGEST[repeat]:
        raise FormError("That is too long for work that repeats this often.")
    now, start = time.time() // 60 * 60, now_or(data, db.tz())
    start = now if start is None else start
    if not now - 3600 <= start <= now + 366 * 86400:
        raise FormError("The start must be in the next 12 months.")
    out = {"note": text(data, "note", "Note", 100, required=False), "starts": start, "ends": start + minutes * 60, "repeat": repeat, "group_id": None, "monitor_id": None}
    if scope := str(data.get("scope") or ""):
        table = {"g": "groups", "m": "monitors"}.get(scope[0])
        if not table or not db.one(f"SELECT 1 FROM {table} WHERE id=?", (whole(scope[1:]),)):
            raise FormError("Choose what the work is for.")
        out["group_id" if scope[0] == "g" else "monitor_id"] = whole(scope[1:])
    return out


def now_or(data, tz):
    """The typed start in the time zone of the dashboard, or None for now."""
    typed = text(data, "start", "Start", 20, required=False)
    if data.get("when") != "later" or not typed:
        return None
    try:
        return dt.datetime.strptime(typed[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=tz).timestamp()
    except ValueError:
        raise FormError("The start is not a date and time.") from None


# ---------- alerts ----------
def rule(db, data, old=None):
    """The row for the table `rules`. `old`: a rules.Rule that is being changed; a built-in one keeps its name and measurement."""
    if old and not old.own:
        out = {"code": old.code, "name": "", "metric": "", "op": ""}
        metric, where = old.metric, old.where
    else:
        metric = choice(data, "metric", "Measurement", rules.METRICS)
        out = {"code": old.code if old else f"own-{secrets.token_hex(4)}", "name": text(data, "name", "Name", 60), "metric": metric, "op": choice(data, "op", "Condition", rules.OPS)}
        where = rules.METRICS[metric].where
    out["severity"], out["enabled"] = choice(data, "severity", "Severity", rules.SEVERITIES), int("enabled" in data)
    out["value"] = out["group_id"] = out["monitor_id"] = None
    if metric:
        try:
            out["value"] = float(str(data.get("value", "")).strip().replace(",", "."))
        except ValueError:
            raise FormError("The limit must be a number.") from None
        if not math.isfinite(out["value"]) or not 0 <= out["value"] <= 1e9:
            raise FormError("The limit must be between 0 and 1000000000.")
    scope = str(data.get("scope") or "")
    if scope and where != "account":
        kind, number = scope[0], scope[1:]
        table = {"g": "groups", "m": "monitors"}.get(kind)
        row = db.one(f"SELECT * FROM {table} WHERE id=?", (whole(number),)) if table else None
        if not row or (kind == "g" and where != "site") or (kind == "m" and rules.KINDS[row["kind"]] != where):
            raise FormError("Choose where this alert applies.")
        out["group_id" if kind == "g" else "monitor_id"] = row["id"]
    return out


def choices(data, rule_list):
    """What a notification channel wants: (severities, {code: "always" or "never"})."""
    severities = [s for s in rules.SEVERITIES if f"severity-{s}" in data]
    picks = {r.code: data[f"pick-{r.code}"] for r in rule_list if data.get(f"pick-{r.code}") in ("always", "never")}
    if not severities and "always" not in picks.values():
        raise FormError("Choose at least one severity, or set one alert to always.")
    return severities, picks


# ---------- moving to another server ----------
SITE_KEYS = ("name", "url", "keyword", "interval_s", "source", "docroot", "logname", "contact_page", "mail_test")


def export(db, with_secrets):
    names = {r["id"]: r["name"] for r in db.all("SELECT id, name FROM groups")}
    hosts = {r["id"]: r["name"] for r in db.all("SELECT id, name FROM connections")}
    jobs = {r["id"]: r["name"] for r in db.all("SELECT id, name FROM monitors WHERE kind='push'")}
    items = []
    for m in db.all("SELECT * FROM monitors ORDER BY id"):
        item = {"kind": m["kind"], "state": m["state"], "name": m["name"], "interval_s": m["interval_s"]}
        if m["kind"] == "site":
            item.update({k: m[k] for k in SITE_KEYS}, skip=json.loads(m["skip"]), group=names.get(m["group_id"]), connection=hosts.get(m["connection_id"]), pages=json.loads(m["pages"]), backup=jobs.get(m["backup_id"]))
            if with_secrets and m["secret"]:
                item["secret"] = m["secret"]
        elif m["kind"] == "port":
            item.update(host=m["host"], port=m["port"])
        elif with_secrets:
            item["token"] = m["token"]
        items.append(item)
    return {"sitewatchboard_export": 1, "secrets": bool(with_secrets), "groups": [r["name"] for r in db.all("SELECT name FROM groups ORDER BY position, id")],
            "connections": [{k: c[k] for k in (("name", "token") if with_secrets else ("name",)) if c["token"]} or {k: c[k] for k in ("name", "target", "port", "php", "script")} for c in db.all("SELECT * FROM connections ORDER BY id")], "monitors": items}


def restore(db, data):
    """Add everything from an export that is not here yet. All or nothing. Returns (added, skipped, notes)."""
    if not isinstance(data, dict) or data.get("sitewatchboard_export") != 1 or not isinstance(data.get("monitors"), list):
        raise FormError("This is not a SiteWatchBoard export file.")
    added, skipped, notes, backups = 0, 0, [], {}
    with db.write() as con:
        for name in data.get("groups") or []:
            add_group(db, name, quiet=True)
        for c in data.get("connections") or []:
            if not isinstance(c, dict):
                raise FormError("A hosting account in the file is damaged.")
            if not db.one("SELECT 1 FROM connections WHERE name=?", (str(c.get("name")),)):
                values = connection(db, c)
                con.execute(f"INSERT INTO connections ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", tuple(values.values()))
                if values["target"]:
                    notes.append(f"{values['name']}: add this server's SSH key to the hosting account.")
                elif values["token"] != c.get("token"):
                    notes.append(f"{values['name']}: download the script under Hosting and put it on the hosting account again.")
        for item in data["monitors"]:
            if not isinstance(item, dict) or item.get("kind") not in ("site", "port", "push"):
                raise FormError("An entry in the file is damaged.")
            item, kind, label = {k: v for k, v in item.items() if k != "backup_id"}, item["kind"], str(item.get("name"))[:80]
            try:
                if kind == "site":
                    if db.one("SELECT 1 FROM monitors WHERE url=?", (address(str(item.get("url") or "")),)):
                        skipped += 1
                        continue
                    group = db.one("SELECT id FROM groups WHERE name=?", (str(item.get("group")),))
                    host = db.one("SELECT id FROM connections WHERE name=?", (str(item.get("connection")),))
                    item["group_id"], item["connection_id"] = group["id"] if group else None, host["id"] if host else None
                    if item.get("source") == "plugin" and not item.get("secret"):
                        item["source"] = "none"
                        notes.append(f"{label}: paste the plugin secret again under Edit.")
                elif kind == "port" and db.one("SELECT 1 FROM monitors WHERE kind='port' AND host=? AND port=?", (item.get("host"), item.get("port"))):
                    skipped += 1
                    continue
                elif kind == "push" and db.one("SELECT 1 FROM monitors WHERE kind='push' AND (name=? OR token=?)", (label, str(item.get("token")))):
                    skipped += 1
                    continue
                values = monitor(db, item, kind)
            except FormError as e:
                raise FormError(f"{label}: {e} Nothing was imported.") from None
            values["state"] = item.get("state") if item.get("state") in ("active", "paused", "archived") else "active"
            if kind == "push":
                token = str(item.get("token") or "")
                if re.match(r"^[A-Za-z0-9_-]{16,100}$", token):
                    values["token"] = token
                else:
                    notes.append(f"{label}: has a new report address. Update the job that uses it.")
            backups[save_monitor(db, values)] = str(item.get("backup") or "") if kind == "site" else ""
            added += 1
        for monitor_id, name in backups.items():        # the job may come after the website in the file
            if name:
                con.execute("UPDATE monitors SET backup_id = (SELECT id FROM monitors WHERE kind='push' AND name=?) WHERE id=?", (name, monitor_id))
    return added, skipped, notes


def add_group(db, name, quiet=False):
    name = text({"name": name}, "name", "Group name", 60)
    with db.write() as con:
        if con.execute("SELECT 1 FROM groups WHERE name=?", (name,)).fetchone():
            if quiet:
                return
            raise FormError("There is already a group with this name.")
        con.execute("INSERT INTO groups (name, position) VALUES (?, (SELECT coalesce(max(position), 0) + 1 FROM groups))", (name,))
