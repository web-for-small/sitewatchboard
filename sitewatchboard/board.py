"""Turns stored results into what the pages show. No HTML here except the small SVG drawings."""
import datetime as dt
import html
import json
import re
import shutil
import time

from markupsafe import Markup

from . import __version__, acks, charts, links, maintenance, rules
from .engine import disk_state, duration
from .health import CONNECTOR, get, skipped, strip, updates_text

E = html.escape
CSS = {"critical": "bad", "warning": "warn", "info": "info"}


class Board:
    def __init__(self, db, engine, user=None):
        self.db, self.engine, self.user = db, engine, user      # with a user: only what this person may see
        self.scope = user.scope() if user else ""
        self.tz, self.now = db.tz(), time.time()
        self.rules = rules.load(db)
        self.topics = {r.code: {r.topic, r.metric, r.code} for r in self.rules}
        self.today = dt.datetime.fromtimestamp(self.now, self.tz).date()
        self.days = [self.today - dt.timedelta(days=29 - i) for i in range(30)]

    # ---------- small helpers ----------
    def local(self, ts, pattern="%a %-d %b %H:%M"):
        return dt.datetime.fromtimestamp(ts, self.tz).strftime(pattern) if ts else "-"

    def ago(self, ts):
        return f"{duration(self.now - ts)} ago" if ts else "never"

    def uptime(self, monitor_id):
        rows = {r["day"]: r for r in self.db.all("SELECT * FROM uptime WHERE monitor_id=? AND day>=?", (monitor_id, self.days[0].isoformat()))}
        out = []
        for day in self.days:
            r = rows.get(day.isoformat())
            total = r["up_s"] + r["down_s"] if r else 0
            out.append((day, 100 * r["up_s"] / total if total else None, r["down_s"] if r else 0, r["up_s"] if r else 0))
        return out

    @staticmethod
    def percent(days):
        up, down = sum(d[3] for d in days), sum(d[2] for d in days)
        return int(10000 * up / (up + down)) / 100 if up + down else None

    @staticmethod
    def level(pct):
        return "na" if pct is None else "ok" if pct >= 99.9 else "warn" if pct >= 99 else "bad"

    def strip(self, days):
        out = ['<svg class="strip" viewBox="0 0 208 16" role="img" aria-label="Uptime per day, last 30 days">']
        for i, (day, pct, down, _) in enumerate(days):
            tip = f"{day:%a %-d %b} · " + ("no data" if pct is None else f"{int(pct * 100) / 100:.2f}%" + (f" · down {duration(down)}" if down >= 1 else ""))
            out.append(f'<rect class="{self.level(pct)}" x="{i * 7}" y="0" width="5" height="16" rx="1.5"><title>{E(tip)}</title></rect>')
        return Markup("".join(out) + "</svg>")

    @staticmethod
    def spark(values, w=96, h=22):
        points = [(i, v) for i, v in enumerate(values) if v is not None]
        if len(points) < 2:
            return ""
        low, high = min(v for _, v in points), max(v for _, v in points)
        span = (high - low) or 1
        line = [f"{i * w / (len(values) - 1):.1f},{h - 3 - (v - low) / span * (h - 6):.1f}" for i, v in points]
        x, y = line[-1].split(",")
        return Markup(f'<svg class="sp" viewBox="0 0 {w} {h}" preserveAspectRatio="none" aria-hidden="true"><polyline points="{" ".join(line)}"/><circle cx="{x}" cy="{y}" r="2.2"/></svg>')

    def last24(self, monitor_id):
        """Response times of the last 24 hours in 30-minute steps."""
        step, count = 1800, 48
        start = (int(self.now) // step + 1) * step - step * count
        rows = {r["b"]: r for r in self.db.all("""SELECT CAST((ts - ?) / ? AS INTEGER) AS b, avg(CASE WHEN ok THEN ms END) AS mean, min(CASE WHEN ok THEN ms END) AS low,
                max(CASE WHEN ok THEN ms END) AS high, sum(NOT ok) AS failed FROM checks WHERE monitor_id=? AND ts>=? GROUP BY b""", (start, step, monitor_id, start))}
        points, band, failed = [], [], []
        for i in range(count):
            r, clock = rows.get(i), self.local(start + i * step, "%H:%M")
            bad = f" · {r['failed']} failed" if r and r["failed"] else ""
            if bad:
                failed.append(i)
            if r and r["mean"] is not None:
                points.append((i, r["mean"], f"{clock} · average {r['mean']:.0f} ms · {r['low']:.0f} to {r['high']:.0f} ms{bad}"))
                band.append((r["low"], r["high"]))
            else:
                points.append((i, None, f"{clock} · no data{bad}"))
                band.append((None, None))
        labels = [(0, self.local(start, "%H:%M")), (24, self.local(start + 24 * step, "%H:%M")), (47, "now")]
        return points, band, failed, labels

    def by_hour(self, monitor_id):
        """Average response time of every hour since yesterday, for the small line in a row. Much less to read than every single check."""
        first = (int(self.now) // 3600 - 23) * 3600
        rows = {r["hour"]: r["mean"] for r in self.db.all("SELECT hour, ms_sum / timed AS mean FROM hourly WHERE monitor_id=? AND hour>=? AND timed > 0", (monitor_id, first))}
        return [rows.get(first + i * 3600) for i in range(24)]

    def daily(self, m, limit=30):
        off = skipped(self.db, m)
        return [(r["day"], strip(json.loads(r["data"]), off)) for r in self.db.all("SELECT day, data FROM daily WHERE monitor_id=? ORDER BY day DESC LIMIT ?", (m["id"], limit))]

    # ---------- messages ----------
    def seen(self, ack):
        """What to say about an acknowledged message, or None when it is open."""
        if not ack:
            return None
        by = f"by {ack['by']} " if not self.user or self.user.admin else ""
        return f"{by}{self.ago(ack['at'])}, returns {self.local(ack['until'], '%-d %b')} at the latest"

    def down(self, m):
        return {"rank": 0, "kind": "Down", "css": "bad", "live": True, "text": m["last_msg"], "due": f"for {duration(self.now - (m['first_fail'] or self.now))}", "due_css": "now"}

    def result(self, m, kind):
        row = self.db.one("SELECT data FROM results WHERE monitor_id=? AND kind=?", (m["id"], kind))
        return json.loads(row["data"]) if row else None

    def pages(self, m):
        """The important pages of a website: [{"url", "text", "ok", "ms", "msg", "at", "told"}]"""
        states = (self.result(m, "pages") or {}) if m["pages"] != "[]" else {}
        return [{"ok": None, "ms": None, "msg": "Not checked yet", "at": None, "told": 0, **states.get(p["url"], {}), **p} for p in json.loads(m["pages"])]

    def pages_down(self, m):
        """Messages about important pages that do not work."""
        rule, seen = rules.live_rule(self.rules, m, "page"), acks.active(m, self.now)
        return [{"target": f"m{m['id']}", "code": f"page:{p['url']}", "live": True, "seen": self.seen(seen.get(f"page:{p['url']}")), "rank": 0, "kind": "Page down", "css": CSS[rule.severity], "text": f"{p['url']}: {p['msg']}",
                 "due": f"for {duration(self.now - p['since'])}", "due_css": "now"} for p in self.pages(m) if p["told"] and rule]

    def files(self, m):
        """The last look at the style and script files, or None."""
        return None if "page_files" in skipped(self.db, m) else self.result(m, "files")

    def files_missing(self, m):
        """The message about style and script files that do not load."""
        rule, found = rules.live_rule(self.rules, m, "page-files"), self.files(m)
        if not rule or not found or not found["told"]:
            return []
        return [{"target": f"m{m['id']}", "code": "files", "seen": self.seen(acks.active(m, self.now).get("files")), "rank": rules.RANK[rule.severity] + 1, "kind": rules.SEVERITIES[rule.severity], "css": CSS[rule.severity],
                 "text": links.missing(found["bad"]), "due": f"for {duration(self.now - found['since'])}", "due_css": "", "days": acks.DAYS_INFO if rule.severity == "info" else acks.DAYS}]

    def open_alerts(self, target, row):
        """The open alerts of a website or hosting account, ready to show."""
        seen = acks.active(row, self.now)
        return [{"target": target, "code": f"alert:{code}", "seen": self.seen(seen.get(f"alert:{code}")), "rank": rules.RANK[severity] + 1, "kind": rules.SEVERITIES[severity], "css": CSS[severity],
                 "text": text, "due": f"since {self.local(since, '%-d %b')}", "due_css": "", "days": acks.DAYS_INFO if severity == "info" else acks.DAYS} for code, text, severity, since in json.loads(row["problems"])]

    @staticmethod
    def worst(alerts):
        """Colour of the most serious alert nobody has acknowledged. Information alone keeps it green."""
        return next((css for css in ("bad", "warn") if any(a["css"] == css and not a["seen"] for a in alerts)), "ok")

    def colour(self, alerts, *topics, but=()):
        """Colour of one cell: the most serious open alert about this topic, acknowledged or not."""
        about = {a["css"] for a in alerts if self.topics.get(a["code"][6:], set()) & set(topics) and a["code"][6:] not in but}
        return next((css for css in ("bad", "warn") if css in about), "ok")

    # ---------- one website ----------
    def site(self, m, detail=True):
        """Without `detail`: only what a closed row of the dashboard shows."""
        history = self.daily(m, 30 if detail else 1)
        rec = history[0][1] if history else None
        alerts, paused = self.open_alerts(f"m{m['id']}", m), m["state"] != "active"
        alerts = ([] if paused else self.pages_down(m) + self.files_missing(m)) + alerts
        rest = None if paused or m["status"] == "down" else maintenance.current(self.db, m, self.now)
        days = self.uptime(m["id"])
        pct = self.percent(days)
        live = {"up": ("ok", "UP"), "down": ("bad", "DOWN"), "pending": ("warn", "CHECKING"), "new": ("na", "NEW")}[m["status"]] if m["state"] == "active" else ("na", "PAUSED")
        live = ("na", "MAINTENANCE") if rest else live
        worst = self.worst(alerts)
        state = "na" if paused or (rest and worst == "ok") else "bad" if "bad" in (worst, live[0]) else "warn" if "warn" in (worst, live[0]) else "ok" if m["status"] == "up" else "na"
        view = {"m": m, "id": m["id"], "name": m["name"], "url": m["url"], "state": state, "live": live, "rec": rec, "days": days, "uptime": pct, "paused": paused, "rest": rest and self.local(rest), "resting": bool(rest) and not m["last_ok"],
                "strip": self.strip(days), "spark": self.spark(self.by_hour(m["id"])), "current": m["last_ms"] if m["last_ok"] else None, "busy": self.engine.busy(m["id"]), "cells": self.cells(m, rec, alerts, paused), "alarms": [a for a in alerts if a["css"] != "info"], "infos": [a for a in alerts if a["css"] == "info"], "serious": m["status"] == "down" or any(a["css"] != "info" and not a["seen"] for a in alerts),
                "updates": sum(len(get(rec, "wp", k) or []) for k in ("plugins_to_update", "themes_to_update")) + (get(rec, "wp", "core_updates") or 0) if rec else 0,
                "speed": get(rec, "psi", "mobile", "score"), "speed_desktop": get(rec, "psi", "desktop", "score"), "attention": [], "secret_missing": m["source"] == "plugin" and not m["secret"]}
        if not paused:
            if m["status"] == "down":
                view["attention"].append({"target": f"m{m['id']}", "code": "down", "seen": self.seen(acks.active(m, self.now).get("down")), **self.down(m)})
            view["attention"] += alerts
        if detail:
            view["boxes"], view["charts"] = self.boxes(rec, self.pages(m), self.files(m)), self.charts(m, days, *self.last24(m["id"]), history)
            view["history"] = [(day, r, rules.php_errors(r, None)) for day, r in history[:14]]
        return view

    def cells(self, m, rec, alerts, paused):
        """The middle columns of a table row: (label, main text, small text, state, tooltip)."""
        if not rec:
            text = "paused" if paused else "first check soon"
            return [(label, "-", text if label == "Speed" else "", "na", "") for label in ("Speed", "WordPress", "Errors", "Security", "Mail", "Renewals")]
        out, wp = [], rec.get("wp") or {}
        mobile, desktop = get(rec, "psi", "mobile", "score"), get(rec, "psi", "desktop", "score")
        out.append(("Speed", "-", "failed" if rec.get("psi") else "", "na", get(rec, "psi", "mobile", "error") or "Not measured") if mobile is None else
                   ("Speed", str(mobile), f"desktop {'-' if desktop is None else desktop}", "bad" if mobile < 50 else "warn" if mobile < 90 else "ok", "Google PageSpeed score. The big number and the colour are for mobile"))
        inside = rec.get("plugin_error") or rec.get("ssh_error")
        if not wp:
            out.append(("WordPress", "no data" if inside else "-", "", self.colour(alerts, "no-data") if inside else "na", inside or "Not connected"))
        else:
            update = updates_text(rec)
            out.append(("WordPress", wp.get("version") or "?", update or "up to date", self.colour(alerts, "WordPress"), update))
        fatal, errors, server = rec.get("php_fatals") or 0, rules.php_errors(rec, None) or 0, get(rec, "log", "http_5xx") or 0
        if "php_errors" not in rec and not rec.get("log"):
            out.append(("Errors", "-", "", "na", "PHP writes no error log we can read" if wp else "Needs the WordPress connection"))
        else:
            text = " · ".join(t for n, t in ((fatal, f"fatal {fatal}"), (errors > fatal, f"PHP {errors}"), (server, f"5xx {server}")) if n) or "none"
            out.append(("Errors", text, "yesterday", self.colour(alerts, "Errors and traffic"), ""))
        headers, listed, core = get(rec, "http", "sec_headers"), get(rec, "blacklist", "listed"), wp.get("core_checksums_ok")
        logins, codes = rules.logins(rec, None) or 0, {a["code"][6:] for a in alerts}
        if headers is None and get(rec, "http", "error"):
            out.append(("Security", "-", "", "na", ""))
        else:
            level = self.colour(alerts, "Security", but=("spf", "dmarc"))
            main = "files changed" if core is False or wp.get("plugins_changed") else "PHP in uploads" if "uploads-php" in codes else "blacklisted" if listed else "spam words" if "spam" in codes else f"{logins} logins" if "logins" in codes else "few headers" if headers is not None and headers < 3 else "OK"
            out.append(("Security", main, ("" if headers is None else f"headers {headers}/6") + (" · core ✓" if core else ""), level, "" if headers is None else f"{headers} of 6 recommended security headers are set"))
        mail = rec.get("mail") or {}
        if mail.get("error") or not ("spf" in mail or "dmarc" in mail):
            out.append(("Mail", "-", "", "na", mail.get("error") or "Not checked"))
        else:
            missing = [n for n, good in (("SPF", mail.get("spf", 1)), ("DMARC", mail.get("dmarc", 1))) if not good]
            out.append(("Mail", " and ".join(missing) + " missing" if missing else "OK", f"DMARC {mail['dmarc']}" if mail.get("dmarc") else "", self.colour(alerts, "spf", "dmarc"),
                        "DNS records that protect the domain against fake emails"))
        tls, domain = rec.get("tls_days"), rec.get("domain_days")
        order = ["na" if tls is None else self.colour(alerts, "tls_days"), "na" if domain is None else self.colour(alerts, "domain_days")]
        texts = [f"SSL {tls} d" if tls is not None else "SSL n/a", f"domain {domain} d" if domain is not None else "domain n/a"]
        rank, days = ("bad", "warn", "ok", "na"), (tls, domain)
        first = min((0, 1), key=lambda i: (rank.index(order[i]), 0 if days[i] is None else days[i]))        # the more urgent one goes on top
        level = order[first]
        out.append(("Renewals", texts[first], texts[1 - first], level, "Days until the SSL certificate and the domain name expire"))
        return out

    def walk(self, m):
        """The result of the link check for the page of a website, worst first."""
        if not (data := self.result(m, "links")):
            return None
        rows = [{"url": u, "why": b["why"], "pages": b["pages"], "since": f"{dt.date.fromisoformat(b['first']):%-d %b}", "sure": b["days"] >= links.DAYS} for u, b in data["bad"].items()]
        return {**links.summary(data), "when": self.local(data["full"]), "rows": sorted(rows, key=lambda r: (not r["sure"], r["url"])), "open": [{"url": u, "why": why, "page": page} for u, why, page in data["unsure"]]}

    def boxes(self, rec, pages=(), files=None):
        if not rec:
            return []
        out, wp, log, web = [], rec.get("wp") or {}, rec.get("log") or {}, rec.get("http") or {}
        yes = lambda v: "yes" if v else "no"
        unit = lambda v, u: "-" if v is None else f"{v} {u}"
        if wp:
            out.append(("WordPress", [("Version", wp.get("version")), ("PHP", wp.get("php")), ("Active plugins", wp.get("plugins_active")), ("Administrators", wp.get("admins")),
                                      ("Database", unit(wp.get("db_mb"), "MB")), ("Autoloaded options", unit(wp.get("autoload_kb"), "KB")), ("Overdue tasks", wp.get("cron_overdue")),
                                      ("Core files", "could not be checked" if wp.get("core_checksums_ok") is None else "OK" if wp["core_checksums_ok"] else f"{wp.get('core_modified')} changed, {wp.get('core_missing')} missing"),
                                      ("Sign-up open", yes(wp.get("registration_open"))), ("New users yesterday", wp.get("new_users"))]))
            has = lambda *keys: any(wp.get(k) is not None for k in keys)
            names = lambda key: ", ".join(wp.get(key) or []) or "none"
            changed, old_plugin = wp.get("plugins_changed"), rec.get("plugin") and tuple(map(int, re.findall(r"\d+", rec["plugin"])[:3])) < tuple(map(int, CONNECTOR.split(".")))
            more = [("Plugin files", f"{', '.join(changed)} changed" if changed else "OK" if wp.get("plugins_verified") else "could not be checked")] if has("plugins_changed") else []
            more += [("Plugins compared with the original", wp["plugins_verified"])] if has("plugins_verified") else []
            more += [("PHP files between the uploads", wp["uploads_php"])] if has("uploads_php") else []
            more += [("Removed from wordpress.org", names("plugins_closed")), ("No new version for 2 years", names("plugins_old"))] if has("plugins_closed", "plugins_old") else []
            more += [("Hidden from search engines", yes(wp["search_hidden"]))] if has("search_hidden") else []
            more += [("PHP errors visible to visitors", yes(wp["errors_shown"]))] if has("errors_shown") else []
            more += [("Failed / successful logins", f"{wp.get('logins_failed')} / {wp.get('logins_ok')}")] if has("logins_failed") else []
            more += [("Emails not sent yesterday", wp["mails_failed"])] if has("mails_failed") else []
            more += [("Website folder", unit(wp["folder_mb"], "MB"))] if has("folder_mb") else []
            more += [("Our plugin", f"{rec['plugin']}, new version {CONNECTOR} under Edit")] if old_plugin else []
            if more:
                out.append(("Files, plugins and logins", more))
            if wp.get("suspicious_files"):
                out.append(("Files to look at", [(name, "") for name in wp["suspicious_files"]]))
            waiting = rec.get("updates_waiting") or {}
            rows = [(f"WordPress {wp.get('core_update_version')}", f"{rec.get('core_waiting_days')} day(s), {wp.get('core_update_type')}")] if wp.get("core_updates") else []
            rows += [(i.split(":", 1)[1], f"{i.split(':', 1)[0]}, {n} day(s)") for i, n in sorted(waiting.items(), key=lambda x: (-x[1], x[0]))]
            out.append(("Updates waiting", rows or [("Everything is up to date", "")]))
        if log:
            auth = log.get("auth") or {}
            out.append(("Traffic yesterday", [("Requests", log.get("requests")), ("Data", unit(log.get("mb"), "MB")), ("4xx / 5xx", f"{log.get('http_4xx')} / {log.get('http_5xx')}"),
                                              ("Login attempts", auth.get("login_posts")), ("Successful logins", auth.get("login_ok")), ("Sign-up attempts", auth.get("register_posts")), ("Blocked sign-ups", auth.get("register_blocked")),
                                              ("Different addresses", auth.get("unique_ips"))]))
        for title, notes in (("PHP errors yesterday", False), ("Notes in the PHP error log yesterday", True)):
            if rows := [(g["msg"], f"{g['n']}×") for g in rec.get("php_error_groups") or [] if rules.is_note(g) == notes]:
                out.append((title, rows))
        speed = rec.get("psi") or {}
        out.append(("Homepage", [("Answer", web.get("error") or f"HTTP {web.get('status')}"), ("First byte", unit(web.get("ttfb_ms"), "ms")), ("Full HTML", unit(web.get("total_ms"), "ms")),
                                 ("HTML size", unit(web.get("html_kb"), "KB")), ("Server", web.get("server") or "-"), ("Cache", web.get("cache") or "-")]))
        if speed:
            rows = []
            for kind in ("mobile", "desktop"):
                s = speed.get(kind) or {}
                rows.append((kind.capitalize(), s["error"] if "error" in s else f"{s.get('score')} · LCP {s.get('lcp_ms', 0) / 1000:.1f} s · CLS {s.get('cls')} · {s.get('page_kb')} KB"))
            for label, key in (("Accessibility", "access"), ("Best practices", "practice"), ("SEO", "seo")):
                scores = [(kind, get(speed, kind, key)) for kind in ("mobile", "desktop")]
                if any(n is not None for _, n in scores):
                    rows.append((label, " · ".join(f"{kind} {'-' if n is None else n}" for kind, n in scores)))
            out.append(("PageSpeed", rows))
        mail, black = rec.get("mail") or {}, rec.get("blacklist") or {}
        rows = [("SSL expires in", unit(rec.get("tls_days"), "days")), ("Domain", rec.get("domain") or "shared host, not checked"), ("Domain expires in", unit(rec.get("domain_days"), "days"))]
        if mail and not mail.get("error"):
            rows += [("Mail server (MX)", yes(mail["mx"]))] + [("SPF", yes(mail["spf"]))] * ("spf" in mail) + [("DMARC", mail.get("dmarc") or "no")] * ("dmarc" in mail)
        rows += [("Server address", black.get("ip") or "-"), ("On a spam blacklist", ", ".join(black.get("listed") or []) or ("no" if "listed" in black else "not known"))]
        rows += [("Blacklist did not answer", ", ".join(black["unknown"]))] if black.get("unknown") else []
        out.append(("Domain and mail", rows))
        rows, found, test = [], rec.get("links"), rec.get("mail_test")
        if found:
            rows += [("Broken links", found["broken"] or "none")] + [("Failed once, looked at again tomorrow", found["once"])] * bool(found["once"]) + [("Looked at", f"{found['links']} links on {found['pages']} pages, {self.local(found['full'], '%-d %b')}")]
        if pages:
            failing = sum(p["ok"] is False for p in pages)
            rows.append(("Important pages", f"{failing} of {len(pages)} do not work" if failing else f"{len(pages)} OK" if all(p["ok"] for p in pages) else "not checked yet"))
        if files:
            rows.append(("Style and script files", f"{len(files['bad'])} of {files['files']} do not load" if files["bad"] else f"{files['files']} OK" if files["files"] else "none on this website"))
        if rec.get("form"):
            rows.append(("Contact form", rec["form"]["problem"] or "is on its page"))
        if test:
            text = {"inbox": f"arrived after {duration(test['seconds'])}", "spam": "arrived in the spam folder", "lost": "did not arrive", "not sent": f"not sent: {test['why']}"}[test["state"]]
            rows.append(("Test email", f"{text}, {self.local(test['at'], '%-d %b')}"))
        if rows:
            out.append(("Links and forms", rows))
        return [(title, [(k, "-" if v is None else v) for k, v in rows]) for title, rows in out]

    def charts(self, m, days, points, band, failed, labels, history):
        ends = [(0, f"{self.days[0]:%-d %b}"), (29, "today")]
        out = [("Response time, last 24 hours", charts.both(points, wide=(560, 120), label="Response time", xlabels=labels, band=band, fails=failed),
                "Line: 30-minute average in ms. Band: fastest to slowest. Red marks: failed checks."),
               ("Uptime per day, 30 days", charts.line([(i, pct, f"{day:%a %-d %b} · " + ("no data" if pct is None else f"{int(pct * 100) / 100:.2f}%")) for i, (day, pct, _, _) in enumerate(days)],
                                                      w=270, h=100, ymin=95, ymax=100, unit="%", label="Uptime", xlabels=ends, refs=[(99, charts.CRIT, "99%")]), "")]
        by_day = dict(history)
        records = [(d, by_day.get(d.isoformat())) for d in self.days]
        for kind in ("mobile", "desktop"):
            if any(get(r, "psi", kind, "score") is not None for _, r in records):
                out.append((f"PageSpeed {kind}, 30 days", charts.line([(i, get(r, "psi", kind, "score"), f"{d:%a %-d %b} · {kind} {get(r, 'psi', kind, 'score')}") for i, (d, r) in enumerate(records)],
                                                                     w=270, h=100, ymax=100, label=f"PageSpeed {kind}", xlabels=ends, refs=[(90, charts.WARN, "90")]), ""))
        for title, code in (("Requests per day", "requests"), ("Login attempts per day", "logins")):
            values = [rules.METRICS[code].read(r, None) for _, r in records]
            if any(v is not None for v in values):
                out.append((title, charts.bars([(v, f"{d - dt.timedelta(days=1):%a %-d %b} · {v}") if v is not None else (None, "") for (d, _), v in zip(records, values)],
                                               w=270, h=100, label=title, xlabels=ends), "Counted on the day before"))
        return [(title, Markup(svg), note) for title, svg, note in out]

    # ---------- servers, jobs, hosting accounts ----------
    def card(self, m):
        days = self.uptime(m["id"])
        paused = m["state"] != "active"
        rest = None if paused or m["status"] == "down" else maintenance.current(self.db, m, self.now)
        css, word = ("na", "Paused") if paused else ("na", "Maintenance") if rest else {"up": ("ok", "OK"), "down": ("bad", "Problem"), "pending": ("warn", "Checking"), "new": ("na", "Waiting for first report" if m["kind"] == "push" else "New")}[m["status"]]
        rows = []
        if m["kind"] == "push":
            rows += [("Last report", self.ago(m["last_check"])), ("Expected every", duration(m["interval_s"]))]
        else:
            rows += [("Address", f"{m['host']}:{m['port']}"), ("Response", f"{m['last_ms']:.0f} ms" if m["last_ms"] is not None else "-")]
        rows += [("Message", m["last_msg"])] if m["last_msg"] else []
        rows += [(k, v) for k, v in json.loads(m["details"]).items()]
        view = {"id": m["id"], "m": m, "name": m["name"], "state": css, "word": word, "rows": rows, "strip": self.strip(days), "uptime": self.percent(days), "days": days, "paused": paused, "attention": []}
        if m["status"] == "down" and not paused:
            view["attention"].append({"target": f"m{m['id']}", "code": "down", "seen": self.seen(acks.active(m, self.now).get("down")), **self.down(m)})
        return view

    def account(self, c):
        data = json.loads(c["last_data"]) if c["last_data"] else None
        alerts = self.open_alerts(f"c{c['id']}", c)
        rows = [] if not data or data.get("error") else [("Disk", f"{data.get('disk_gb')} GB" + (f" · {data['disk_pct']}%" if data.get("disk_pct") is not None else ""))] + [("Files", f"{data['files']:,}")] * ("files" in data) + [("Databases", f"{data['db_mb']} MB")] * ("db_mb" in data)
        serious = [a["text"] for a in alerts if a["css"] != "info"]
        return {"id": c["id"], "name": c["name"], "state": self.worst(alerts) if data else "na", "word": "Problem" if serious else "OK" if data else "Waiting for the first report" if c["token"] else "Not checked yet", "rows": rows + [("Message", a["text"]) for a in alerts],
                "checked": self.ago(data["checked"]) if data else "never", "attention": alerts}

    def self_card(self):
        disk, pct = disk_state(self.engine.data_dir)
        failing = self.engine.failing()
        state = "bad" if self.engine.offline or failing else disk
        return {"state": state, "word": "No internet connection" if self.engine.offline else f"Not working: {', '.join(failing)}" if failing else "Disk almost full" if disk != "ok" else "OK",
                "rows": [*self.engine.usage.rows(), ("Disk used", f"{pct:.0f}%"), ("Database", f"{self.db.size() / 1e6:.1f} MB"), ("Outside watchdog", "on" if self.db.get("watchdog_url") else "not set")]}

    def self_charts(self):
        """The server in the last 24 hours (half-hour averages) and in the last 30 days (one value per day)."""
        step, count = 1800, 48
        start = (int(self.now) // step + 1) * step - step * count
        rows = {r["b"]: r for r in self.db.all("""SELECT (ts - ?) / ? AS b, avg(cpu) AS cpu, min(cpu) AS low, max(cpu) AS high, avg(own_cpu) AS own_cpu, avg(memory) AS memory, avg(own_memory) AS own_memory
                                                  FROM usage WHERE ts >= ? GROUP BY b""", (start, step, start))}
        cpu, band, memory = [], [], []
        for i in range(count):
            r, clock = rows.get(i), self.local(start + i * step, "%H:%M")
            has_cpu, has_memory = r and r["cpu"] is not None, r and r["memory"] is not None
            cpu.append((i, r["cpu"], f"{clock} · average {r['cpu']:.0f}% · {r['low']:.0f} to {r['high']:.0f}% · SiteWatchBoard {r['own_cpu']:.1f}%") if has_cpu else (i, None, f"{clock} · no data"))
            band.append((r["low"], r["high"]) if has_cpu else (None, None))
            memory.append((i, r["memory"], f"{clock} · {r['memory']:.0f}%" + (f" · SiteWatchBoard {r['own_memory'] / 2**20:.0f} MB" if r["own_memory"] else "")) if has_memory else (i, None, f"{clock} · no data"))
        hours, ends = [(0, self.local(start, "%H:%M")), (24, self.local(start + 24 * step, "%H:%M")), (47, "now")], [(0, f"{self.days[0]:%-d %b}"), (29, "today")]
        days = {self.db.day(r["ts"]): r for r in self.db.all("SELECT ts, disk, size FROM usage WHERE ts IN (SELECT max(ts) FROM usage GROUP BY ts / 3600) ORDER BY ts")}         # the last value of each day
        seen = [(d, days.get(d.isoformat())) for d in self.days]
        out = [("CPU, last 24 hours", charts.both(cpu, wide=(560, 120), label="CPU", xlabels=hours, band=band, ymax=100, unit="%"), "Line: 30-minute average. Band: quietest to busiest 5 minutes."),
               ("Memory, last 24 hours", charts.line(memory, w=270, h=100, ymax=100, unit="%", label="Memory", xlabels=hours), ""),
               ("Disk used, 30 days", charts.line([(i, r["disk"] if r else None, f"{d:%a %-d %b} · " + (f"{r['disk']:.0f}%" if r else "no data")) for i, (d, r) in enumerate(seen)],
                                                  w=270, h=100, ymax=100, unit="%", label="Disk used", xlabels=ends, refs=[(90, charts.CRIT, "90%")]), ""),
               ("Size of the database, 30 days", charts.line([(i, r["size"] / 1e6 if r else None, f"{d:%a %-d %b} · " + (f"{r['size'] / 1e6:.1f} MB" if r else "no data")) for i, (d, r) in enumerate(seen)],
                                                             w=270, h=100, label="Size of the database", xlabels=ends), "In MB")]
        return [(title, Markup(svg), note) for title, svg, note in out]

    def self_page(self):
        """Everything about the server this runs on and about the app itself."""
        one, now, seen, engine = self.db.one, self.now, self.engine.usage.now(), self.engine
        disk = shutil.disk_usage(engine.data_dir)
        size = lambda n: f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"
        server = [r for r in engine.usage.rows() if r[0] != "SiteWatchBoard"] + [("Disk", f"{100 * disk.used / disk.total:.0f}% of {size(disk.total)}"), ("Free on the disk", size(disk.free))]
        if "load" in seen:
            server += [("Load, 1, 5 and 15 minutes", " · ".join(f"{n:.2f}" for n in seen["load"])), ("Running for", duration(seen["server_s"]))]
        app = [("Version", __version__), ("Running for", duration(now - engine.started))] + [("CPU and memory", value) for name, value in engine.usage.rows() if name == "SiteWatchBoard"] + [("Database", size(self.db.size()))]
        kinds = {r["kind"]: r["n"] for r in self.db.all("SELECT kind, count(*) AS n FROM monitors WHERE state='active' GROUP BY kind")}
        hour = one("SELECT count(*) AS n, total(NOT ok) AS bad FROM checks WHERE ts > ?", (now - 3600,))
        day = one("SELECT total(checks) AS n, total(failed) AS bad FROM hourly WHERE hour > ?", (now - 86400,))
        amount = lambda r: f"{r['n']:,.0f}" + (f" · {r['bad']:,.0f} failed" if r["bad"] else "")
        done = one("SELECT count(*) FROM daily d JOIN monitors m ON m.id = d.monitor_id WHERE d.day=? AND m.state='active' AND m.kind='site'", (self.today.isoformat(),))[0]
        checks = [("Watched now", ", ".join(f"{kinds[k]} {name}{'s' if kinds[k] != 1 else ''}" for k, name in (("site", "website"), ("push", "job"), ("port", "server port")) if k in kinds) or "nothing"),
                  ("Last check", self.ago(one("SELECT max(last_check) FROM monitors")[0])), ("Last hour", amount(hour)), ("Last 24 hours", amount(day)),
                  ("Daily check", f"at {self.db.get('daily_time')}, {done} of {kinds.get('site', 0)} done today"), ("Working on now", len(engine.running) + len(engine.running_daily) or "nothing")]
        sent = one("SELECT count(*) AS n, total(last_error != '') AS bad, max(last_ok) AS last FROM channels WHERE enabled=1")
        waiting = one("SELECT count(*) FROM outbox")[0]
        watchdog = "not set" if not self.db.get("watchdog_url") else "not called yet" if not engine.watchdog else f"{'did not answer' if engine.watchdog[1] else 'answered'} {self.ago(engine.watchdog[0])}"
        safety = [("Internet connection", "down" if engine.offline else "OK"), ("Regular work", f"not working: {', '.join(engine.failing())}" if engine.failing() else "OK"), ("Outside watchdog", watchdog), ("Notifications", f"{sent['n']} on" + (f", {sent['bad']:.0f} not working" if sent["bad"] else "") if sent["n"] else "nobody gets any"),
                  ("Last message sent", self.ago(sent["last"])), ("Messages waiting", waiting or "none")]
        if self.db.get("mailbox"):
            safety.append(("Test mailbox", self.db.get("mailbox_error") or "OK"))
        first = one("SELECT min(ts) FROM checks")[0]
        stored = [("Single checks", f"{one('SELECT count(*) FROM checks')[0]:,}" + (f" since {self.local(first, '%-d %b')}" if first else "")), ("Kept for", f"{self.db.get('keep_checks')} days"),
                  ("Averages per hour", f"{one('SELECT count(*) FROM hourly')[0]:,}"), ("Days with a health check", f"{one('SELECT count(*) FROM daily')[0]:,}"), ("Outages", f"{one('SELECT count(*) FROM outages')[0]:,}")]
        # a longer gap between two rows: the app or its server was off, so nothing was watched
        gaps = self.db.all("SELECT * FROM (SELECT lag(ts) OVER (ORDER BY ts) AS last, ts FROM usage) WHERE ts - last > 900 ORDER BY ts DESC LIMIT 20")
        since = one("SELECT min(ts) FROM usage")[0]
        return {**self.self_card(), "charts": self.self_charts(), "boxes": [("Server", server), ("SiteWatchBoard", app), ("Checks", checks), ("If something goes wrong", safety), ("Stored results", stored)],
                "since": self.local(since, "%-d %b") if since else "", "gaps": [(self.local(r["last"]), self.local(r["ts"]), duration(r["ts"] - r["last"])) for r in gaps]}

    # ---------- pages ----------
    def outages(self, days=14, monitor_id=None, limit=30):
        where, args = (" AND o.monitor_id=?", (monitor_id,)) if monitor_id else ("", ())
        rows = self.db.all(f"""SELECT o.*, m.name FROM outages o JOIN monitors m ON m.id = o.monitor_id WHERE m.state != 'archived'
                               AND (o.ended IS NULL OR o.ended >= ?){where}{self.scope} ORDER BY o.started DESC LIMIT {int(limit)}""", (self.now - days * 86400, *args))
        return [{"id": r["monitor_id"], "name": r["name"], "started": self.local(r["started"]), "lasted": duration((r["ended"] or self.now) - r["started"]),
                 "open": r["ended"] is None, "reason": r["reason"], "note": r["note"]} for r in rows]

    def page(self):
        monitors = self.db.all(f"SELECT * FROM monitors m WHERE state != 'archived'{self.scope} ORDER BY name NOT LIKE '★%', name COLLATE NOCASE")
        sites = [self.site(m, detail=False) for m in monitors if m["kind"] == "site"]
        cards = [self.card(m) for m in monitors if m["kind"] != "site"]
        admin = not self.user or self.user.admin
        accounts = [self.account(c) for c in self.db.all("SELECT * FROM connections ORDER BY name")] if admin else []
        groups, rank = [], ("bad", "warn", "ok")
        worst = lambda items: next((s for s in rank if any(i["state"] == s for i in items)), "na")      # shown on a folded group
        for g in [*self.db.all("SELECT * FROM groups ORDER BY position, id"), None]:
            members = [s for s in sites if s["m"]["group_id"] == (g["id"] if g else None)]
            if members or (g and sites and admin):
                bad, warn = sum(s["state"] == "bad" for s in members), sum(s["state"] == "warn" for s in members)
                note = " · ".join(t for t in (f"{len(members)} site{'s' if len(members) != 1 else ''}", f"{bad} with problems" if bad else "", f"{warn} with warnings" if warn else "") if t) if members else ""
                groups.append({"name": g["name"] if g else "Other websites" if groups else "Websites", "sites": members, "note": note, "key": f"g{g['id'] if g else 0}", "state": worst(members)})
        attention = []
        for anchor, items in (("site", sites), ("card", cards), ("account", accounts)):
            for item in items:
                attention += [{**a, "name": item["name"], "href": f"#{anchor}-{item['id']}"} for a in item["attention"]]
        attention.sort(key=lambda a: (a["rank"], a["name"].lower()))
        me = self.self_card() if admin else None
        live = [s for s in sites if not s["paused"]]
        states = [x["state"] for x in [*live, *cards, *accounts, *([me] if me else [])]]
        bad, warn = states.count("bad"), states.count("warn")
        total = [d for s in live for d in s["days"]]
        speeds = [s["speed"] for s in live if s["speed"] is not None]
        fast, average = [s["speed_desktop"] for s in live if s["speed_desktop"] is not None], lambda scores: f"{round(sum(scores) / len(scores))}" if scores else "-"
        now_ms = [s["current"] for s in live if s["current"] is not None]
        updates, up, fleet = sum(s["updates"] for s in live), sum(s["m"]["status"] == "up" and not s["resting"] for s in live), self.percent(total)
        resting = sum(s["resting"] for s in live)
        waiting = sum(s["m"]["status"] in ("new", "pending") and not s["resting"] for s in live)
        tiles = [("Websites up", f"{up} / {len(live)}", ", ".join(t for t in (f"{waiting} being checked" if waiting else "", f"{resting} in maintenance" if resting else "") if t) or "right now", "bad" if up + waiting + resting < len(live) else "ok" if live else "na"),
                 ("Uptime, 30 days", f"{fleet:.2f}%" if fleet is not None else "-", "all websites together", self.level(fleet)),
                 ("Response now", f"{sorted(now_ms)[len(now_ms) // 2]:.0f} ms" if now_ms else "-", "typical website", "ok" if now_ms else "na"),
                 ("Updates waiting", str(updates), "WordPress, plugins and themes", "warn" if updates else "ok"),
                 ("PageSpeed", f"{average(speeds)} / {average(fast)}" if speeds or fast else "-", f"mobile / desktop, lowest {min(speeds)}{f' / {min(fast)}' if fast else ''}" if speeds else "not measured", "na" if not speeds else "ok" if min(speeds) >= 90 else "warn")]
        failing = self.db.all("SELECT c.name, c.user_id, u.username FROM channels c JOIN users u ON u.id = c.user_id WHERE c.enabled=1 AND c.last_error != ''")
        mine = self.user.id if self.user else None
        broken = [c["name"] + ("" if c["user_id"] == mine else f" ({c['username']})") for c in failing if admin or c["user_id"] == mine]
        others = [*cards, *accounts, *([me] if me else [])]
        messages = [a for a in attention if not a.get("live") and a["css"] != "info" and not a["seen"]]
        wrong = sum(x["state"] == "bad" for x in others)
        return {"groups": groups, "cards": cards, "cards_state": worst(others), "cards_note": f"{wrong} with problems" if wrong else "all OK" if worst(others) == "ok" else "",
                "messages_state": "bad" if any(a["rank"] == 1 for a in messages) else "warn" if messages else "ok", "accounts": accounts, "me": me, "tiles": tiles, "down": [a for a in attention if a.get("live") and not a["seen"]],
                "work": maintenance.running(self.db, self.now, self.local) if admin else [], "mailbox_error": self.db.get("mailbox") and self.db.get("mailbox_error") if admin else "",
                "messages": messages, "infos": [a for a in attention if a["css"] == "info" and not a["seen"] and not a.get("live")], "seen": [a for a in attention if a["seen"]], "all_messages": attention, "outages": self.outages(),
                "state": "bad" if bad else "warn" if warn else "ok", "summary": f"{bad} with problems" + (f" · {warn} with warnings" if warn else "") if bad else f"{warn} with warnings" if warn else "Everything is OK",
                "broken_channels": broken, "no_channels": admin and not self.db.one("SELECT 1 FROM channels c JOIN users u ON u.id = c.user_id WHERE c.enabled=1 AND u.role='admin'"), "updated": self.local(self.now), "empty": not monitors and not accounts}
