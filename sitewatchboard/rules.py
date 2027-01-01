"""The alerts: what is measured, when it is a problem, and how serious it is.

ALERTS are built in. The table `rules` only holds what somebody changed on them, plus the alerts people
made themselves, so a new version can add or improve built-in alerts without touching anybody's choices."""
import re
from typing import Any, Callable, NamedTuple

from .health import get

SEVERITIES = {"critical": "Critical", "warning": "Warning", "info": "Info"}
RANK = {s: i for i, s in enumerate(SEVERITIES)}
OPS = {"below": "goes below", "above": "reaches"}
KINDS = {"site": "site", "port": "port", "push": "job"}


# ---------- what can be measured ----------
class Metric(NamedTuple):
    label: str
    unit: str
    read: Callable          # (record of today, record of the day before) -> number or None
    group: str
    inside: bool = False    # comes from inside the website, so it can be missing for a day
    where: str = "site"     # or "account" for a hosting account


def path(*steps):
    return lambda now, before: get(now, *steps)


def version(now, before):
    found = re.match(r"(\d+)\.(\d+)", str(get(now, "wp", "php") or ""))
    return float(f"{found[1]}.{found[2]}") if found else None


def update_days(now, before):
    return max((now.get("updates_waiting") or {}).values(), default=None)


def core_days(now, before):
    return now.get("core_waiting_days") or None if get(now, "wp", "core_updates") and get(now, "wp", "core_update_type") != "minor" else None


def drop(*steps):
    def read(now, before):
        new, old = get(now, *steps), get(before, *steps)
        return old - new if new is not None and old is not None else None
    return read


def logins(now, before):
    """From the server log, or counted by our plugin."""
    seen, counted = get(now, "log", "auth", "login_posts"), [get(now, "wp", k) for k in ("logins_failed", "logins_ok")]
    return seen if seen is not None else None if None in counted else sum(counted)


def logins_ok(now, before):
    seen = get(now, "log", "auth", "login_ok")
    return seen if seen is not None else get(now, "wp", "logins_ok")


def signups(now, before):
    """Only the attempts that nobody stopped. Bots try all day, and a refused attempt needs no attention."""
    tried = get(now, "log", "auth", "register_posts")
    return None if tried is None else max(0, tried - (get(now, "log", "auth", "register_blocked") or 0))


def is_note(group):
    """Plugins also write their own notes into the PHP error log. Anything that PHP or the database wrote is an error."""
    return not group.get("fatal") and not group["msg"].startswith(("PHP ", "WordPress database error"))


def log_notes(now, before):
    return None if now.get("php_errors") is None else sum(g["n"] for g in now.get("php_error_groups") or [] if is_note(g))


def php_errors(now, before):
    """Our connectors count every line of the log, and list the most frequent messages."""
    return None if now.get("php_errors") is None else max(0, now["php_errors"] - log_notes(now, before))


METRICS = {
    "uptime_24h": Metric("Uptime, last 24 hours", "%", path("uptime_24h"), "Availability"),
    "outages_7d": Metric("Outages in 7 days", "", path("outages_7d"), "Availability"),
    "resp_24h": Metric("Average response, last 24 hours", "ms", path("resp_24h"), "Availability"),
    "tls_days": Metric("SSL certificate, days left", "days", path("tls_days"), "Renewals"),
    "domain_days": Metric("Domain name, days left", "days", path("domain_days"), "Renewals"),
    "speed": Metric("PageSpeed score, mobile", "", path("psi", "mobile", "score"), "Speed"),
    "speed_desktop": Metric("PageSpeed score, desktop", "", path("psi", "desktop", "score"), "Speed"),
    "speed_drop": Metric("PageSpeed mobile, points lost since yesterday", "points", drop("psi", "mobile", "score"), "Speed"),
    "access": Metric("Accessibility score, mobile", "", path("psi", "mobile", "access"), "Speed"),
    "access_desktop": Metric("Accessibility score, desktop", "", path("psi", "desktop", "access"), "Speed"),
    "access_drop": Metric("Accessibility, points lost since yesterday", "points", drop("psi", "mobile", "access"), "Speed"),
    "practice": Metric("Best practices score, mobile", "", path("psi", "mobile", "practice"), "Speed"),
    "practice_desktop": Metric("Best practices score, desktop", "", path("psi", "desktop", "practice"), "Speed"),
    "seo": Metric("SEO score, mobile", "", path("psi", "mobile", "seo"), "Speed"),
    "seo_desktop": Metric("SEO score, desktop", "", path("psi", "desktop", "seo"), "Speed"),
    "seo_drop": Metric("SEO, points lost since yesterday", "points", drop("psi", "mobile", "seo"), "Speed"),
    "lcp": Metric("Main content visible on a phone (LCP)", "ms", path("psi", "mobile", "lcp_ms"), "Speed"),
    "cls": Metric("Layout jumps on a phone (CLS)", "", path("psi", "mobile", "cls"), "Speed"),
    "tbt": Metric("Blocked time on a phone (TBT)", "ms", path("psi", "mobile", "tbt_ms"), "Speed"),
    "page_kb": Metric("Size of the homepage", "KB", path("psi", "mobile", "page_kb"), "Speed"),
    "ttfb": Metric("First byte of the homepage", "ms", path("http", "ttfb_ms"), "Speed"),
    "headers": Metric("Security headers, out of 6", "", path("http", "sec_headers"), "Security"),
    "logins": Metric("Login attempts yesterday", "", logins, "Security", True),
    "logins_ok": Metric("Successful logins yesterday", "", logins_ok, "Security", True),
    "signups": Metric("Sign-up attempts yesterday, not blocked", "", signups, "Security", True),
    "signups_blocked": Metric("Sign-up attempts yesterday, blocked", "", path("log", "auth", "register_blocked"), "Security", True),
    "new_users": Metric("New users yesterday", "", path("wp", "new_users"), "Security", True),
    "admins": Metric("Administrators", "", path("wp", "admins"), "Security", True),
    "uploads_php": Metric("PHP files between the uploads", "", path("wp", "uploads_php"), "Security", True),
    "update_days": Metric("Plugin or theme update waiting", "days", update_days, "WordPress", True),
    "core_days": Metric("Big WordPress update waiting", "days", core_days, "WordPress", True),
    "php": Metric("PHP version", "", version, "WordPress", True),
    "plugins": Metric("Active plugins", "", path("wp", "plugins_active"), "WordPress", True),
    "cron": Metric("Overdue WordPress tasks", "", path("wp", "cron_overdue"), "WordPress", True),
    "db_mb": Metric("Database size", "MB", path("wp", "db_mb"), "WordPress", True),
    "autoload_kb": Metric("Autoloaded options", "KB", path("wp", "autoload_kb"), "WordPress", True),
    "folder_mb": Metric("Size of the website folder", "MB", path("wp", "folder_mb"), "WordPress", True),
    "mails_failed": Metric("Emails not sent yesterday", "", path("wp", "mails_failed"), "Errors and traffic", True),
    "php_fatals": Metric("Fatal PHP errors yesterday", "", path("php_fatals"), "Errors and traffic", True),
    "php_errors": Metric("PHP errors yesterday", "", php_errors, "Errors and traffic", True),
    "log_notes": Metric("Notes of plugins in the PHP error log yesterday", "", log_notes, "Errors and traffic", True),
    "http_5xx": Metric("Server errors (5xx) yesterday", "", path("log", "http_5xx"), "Errors and traffic", True),
    "http_4xx": Metric("Missing pages and refusals (4xx) yesterday", "", path("log", "http_4xx"), "Errors and traffic", True),
    "requests": Metric("Requests yesterday", "", path("log", "requests"), "Errors and traffic", True),
    "traffic_mb": Metric("Data sent yesterday", "MB", path("log", "mb"), "Errors and traffic", True),
    "links_broken": Metric("Broken links", "", path("links", "broken"), "Links and forms"),
    "disk_pct": Metric("Hosting account, disk used", "%", path("disk_pct"), "Hosting accounts", where="account"),
    "disk_gb": Metric("Hosting account, disk used", "GB", path("disk_gb"), "Hosting accounts", where="account"),
    "files": Metric("Hosting account, files", "", path("files"), "Hosting accounts", where="account"),
}


# ---------- built-in alerts ----------
class Alert(NamedTuple):
    code: str
    name: str
    severity: str
    group: str
    metric: str = ""
    op: str = ""
    limit: Any = None
    text: Any = None            # text with {n}, or (number, limit, today, before) -> text
    event: Any = None           # without a number: (today, before) -> text or None
    inside: bool = False
    where: str = "site"         # site, port, job or account
    once: bool = False          # tells about a change, so there is nothing to "solve" the day after


def many(one, more):
    return lambda n, limit, now, before: f"{n} {one if n == 1 else more}"


def spam(now, before):
    new, old = get(now, "http", "spam_words"), get(before, "http", "spam_words")
    return f"Spam words on the homepage rose from {old} to {new}: possible hack" if new is not None and old is not None and new > old else None


def waiting(n, limit, now, before):
    names = sorted(item.split(":", 1)[1] for item, days in now["updates_waiting"].items() if days >= limit)
    return f"Update{'s' if len(names) != 1 else ''} waiting for {n} day{'s' if n != 1 else ''}: {', '.join(names)}"


def core_waiting(n, limit, now, before):
    return f"WordPress {get(now, 'wp', 'core_update_version') or 'update'} waiting for {n} day{'s' if n != 1 else ''}"


def mail_gap(key, text):
    return lambda now, before: text if get(now, "mail", "mx") and key in now["mail"] and not now["mail"][key] else None


def named(text, *steps):
    """An alert that names what it found."""
    return lambda now, before: (found := get(now, *steps)) and text.format(", ".join(found[:5]) + (f" and {len(found) - 5} more" if len(found) > 5 else ""))


def mail_test(now, before):
    """One lost email can be bad luck, so it is sent again before this is an alert."""
    test = now.get("mail_test") or {}
    if test.get("fails", 0) < 2:
        return None
    return "The test email of this website did not arrive" if test["state"] == "lost" else f"The website could not send its test email: {test['why']}"


SSL, DOMAIN = "SSL certificate expires in {n} days", "Domain name expires in {n} days"
ALERTS = [
    Alert("down", "Website is down", "critical", "Availability"),
    Alert("down-port", "Server port does not answer", "critical", "Availability", where="port"),
    Alert("down-job", "Backup or job failed or is silent", "critical", "Availability", where="job"),
    Alert("page", "Important page does not work", "critical", "Availability"),
    Alert("page-files", "Style or script files are missing", "warning", "Availability"),
    Alert("unreachable", "Daily check could not open the homepage", "critical", "Availability", event=lambda now, before: (e := get(now, "http", "error")) and f"Not reachable: {e}"),
    Alert("uptime", "Low uptime", "warning", "Availability", "uptime_24h", "below", 99, "Uptime was {n}% in the last 24 hours"),
    Alert("uptime-low", "Uptime not perfect", "info", "Availability", "uptime_24h", "below", 99.9, "Uptime was {n}% in the last 24 hours"),
    Alert("unstable", "Goes down again and again", "warning", "Availability", "outages_7d", "above", 3, "{n} outages in the last 7 days"),
    Alert("slow", "Slow answers all day", "warning", "Availability", "resp_24h", "above", 3000, "Slow: {n} ms on average in the last 24 hours"),
    Alert("tls-soon", "SSL certificate expires very soon", "critical", "Renewals", "tls_days", "below", 7, SSL),
    Alert("tls", "SSL certificate expires soon", "warning", "Renewals", "tls_days", "below", 14, SSL),
    Alert("tls-early", "SSL certificate was not renewed early", "info", "Renewals", "tls_days", "below", 21, SSL),
    Alert("domain-soon", "Domain name expires very soon", "critical", "Renewals", "domain_days", "below", 7, DOMAIN),
    Alert("domain", "Domain name expires soon", "warning", "Renewals", "domain_days", "below", 30, DOMAIN),
    Alert("domain-early", "Domain name renewal is coming", "info", "Renewals", "domain_days", "below", 60, DOMAIN),
    Alert("spam", "Spam words appeared on the homepage", "critical", "Security", event=spam, once=True),
    Alert("core-files", "WordPress core files were changed", "critical", "Security", inside=True,
          event=lambda now, before: "WordPress core files were changed: check for a hack" if get(now, "wp", "core_checksums_ok") is False else None),
    Alert("plugin-files", "Plugin files were changed", "critical", "Security", event=named("Plugin files were changed: {}. Check for a hack", "wp", "plugins_changed"), inside=True),
    Alert("uploads-php", "PHP files between the uploads", "warning", "Security", "uploads_php", "above", 1, many("PHP file between the uploads: check for a hack", "PHP files between the uploads: check for a hack")),
    Alert("plugin-closed", "Plugin was removed from wordpress.org", "warning", "Security", event=named("Removed from wordpress.org, look for a replacement: {}", "wp", "plugins_closed"), inside=True),
    Alert("plugin-old", "Abandoned plugin", "info", "Security", event=named("No new version for 2 years: {}", "wp", "plugins_old"), inside=True),
    Alert("blacklist", "Server is on a spam blacklist", "warning", "Security",
          event=lambda now, before: (lists := get(now, "blacklist", "listed")) and f"Server address is on a spam blacklist ({', '.join(lists)})"),
    Alert("logins", "Many login attempts", "info", "Security", "logins", "above", 50, "{n} login attempts yesterday"),
    Alert("signups", "Many sign-up attempts", "info", "Security", "signups", "above", 50, inside=True,
          text=lambda n, limit, now, before: f"{n} sign-up attempts yesterday were not blocked" if get(now, "wp", "registration_open") else None),
    Alert("new-users", "Many new users", "info", "Security", "new_users", "above", 5, "{n} new users yesterday"),
    Alert("headers", "Few security headers", "info", "Security", "headers", "below", 3, "Only {n} of 6 recommended security headers are set"),
    Alert("spf", "SPF is missing", "info", "Security", event=mail_gap("spf", "SPF is missing: others can send emails in the name of this domain")),
    Alert("dmarc", "DMARC is missing", "info", "Security", event=mail_gap("dmarc", "DMARC is missing: others can send emails in the name of this domain")),
    Alert("core-minor", "WordPress security update not installed", "warning", "WordPress", inside=True,
          event=lambda now, before: f"WordPress security update {get(now, 'wp', 'core_update_version')} was not installed automatically" if get(now, "wp", "core_update_type") == "minor" else None),
    Alert("core-major", "Big WordPress update waiting long", "warning", "WordPress", "core_days", "above", 14, core_waiting),
    Alert("core-new", "Big WordPress update available", "info", "WordPress", "core_days", "above", 1, core_waiting),
    Alert("updates", "Plugin or theme updates waiting long", "warning", "WordPress", "update_days", "above", 3, waiting),
    Alert("updates-new", "Plugin or theme updates available", "info", "WordPress", "update_days", "above", 1, waiting),
    Alert("hidden", "Hidden from search engines", "warning", "WordPress", inside=True,
          event=lambda now, before: "WordPress asks Google and other search engines not to show this website" if get(now, "wp", "search_hidden") else None),
    Alert("php-old", "Old PHP version", "info", "WordPress", "php", "below", 8.3, "PHP {n} is old and gets no security updates"),
    Alert("cron", "WordPress tasks are stuck", "info", "WordPress", "cron", "above", 5, "{n} scheduled WordPress tasks overdue"),
    Alert("autoload", "Too many autoloaded options", "info", "WordPress", "autoload_kb", "above", 1000, "{n} KB of options are loaded on every page"),
    Alert("no-data", "No data from inside WordPress", "info", "WordPress", event=lambda now, before: now.get("plugin_error") or now.get("ssh_error")),
    Alert("speed", "Mobile speed dropped", "warning", "Speed", "speed_drop", "above", 15, once=True,
          text=lambda n, limit, now, before: f"Mobile speed score dropped from {get(before, 'psi', 'mobile', 'score')} to {get(now, 'psi', 'mobile', 'score')}"),
    Alert("speed-low", "Poor mobile speed", "info", "Speed", "speed", "below", 50, "Mobile speed score is only {n}"),
    Alert("seo-drop", "SEO score dropped", "warning", "Speed", "seo_drop", "above", 10, once=True,
          text=lambda n, limit, now, before: f"SEO score dropped from {get(before, 'psi', 'mobile', 'seo')} to {get(now, 'psi', 'mobile', 'seo')}: check that search engines may still show the homepage"),
    Alert("access-drop", "Accessibility score dropped", "warning", "Speed", "access_drop", "above", 10, once=True,
          text=lambda n, limit, now, before: f"Accessibility score dropped from {get(before, 'psi', 'mobile', 'access')} to {get(now, 'psi', 'mobile', 'access')}"),
    Alert("ttfb", "Slow first byte", "info", "Speed", "ttfb", "above", 2000, "The homepage needed {n} ms for its first byte"),
    Alert("heavy", "Very big homepage", "info", "Speed", "page_kb", "above", 5000, "The homepage loads {n} KB"),
    Alert("fatal", "Fatal PHP errors", "warning", "Errors and traffic", "php_fatals", "above", 1, many("fatal PHP error yesterday", "fatal PHP errors yesterday")),
    Alert("mails", "Emails could not be sent", "warning", "Errors and traffic", "mails_failed", "above", 1, many("email could not be sent yesterday", "emails could not be sent yesterday")),
    Alert("errors-shown", "Visitors can see PHP errors", "info", "Errors and traffic", inside=True,
          event=lambda now, before: "PHP errors are shown to visitors instead of only going to the log" if get(now, "wp", "errors_shown") else None),
    Alert("5xx", "Many server errors", "warning", "Errors and traffic", "http_5xx", "above", 20, "{n} server errors (5xx) yesterday"),
    Alert("php", "PHP errors", "info", "Errors and traffic", "php_errors", "above", 5, "{n} PHP errors yesterday"),
    Alert("links", "Broken links", "info", "Links and forms", "links_broken", "above", 1, many("broken link. The page of this website shows where it is", "broken links. The page of this website shows where they are")),
    Alert("form", "Contact form is missing", "warning", "Links and forms", event=lambda now, before: get(now, "form", "problem")),
    Alert("mail-lost", "Test email did not arrive", "warning", "Links and forms", event=mail_test),
    Alert("mail-spam", "Test email landed in the spam folder", "info", "Links and forms",
          event=lambda now, before: "The test email of this website landed in the spam folder" if get(now, "mail_test", "state") == "spam" else None),
    Alert("report", "Monthly reports are ready", "info", "Reports"),
    Alert("account", "No figures from the hosting account", "warning", "Hosting accounts", event=lambda now, before: now.get("error"), where="account"),
    Alert("disk-full", "Hosting account almost full", "critical", "Hosting accounts", "disk_pct", "above", 95, "Hosting account is {n}% full", where="account"),
    Alert("disk", "Hosting account filling up", "warning", "Hosting accounts", "disk_pct", "above", 85, "Hosting account is {n}% full", where="account"),
]
BUILT_IN = {a.code: a for a in ALERTS}
GROUPS = [*dict.fromkeys(a.group for a in ALERTS), "Your own alerts"]


# ---------- built-in alerts with the changes of this dashboard ----------
def shown(number):
    return f"{number:,.2f}".rstrip("0").rstrip(".") if isinstance(number, float) else f"{number:,}"


class Rule:
    def __init__(self, alert=None, row=None):
        self.alert, self.row, self.own = alert, row, alert is None
        self.code = alert.code if alert else row["code"]
        self.name, self.metric = (alert.name, alert.metric) if alert else (row["name"], row["metric"])
        self.op = alert.op if alert else row["op"]
        self.where = alert.where if alert else METRICS[self.metric].where
        self.group = alert.group if alert else GROUPS[-1]
        self.topic = alert.group if alert else METRICS[self.metric].group
        self.once = bool(alert and alert.once)
        self.inside = bool(alert and alert.inside) or bool(self.metric and METRICS[self.metric].inside)
        self.severity = row["severity"] if row else alert.severity
        self.enabled = bool(row["enabled"]) if row else True
        self.limit = alert.limit if row is None or row["value"] is None else int(row["value"]) if row["value"] == int(row["value"]) else row["value"]
        self.group_id, self.monitor_id = (row["group_id"], row["monitor_id"]) if row else (None, None)
        # built-in alerts on the same number are steps of one alert: only the most serious one is shown
        self.family = self.metric if self.metric and alert else self.code

    def applies(self, m):
        """`m`: a website, port or job; None for a hosting account."""
        if not self.enabled or self.where != (KINDS[m["kind"]] if m else "account"):
            return False
        return m is None or ((self.monitor_id is None or self.monitor_id == m["id"]) and (self.group_id is None or self.group_id == m["group_id"]))

    def find(self, now, before):
        """The message, or None when all is well."""
        if not self.metric:
            return self.alert.event(now, before) if self.alert.event else None
        number = METRICS[self.metric].read(now, before)
        if not isinstance(number, (int, float)) or not (number < self.limit if self.op == "below" else number >= self.limit):
            return None
        if self.own:
            return f"{self.name}: {shown(number)} {METRICS[self.metric].unit}".strip()
        return self.alert.text.format(n=number) if isinstance(self.alert.text, str) else self.alert.text(number, self.limit, now, before)

    @property
    def condition(self):
        if not self.metric:
            return ""
        unit = METRICS[self.metric].unit
        limit = shown(self.limit) + (unit if unit == "%" else f" {unit}" if unit else "")
        return f"{METRICS[self.metric].label}: " + (f"below {limit}" if self.op == "below" else f"{limit} or more")


def load(db):
    rows = {r["code"]: r for r in db.all("SELECT * FROM rules ORDER BY name COLLATE NOCASE")}
    return [Rule(a, rows.get(a.code)) for a in ALERTS] + [Rule(None, r) for code, r in rows.items() if code not in BUILT_IN and r["metric"] in METRICS]


def evaluate(rules, m, now, before, stored=(), stamp=0):
    """Open alerts as [code, text, severity, since], most serious first. `stored`: the open alerts so far."""
    now, before, known = now or {}, before or {}, {s[0]: s for s in stored}
    mute = bool(now.get("plugin_error") or now.get("ssh_error"))
    found, families = [], set()
    strict = lambda r: r.limit if r.op == "below" else -(r.limit or 0)
    for rule in sorted((r for r in rules if r.applies(m)), key=lambda r: (RANK[r.severity], strict(r) if r.metric else 0)):
        text = rule.find(now, before)
        if not text and mute and rule.inside and rule.code in known:
            text = known[rule.code][1]          # no news from inside is not good news
        if text and rule.family not in families:
            families.add(rule.family)
            found.append([rule.code, text, rule.severity, known[rule.code][3] if rule.code in known and len(known[rule.code]) > 3 else stamp])
    order = {r.code: i for i, r in enumerate(rules)}
    return sorted(found, key=lambda p: (RANK[p[2]], order[p[0]]))


def live_rule(rules, m, code=None):
    """The alert for "it does not work", or None when nobody wants to hear about this one."""
    code = code or {"site": "down", "port": "down-port", "push": "down-job"}[m["kind"]]
    return next((r for r in rules if r.code == code and r.applies(m)), None)
