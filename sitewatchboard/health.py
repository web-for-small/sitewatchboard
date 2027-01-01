"""The daily health check of one website: what is measured. What counts as a problem is in rules.py."""
import datetime as dt
import hashlib
import hmac
import json
import re
import shlex
import socket
import subprocess
import threading
import time
import urllib.parse

import dns.exception
import dns.resolver
from publicsuffixlist import PublicSuffixList

from . import links, net

SPAM_WORDS = ("viagra", "casino", "cialis", "porn", "payday loan", "replica watches")
CONNECTOR = "1.2.0"       # the version of our WordPress plugin that comes with this app
PLUGIN_ROUTE = "/sitewatchboard/v1/health"
MAIL_ROUTE = "/sitewatchboard/v1/mail-test"
_PSL_ALL, _PSL_ICANN = PublicSuffixList(), PublicSuffixList(only_icann=True)


def get(data, *path):
    for step in path:
        if not isinstance(data, dict):
            return None
        data = data.get(step)
    return data


# ---------- outside checks ----------
def registered_domain(host):
    """example.co.uk for www.example.co.uk. None for IP addresses and shared hosts such as name.pages.dev."""
    try:
        net.ipaddress.ip_address(host)
        return None
    except ValueError:
        pass
    ours, shared = _PSL_ICANN.privatesuffix(host), _PSL_ALL.privatesuffix(host)
    return ours if ours and ours == shared else None


def homepage(url):
    try:
        r = net.fetch(url, timeout=30)
    except net.NetError as e:
        return {"error": str(e)[:200]}
    h, low = r.headers, r.text().lower()
    names = ("strict-transport-security", "x-content-type-options", "referrer-policy", "content-security-policy", "permissions-policy")
    framed = "x-frame-options" in h or "frame-ancestors" in h.get("content-security-policy", "")
    return {"status": r.status, "ttfb_ms": round(r.ttfb_ms), "total_ms": round(r.total_ms), "html_kb": round(len(r.body) / 1024),
            "sec_headers": sum(n in h for n in names) + framed, "sec_headers_max": 6, "server": h.get("server", "")[:60],
            "cache": (h.get("x-litespeed-cache") or h.get("cf-cache-status") or h.get("x-cache") or "")[:40],
            "spam_words": sum(len(re.findall(rf"\b{re.escape(w)}", low)) for w in SPAM_WORDS)}


def contact_form(url):
    """Is the contact form still on its page? {"problem": text for people, or nothing}"""
    there, error = links.has_form(url)
    return {"problem": "" if there else f"The page with the contact form does not open: {error}" if there is None else "The contact form is missing on its page"}


def _lookup(name, kind):
    try:
        return [r.to_text().replace('" "', "").strip('"') for r in dns.resolver.resolve(name, kind, lifetime=10)]
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return []
    except (dns.exception.DNSException, OSError):
        return None         # could not be checked, which is not the same as missing


def mail_records(domain):
    mx, txt, dmarc = _lookup(domain, "MX"), _lookup(domain, "TXT"), _lookup(f"_dmarc.{domain}", "TXT")
    if mx is None or txt is None or dmarc is None:
        return {"error": "DNS did not answer"}
    policy = None
    for record in dmarc:
        if record.lower().startswith("v=dmarc1"):
            found = re.search(r";\s*p\s*=\s*(\w+)", record, re.I)
            policy = found.group(1).lower() if found else "invalid"
    return {"mx": any(r.split()[-1] != "." for r in mx if r.split()), "spf": any(r.lower().startswith("v=spf1") for r in txt), "dmarc": policy}


def _rdap_days(domain):
    r = net.fetch(f"https://rdap.org/domain/{domain}", headers={"Accept": "application/rdap+json"}, timeout=20)
    if r.status != 200:
        return None
    for event in json.loads(r.body).get("events", []):
        if event.get("eventAction") == "expiration":
            when = dt.datetime.fromisoformat(event["eventDate"].replace("Z", "+00:00"))
            when = when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)
            return (when - dt.datetime.now(dt.timezone.utc)).days
    return None


def _whois(server, query):
    with net.connect(server, 43, 10) as s:
        s.settimeout(10)
        s.sendall(query.encode() + b"\r\n")
        out = b""
        while len(out) < 100_000 and (part := s.recv(4096)):
            out += part
    return out.decode("utf-8", "replace")


def whois_expiry(text):
    for line in text.splitlines():
        if re.search(r"(expiry|expiration|expires|renewal|paid-till|expire)", line, re.I) and ":" in line:
            value = line.split(":", 1)[1].strip()
            for size, pattern in ((10, "%Y-%m-%d"), (11, "%d-%b-%Y"), (10, "%d.%m.%Y"), (10, "%Y.%m.%d"), (10, "%Y/%m/%d")):
                try:
                    return dt.datetime.strptime(value[:size], pattern).date()
                except ValueError:
                    continue
    return None


def domain_days(domain):
    """Days until the domain name expires. None when the registry does not publish it."""
    try:
        days = _rdap_days(domain)
        if days is not None:
            return days
    except (net.NetError, ValueError, KeyError, TypeError, AttributeError):
        pass
    try:
        refer = re.search(r"^refer:\s*(\S+)", _whois("whois.iana.org", domain.rsplit(".", 1)[-1]), re.M)
        date = whois_expiry(_whois(net.clean_host(refer.group(1)), domain)) if refer else None
        return (date - dt.date.today()).days if date else None
    except (OSError, net.NetError):
        return None


def _direct(name, kind):
    """The same question, sent to the servers of the blacklist itself. `name`: four numbers and the blacklist."""
    try:
        servers = [r.address for ns in dns.resolver.resolve(name.split(".", 4)[4], "NS", lifetime=10) for r in dns.resolver.resolve(ns.target, "A", lifetime=5)]
        own = dns.resolver.Resolver(configure=False)
        own.nameservers = servers[:3]
        return [r.to_text() for r in own.resolve(name, kind, lifetime=10)]
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return []
    except (dns.exception.DNSException, OSError, ValueError):
        return None


def _listed(zone, name):
    """Is this address on the blacklist? None when the blacklist does not answer us.

    Blacklists refuse big public DNS servers, and some do it by saying "not listed". Every blacklist has a test address
    that is always listed, so that one shows if an answer can be believed."""
    listed = lambda answers: any(a.startswith("127.0.0.") for a in answers or [])       # 127.255.255.x means "question refused"
    for ask in (_lookup, _direct):
        if listed(ask(f"2.0.0.127.{zone}", "A")):
            answers = ask(f"{name}.{zone}", "A")
            return None if answers is None else listed(answers)
    return None


def blacklist(host):
    try:
        ip = next(i[4][0] for i in socket.getaddrinfo(host, None, socket.AF_INET))
    except (OSError, StopIteration):
        return {}
    if not net.is_public(ip):
        return {"ip": ip}
    name = ".".join(reversed(ip.split(".")))
    found = {zone: _listed(zone, name) for zone in ("zen.spamhaus.org", "b.barracudacentral.org")}
    unknown = [zone for zone, answer in found.items() if answer is None]
    out = {"ip": ip, "unknown": unknown} if unknown else {"ip": ip}
    return out if len(unknown) == len(found) else {**out, "listed": [zone for zone, answer in found.items() if answer]}


# Google measures all of these in one run: the name at Google -> the name in the daily record
SCORES = {"performance": "score", "accessibility": "access", "best-practices": "practice", "seo": "seo"}


def page_speed(url, key, pause=20):
    result = {}
    for strategy in ("mobile", "desktop"):
        query = urllib.parse.urlencode({"url": url, "strategy": strategy, "category": list(SCORES), "key": key}, doseq=True)
        for attempt in range(3):
            try:
                r = net.fetch(f"https://www.googleapis.com/pagespeedonline/v5/runPagespeed?{query}", timeout=120, max_bytes=20_000_000)
                data = json.loads(r.body)
                if r.status != 200:
                    raise net.NetError(str(get(data, "error", "message") or f"HTTP {r.status}")[:160])
                audits, found = data["lighthouseResult"]["audits"], data["lighthouseResult"]["categories"]
                value = lambda name: audits[name]["numericValue"]
                result[strategy] = {"score": round(found["performance"]["score"] * 100),
                                    "lcp_ms": round(value("largest-contentful-paint")), "cls": round(value("cumulative-layout-shift"), 3),
                                    "tbt_ms": round(value("total-blocking-time")), "page_kb": round(value("total-byte-weight") / 1024),
                                    # a score Google could not work out is left out, the speed is still good
                                    **{ours: round(score * 100) for name, ours in SCORES.items() if name != "performance" and _number(score := get(found, name, "score")) is not None}}
                break
            except (net.NetError, ValueError, KeyError, TypeError) as e:
                result[strategy] = {"error": str(e).replace(key, "***")[:160] if isinstance(e, net.NetError) else "Google sent an unexpected answer"}
                if attempt < 2:
                    time.sleep(pause)       # Google sometimes fails one run
    return result


# ---------- what comes from inside a website ----------
# A hacked website can answer anything, so every value is checked before it is used or stored.
def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1e12 else None


def _flag(value):
    return value if isinstance(value, bool) else None


def plain(text, limit=220):
    """One line of printable text."""
    return " ".join("".join(c if c.isprintable() else " " for c in text[:5000]).split())[:limit]


def _text(value):
    return plain(value) if isinstance(value, str) else None


def _name(value):
    return _text(str(value) if _number(value) is not None else value)       # PHP turns a folder named 2024 into a number


def _cell(value):
    return _text(value) if isinstance(value, str) else _number(value)


def _list(read, most):
    def check(value):
        found = [read(v) for v in value[:most]] if isinstance(value, list) else [None]
        return None if None in found else found
    return check


def _group(value):
    wrong = []
    found = tidy(value, {"msg": _text, "n": _number, "first": _text, "last": _text, "fatal": _flag, "events": _number, "times": _list(_text, 10), "requests": _list(_text, 10)}, wrong)
    return found if not wrong and "msg" in found and "n" in found else None


INSIDE = {
    "wp": {**dict.fromkeys(("core_updates", "plugin_updates", "theme_updates", "plugins_active", "admins", "db_mb", "autoload_kb", "core_modified", "core_missing", "cron_overdue", "new_users",
                          "logins_failed", "logins_ok", "mails_failed", "uploads_php", "folder_mb", "plugins_verified"), _number),
           "version": _text, "php": _text, "core_update_version": _text, "core_update_type": lambda v: v if v in ("minor", "major") else None,
           "plugins_to_update": _list(_name, 500), "themes_to_update": _list(_name, 500), "core_checksums_ok": _flag, "registration_open": _flag,
           "search_hidden": _flag, "errors_shown": _flag, **dict.fromkeys(("plugins_changed", "plugins_closed", "plugins_old"), _list(_name, 100)), "suspicious_files": _list(_text, 10)},
    "log": {**dict.fromkeys(("requests", "http_5xx", "http_4xx", "mb", "wp_login_hits", "xmlrpc_hits"), _number),
            "auth": {**dict.fromkeys(("login_posts", "login_ok", "login_blocked", "register_posts", "register_blocked", "xmlrpc_posts", "unique_ips"), _number), "top_ips": _list(_list(_cell, 2), 10)}},
    "php_errors": _number, "php_fatals": _number, "php_error_groups": _list(_group, 10), "plugin": _text,
}
ACCOUNT = dict.fromkeys(("disk_gb", "disk_pct", "files", "db_mb"), _number)


def tidy(data, shape, wrong):
    """Only the known values that make sense. The names of the others are added to `wrong`."""
    if not isinstance(data, dict):
        wrong.append("answer")
        return {}
    out = {}
    for key, read in shape.items():
        value = data.get(key)
        if value is None:
            continue
        if isinstance(read, dict):
            out[key] = tidy(value, read, wrong) if isinstance(value, dict) else wrong.append(key) or {}
        elif (found := read(value)) is None:
            wrong.append(key)
        else:
            out[key] = found
    return out


def nonsense(wrong):
    return f"values that make no sense were left out ({', '.join(wrong[:6])})"


# ---------- inside WordPress ----------
def plugin_data(url, secret):
    """Everything our plugin finds. On a big website it needs more than one request to look at all files."""
    for wait in (2, 2, 2, 0):
        found, unfinished = _ask_plugin(url, secret)
        if not unfinished or not wait:
            return found
        time.sleep(wait)        # a signature is made of the time and works only once


def _ask_plugin(url, secret):
    """(result, is there more to come?). Signed request to the SiteWatchBoard Connector plugin."""
    base = url.split("?", 1)[0].rstrip("/")
    last = "no answer"
    for address in (f"{base}/wp-json{PLUGIN_ROUTE}", f"{base}/?rest_route={PLUGIN_ROUTE}"):   # second form: plain permalinks
        stamp = str(int(time.time()))
        signature = hmac.new(secret.encode(), f"{stamp}\nPOST\n{PLUGIN_ROUTE}".encode(), hashlib.sha256).hexdigest()
        try:
            r = net.fetch(address, "POST", {"X-SWB-Time": stamp, "X-SWB-Sig": signature, "Content-Length": "0"}, b"", timeout=90, redirects=0)
            if r.status in (301, 302, 307, 308):
                return {"plugin_error": f"The website redirects to {r.headers.get('location', '?')[:100]}. Use that address for this website."}, False
            data = json.loads(r.body) if r.status == 200 else None
            if isinstance(data, dict) and data.get("schema") == 1 and isinstance(data.get("wp"), dict):
                wrong = []
                found = tidy(data, {k: v for k, v in INSIDE.items() if k != "log"}, wrong)
                return ({**found, "plugin_error": f"WordPress plugin: {nonsense(wrong)}"} if wrong else found), data.get("unfinished") is True
            last = "not found or wrong secret" if r.status == 404 else "too many wrong attempts" if r.status == 429 else f"HTTP {r.status}"
        except net.NetError as e:
            last = str(e)
        except (ValueError, RecursionError):
            last = "unexpected answer"
    return {"plugin_error": f"WordPress plugin: {last}"}, False


def send_test_email(url, secret, address, code):
    """Our plugin sends one email with fixed words. Returns what went wrong, or nothing."""
    base, last = url.split("?", 1)[0].rstrip("/"), "no answer"
    body = json.dumps({"to": address, "code": code}).encode()
    for place in (f"{base}/wp-json{MAIL_ROUTE}", f"{base}/?rest_route={MAIL_ROUTE}"):
        stamp = str(int(time.time()))
        # the address is part of the signature, so nobody can send it somewhere else
        signature = hmac.new(secret.encode(), f"{stamp}\nPOST\n{MAIL_ROUTE}\n".encode() + body, hashlib.sha256).hexdigest()
        try:
            r = net.fetch(place, "POST", {"X-SWB-Time": stamp, "X-SWB-Sig": signature, "Content-Type": "application/json"}, body, timeout=60, redirects=0)
            data = json.loads(r.body) if r.status == 200 else None
            if isinstance(data, dict) and isinstance(data.get("sent"), bool):
                return "" if data["sent"] else _text(data.get("error")) or "WordPress gave no reason"
            last = f"it needs our plugin {CONNECTOR} or newer" if r.status == 404 else "too many test emails today" if r.status == 429 else f"HTTP {r.status}"
        except net.NetError as e:
            last = str(e)
        except (ValueError, RecursionError):
            last = "unexpected answer"
    return last


class SSH:
    """Read-only access to a cPanel account with the key kept in the data folder."""
    MOST = 5_000_000        # characters in one answer

    def __init__(self, folder):
        self.key, self.known = f"{folder}/id_ed25519", f"{folder}/known_hosts"

    def run(self, connection, command, timeout=300):
        host = connection["target"].split("@", 1)[1]
        net.resolve(host, connection["port"])
        process = subprocess.Popen(
            ["ssh", "-i", self.key, "-p", str(connection["port"]), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20",
             "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={self.known}", "--", connection["target"], command],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True, errors="replace")
        # both are read with a limit, because a hacked server could send without end
        errors, late = [], []
        guard = threading.Timer(timeout, lambda: (late.append(1), process.kill()))
        reader = threading.Thread(target=lambda: errors.append(process.stderr.read(20_000)), daemon=True)
        guard.daemon = True
        with process:
            guard.start()
            reader.start()
            try:
                out = process.stdout.read(self.MOST + 1)
                if len(out) > self.MOST:
                    raise net.NetError("SSH: the answer is too long")
                code = process.wait()
            finally:
                process.kill()
                guard.cancel()
                reader.join(5)
        if late:
            raise subprocess.TimeoutExpired("ssh", timeout)
        if code == 255:
            lines = [x for x in "".join(errors).strip().splitlines() if x.strip()]
            raise net.NetError("SSH: " + (plain(lines[-1], 160) if lines else "connection failed"))
        return out

    def site(self, connection, docroot, logname, day):
        command = " ".join([connection["php"], "~/" + shlex.quote(connection["script"]), shlex.quote(docroot), shlex.quote(logname or "-"),
                            day.strftime("%d/%b/%Y"), day.strftime("%d-%b-%Y")])
        try:
            data = json.loads(self.run(connection, command))
            if not isinstance(data, dict):
                raise ValueError
            wrong = []
            found = tidy(data, INSIDE, wrong)
            return {**found, "ssh_error": f"SSH: {nonsense(wrong)}"} if wrong else found or {"ssh_error": "SSH: no WordPress in that folder"}
        except (net.NetError, OSError) as e:
            return {"ssh_error": net.describe(e)}
        except subprocess.TimeoutExpired:
            return {"ssh_error": "SSH: no answer in time"}
        except (ValueError, RecursionError):
            return {"ssh_error": "SSH: the script did not send data. Check the script path, PHP path and folder."}

    def account(self, connection):
        """Disk use of the whole hosting account (cPanel)."""
        try:
            raw = self.run(connection, "uapi --output=json ResourceUsage get_usages; echo '@@SPLIT@@'; uapi --output=json Mysql list_databases", 90)
            usage, databases = raw.split("@@SPLIT@@", 1)
            data = {d["id"]: d for d in json.loads(usage)["result"]["data"]}
            disk = data["disk_usage"]
            # cPanel adds a cached database total that can be out of date, so the real sizes are used instead
            cached = int(get(data, "cachedmysqldiskusage", "usage") or 0)
            real = sum(int(d.get("disk_usage") or 0) for d in json.loads(databases)["result"]["data"] or [])
            used, most = int(disk["usage"]) - cached + real, int(disk.get("maximum") or 0)
            return {"disk_gb": round(used / 1e9, 2), "disk_pct": round(100 * used / most, 1) if most else None,
                    "files": int(get(data, "filesusage", "usage") or 0), "db_mb": round(real / 1e6)}
        except (net.NetError, OSError) as e:
            return {"error": net.describe(e)}
        except subprocess.TimeoutExpired:
            return {"error": "SSH: no answer in time"}
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
            return {"error": "The server did not send cPanel usage data"}


# ---------- hosting accounts that send reports ----------
LATE = 30 * 3600        # a report comes once a day


def read_report(data):
    """What the script on a hosting account sent, reduced to the values that make sense."""
    sites = []
    for site in data["sites"][:500] if isinstance(data.get("sites"), list) else ():
        names = site.get("domains") if isinstance(site, dict) else None
        names = [n.lower() for n in names[:50] if isinstance(n, str) and re.fullmatch(r"[A-Za-z0-9.-]{1,253}", n)] if isinstance(names, list) else []
        if names:
            wrong = []
            found = tidy(site, INSIDE, wrong)
            sites.append({"domains": names, **found, **({"ssh_error": f"Hosting report: {nonsense(wrong)}"} if wrong else {})})
    return {"received": time.time(), "account": tidy(data.get("account") or {}, ACCOUNT, []), "sites": sites}


def _report(connection):
    """(report, None), or (None, what is wrong with it)."""
    report = json.loads(connection["report"]) if connection["report"] else None
    if not report:
        return None, "waiting for the first report"
    hours = (time.time() - report["received"]) / 3600
    return (report, None) if hours * 3600 < LATE else (None, f"no report for {hours:.0f} hours. Is the cron job still there?")


def reported(connection, host):
    """The part of a hosting report about one website."""
    report, problem = _report(connection)
    plain_name = host.lower().removeprefix("www.")
    site = next((s for s in report["sites"] if plain_name in (d.removeprefix("www.") for d in s["domains"])), None) if report else None
    if site is None:
        return {"ssh_error": f"Hosting account {connection['name']}: " + (problem or "this website is not in the report")}
    found = {k: v for k, v in site.items() if k != "domains"}
    return found or {"ssh_error": f"Hosting account {connection['name']}: no figures about this website"}


def reported_account(connection):
    if not connection["report"]:
        return None
    report, problem = _report(connection)
    return report["account"] or {"error": "The report has no disk figures"} if report else {"error": problem[0].upper() + problem[1:]}


# ---------- what is measured ----------
# key: (label, group, where the values are in the daily record)
MEASURES = {
    "tls": ("SSL certificate", "Renewals", ("tls_days",)),
    "domain": ("Domain name", "Renewals", ("domain_days",)),
    "spf": ("SPF record", "Mail", ("mail.spf",)),
    "dmarc": ("DMARC record", "Mail", ("mail.dmarc",)),
    "speed": ("Google PageSpeed", "Speed", ("psi",)),
    "homepage": ("First byte and size of the homepage", "Speed", ("http.ttfb_ms", "http.total_ms", "http.html_kb")),
    "headers": ("Security headers", "Security", ("http.sec_headers",)),
    "spam": ("Spam words on the homepage", "Security", ("http.spam_words",)),
    "blacklist": ("Spam blacklists", "Security", ("blacklist",)),
    "files": ("Changed core files", "WordPress", ("wp.core_checksums_ok", "wp.core_modified", "wp.core_missing")),
    "core": ("WordPress updates", "WordPress", ("wp.core_updates", "wp.core_update_type", "wp.core_update_version", "core_waiting_days")),
    "updates": ("Plugin and theme updates", "WordPress", ("wp.plugins_to_update", "wp.themes_to_update", "updates_waiting")),
    "php": ("PHP version", "WordPress", ("wp.php",)),
    "plugins": ("Number of plugins", "WordPress", ("wp.plugins_active",)),
    "users": ("Administrators, new users, open sign-up", "WordPress", ("wp.admins", "wp.new_users", "wp.registration_open")),
    "plugin_files": ("Changed plugin files, PHP files between the uploads", "WordPress", ("wp.plugins_changed", "wp.plugins_verified", "wp.uploads_php", "wp.suspicious_files")),
    "care": ("Abandoned plugins", "WordPress", ("wp.plugins_closed", "wp.plugins_old")),
    "search": ("Hidden from search engines", "WordPress", ("wp.search_hidden",)),
    "folder": ("Size of the website folder", "WordPress", ("wp.folder_mb",)),
    "cron": ("Overdue tasks", "WordPress", ("wp.cron_overdue",)),
    "database": ("Database size", "WordPress", ("wp.db_mb", "wp.autoload_kb")),
    "php_errors": ("PHP errors", "Errors and traffic", ("php_errors", "php_fatals", "php_error_groups")),
    "5xx": ("Server errors", "Errors and traffic", ("log.http_5xx",)),
    "traffic": ("Visits and data", "Errors and traffic", ("log.requests", "log.mb", "log.http_4xx")),
    "logins": ("Login and sign-up attempts", "Errors and traffic", ("log.auth", "wp.logins_failed", "wp.logins_ok")),
    "mails": ("Emails that could not be sent", "Errors and traffic", ("wp.mails_failed",)),
    "errors_shown": ("PHP errors visible to visitors", "Errors and traffic", ("wp.errors_shown",)),
    "links": ("Broken links", "Links and forms", ("links",)),
    "page_files": ("Missing style and script files", "Links and forms", ()),     # never in the daily record
    "form": ("Contact form and test email", "Links and forms", ("form", "mail_test")),
}


def skipped(db, m):
    """What is not measured for this website: switched off for everything, or only here."""
    return set(db.get("off")) | set(json.loads(m["skip"]))


def strip(record, off):
    """The record without the values that are switched off."""
    for key in off:
        for place in MEASURES[key][2] if key in MEASURES else ():
            *folder, last = place.split(".")
            part = get(record, *folder) if folder else record
            if isinstance(part, dict):
                part.pop(last, None)
    return record


# ---------- one full check ----------
def collect(monitor, *, psi_key="", ssh=None, connection=None, reports=(), yesterday=None, off=()):
    """`connection`: the hosting account of this website. `reports`: all accounts that send reports."""
    url, host = monitor["url"], net.parse_url(monitor["url"])[1]
    domain = registered_domain(host)
    record = {"http": homepage(url), "domain": domain, "domain_days": domain_days(domain) if domain and "domain" not in off else None,
              "tls_days": net.tls_days_left(host, net.parse_url(url)[2]) if url.startswith("https:") and "tls" not in off else None,
              "mail": mail_records(domain) if domain and not {"spf", "dmarc"} <= set(off) else {}, "blacklist": blacklist(host) if "blacklist" not in off else {}}
    if "speed" not in off and psi_key:
        record["psi"] = page_speed(url, psi_key)
    if monitor["source"] == "plugin":
        record.update(plugin_data(url, monitor["secret"]))
        if log := next((found["log"] for c in reports if "log" in (found := reported(c, host))), None):
            record["log"] = log         # visits and server errors are only in the server log
    elif monitor["source"] == "ssh" and connection:
        record.update(reported(connection, host) if connection["token"] else ssh.site(connection, monitor["docroot"], monitor["logname"], yesterday))
    return strip(record, off)


def _pending(record):
    wp = record.get("wp") or {}
    return {f"plugin:{x}" for x in wp.get("plugins_to_update") or []} | {f"theme:{x}" for x in wp.get("themes_to_update") or []}


def add_waiting(record, older):
    """How many days in a row each update has been waiting. `older`: earlier daily records, newest first."""
    waiting = {item: 1 for item in _pending(record)}
    alive, core = set(waiting), 1 if get(record, "wp", "core_updates") else 0
    core_alive = bool(core)
    for past in older:
        if not past.get("wp"):
            continue                # that day has no WordPress data, which does not break the row
        alive &= _pending(past)
        for item in alive:
            waiting[item] += 1
        core_alive = core_alive and bool(get(past, "wp", "core_updates"))
        core += core_alive
        if not alive and not core_alive:
            break
    record["updates_waiting"], record["core_waiting_days"] = waiting, core


def updates_text(record):
    """All waiting updates in a few words, or nothing."""
    wp, parts = record.get("wp") or {}, []
    if wp.get("core_updates"):
        parts.append(f"WordPress {wp.get('core_update_version') or ''}".strip())
    for kind in ("plugin", "theme"):
        if n := len(wp.get(f"{kind}s_to_update") or []):
            parts.append(f"{n} {kind}{'s' if n != 1 else ''}")
    return ", ".join(parts)
