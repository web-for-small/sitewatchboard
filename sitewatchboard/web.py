"""The pages, the login and the report address."""
import csv
import datetime as dt
import io
import ipaddress
import itertools
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import zipfile
import zoneinfo
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, Response, abort, flash, g, redirect, render_template, request, send_file, session, url_for
from flask.sessions import SecureCookieSessionInterface
from werkzeug.exceptions import NotFound
from werkzeug.middleware.proxy_fix import ProxyFix

from . import __version__, accounts, acks, charts, forms, graphs, health, history, mailbox, maintenance, net, notify, report, rules
from .board import Board
from .engine import check_port, check_site, duration

HERE = os.path.dirname(os.path.abspath(__file__))
CONNECTORS = os.environ.get("SWB_CONNECTORS") or os.path.join(os.path.dirname(HERE), "connectors")
OPEN_PAGES = {"login", "setup", "welcome"}
CSP = ("default-src 'none'; style-src 'self' 'unsafe-inline'; script-src 'self'; img-src 'self' data:; connect-src 'self'; manifest-src 'self'; "
       "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")


class Sessions(SecureCookieSessionInterface):
    def get_cookie_secure(self, app):
        return request.is_secure


class Limiter:
    """Counts attempts per address (or per given key); in memory is enough for one process.

    An attempt is counted before the password is checked and given back when it was right,
    so many requests at the same moment cannot slip through together."""

    def __init__(self, most, seconds):
        self.most, self.seconds, self.seen, self.lock = most, seconds, {}, threading.Lock()

    @staticmethod
    def who():
        try:
            ip = ipaddress.ip_address((request.remote_addr or "").split("%")[0])
            return str(ipaddress.ip_network(f"{ip}/64", strict=False)) if ip.version == 6 else str(ip)
        except ValueError:
            return "?"

    def _recent(self, key):
        now = time.time()
        if len(self.seen) > 5000:
            self.seen = {k: v for k, v in self.seen.items() if v and now - v[-1] < self.seconds}
        self.seen[key] = [t for t in self.seen.get(key, []) if now - t < self.seconds]
        return self.seen[key]

    def blocked(self, key=None):
        with self.lock:
            return len(self._recent(key or self.who())) >= self.most

    def take(self, key=None):
        with self.lock:
            recent = self._recent(key or self.who())
            if len(recent) >= self.most:
                return False
            recent.append(time.time())
            return True

    def give_back(self, key=None):
        with self.lock:
            recent = self.seen.get(key or self.who())
            if recent:
                recent.pop()


def secret_key(data_dir):
    path = os.path.join(data_dir, "session.key")
    if not os.path.exists(path):
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(secrets.token_hex(32))
    with open(path) as f:
        return f.read().strip()


def new_setup_code():
    letters = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "-".join("".join(secrets.choice(letters) for _ in range(4)) for _ in range(3))


def create_app(db, engine, setup_code=None):
    app = Flask(__name__)
    app.config.update(SECRET_KEY=secret_key(engine.data_dir), SESSION_COOKIE_NAME="sitewatchboard", SESSION_COOKIE_SAMESITE="Lax",
                      SESSION_COOKIE_HTTPONLY=True, PERMANENT_SESSION_LIFETIME=dt.timedelta(days=30), MAX_CONTENT_LENGTH=2_000_000)
    app.session_interface = Sessions()
    app.jinja_env.trim_blocks = app.jinja_env.lstrip_blocks = True
    hops = int(os.environ.get("SWB_PROXY", "0") or 0)
    if hops:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=hops, x_proto=hops, x_host=hops)
    attempts, reports, tests = Limiter(10, 900), Limiter(60, 60), Limiter(10, 900)
    app.setup_code = setup_code
    current_user, start_session = accounts.register(app, db, attempts, Limiter(10, 900))

    # ---------- every request ----------
    @app.before_request
    def gate():
        name = request.endpoint
        if name in ("static", "healthz", "push", "hosting_report"):
            return None
        g.user = None
        ready = db.one("SELECT 1 FROM users") is not None
        if not ready and name != "setup":
            return redirect(url_for("setup"))
        g.user = current_user()
        if ready and not g.user and name not in OPEN_PAGES:
            if request.method == "POST":
                flash("Please log in again.", "bad")
            return redirect(url_for("login"))
        if g.user and not g.user.admin and name not in accounts.LIMITED:
            abort(404)
        if request.method == "POST" and not (session.get("csrf") and accounts.same(session["csrf"], request.form.get("csrf", ""))):
            flash("The page was open for too long. Please try again.", "bad")
            return redirect(request.path if name in OPEN_PAGES else url_for("index"))
        if g.user and not g.user.two_step and name not in accounts.WITHOUT_TWO_STEP and db.get("require_two_step"):
            return redirect(url_for("account"))
        return None

    @app.after_request
    def headers(response):
        response.headers.setdefault("Content-Security-Policy", CSP)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.context_processor
    def common():
        def csrf():
            session.setdefault("csrf", secrets.token_urlsafe(24))
            return session["csrf"]
        local = request.host.rsplit(":", 1)[0].strip("[]")
        try:
            private = not ipaddress.ip_address(local).is_global
        except ValueError:
            private = local == "localhost" or local.endswith((".local", ".lan", ".internal", ".home.arpa"))
        return {"csrf": csrf, "board_name": db.get("board_name"), "me": g.get("user"), "version": __version__,
                "unsafe": not request.is_secure and not private, "duration": duration, "setting": db.get, "INTERVALS": forms.INTERVALS}

    @app.errorhandler(404)
    @app.errorhandler(405)
    @app.errorhandler(413)
    @app.errorhandler(500)
    def problem(error):
        text = {404: "This page does not exist.", 405: "This action is not possible here.", 413: "The file is too large."}.get(getattr(error, "code", 500), "Something went wrong. The log has the details.")
        if request.endpoint in ("push", "hosting_report"):
            return {"ok": False, "msg": text}, getattr(error, "code", 500)
        return render_template("message.html", title="Problem", text=text), getattr(error, "code", 500) or 500

    @app.errorhandler(OverflowError)
    def too_big(error):
        """A row number in the address that is too big for the database: there is no such row."""
        return problem(NotFound())

    def measures():
        """[(group, [(key, label)])] of everything that can be measured."""
        out = {}
        for key, (label, group, _) in health.MEASURES.items():
            out.setdefault(group, []).append((key, label))
        return list(out.items())

    def find(monitor_id, *states):
        m = db.one("SELECT * FROM monitors WHERE id=?", (monitor_id,))
        if not m or not g.user.sees(m) or (states and m["state"] not in states):
            abort(404)
        return m

    # ---------- first start and login ----------
    def zone(value):
        try:
            zoneinfo.ZoneInfo(value)
        except (ValueError, OSError, zoneinfo.ZoneInfoNotFoundError):
            raise forms.FormError("Choose a time zone from the list.") from None
        return value

    @app.route("/setup", methods=["GET", "POST"])
    def setup():
        if db.one("SELECT 1 FROM users"):
            return redirect(url_for("index"))
        if request.method == "POST":
            f = request.form
            try:
                if not attempts.take():
                    raise forms.FormError("Too many wrong codes. Wait 15 minutes.")
                typed = re.sub(r"[^A-Z0-9]", "", f.get("code", "").upper())
                if not app.setup_code or not accounts.same(typed, app.setup_code.replace("-", "")):
                    raise forms.FormError("The setup code is wrong. It is in the log of the app: docker compose logs app")
                attempts.give_back()
                name, password = forms.text(f, "username", "User name", 60), accounts.hashed(f.get("password", ""), f.get("repeat", ""))
                values = {"board_name": forms.text(f, "board_name", "Dashboard name", 60), "timezone": zone(f.get("timezone", ""))}
                with db.write() as con:
                    if con.execute("SELECT 1 FROM users").fetchone():
                        abort(404)
                    user_id = accounts.add_user(con, name, "admin", password)
                    db.set(**values, public_url=request.host_url.rstrip("/"))
                app.setup_code = None
                start_session(user_id)
                flash("Your login is ready. Now choose how you want to get alerts.", "ok")
                return redirect(url_for("channel_new", first=1))
            except forms.FormError as e:
                flash(str(e), "bad")
        return render_template("setup.html", zones=sorted(zoneinfo.available_timezones()), form=request.form)

    # ---------- dashboard ----------
    @app.get("/")
    def index():
        return render_template("board.html", b=Board(db, engine, g.user).page(), folded=set(request.cookies.get("folded", "").split(".")))

    @app.post("/acknowledge")
    def acknowledge():
        """Only messages this person can see at the moment can be acknowledged."""
        if not g.user.can("ack"):
            abort(404)
        page, f = Board(db, engine, g.user).page(), request.form
        if f.get("action") == "all":
            chosen = page["messages"]
        elif f.get("action") == "all-info":
            chosen = page["infos"]
        else:
            chosen = [a for a in page["all_messages"] if a["target"] == f.get("target") and a["code"] == f.get("code")]
        with db.write() as con:
            for a in chosen:
                if f.get("action") == "undo":
                    acks.remove(con, a["target"], a["code"])
                elif not a["seen"]:
                    acks.add(con, a["target"], a["code"], g.user.name, a.get("days", acks.DAYS))
        if not chosen:
            flash("This message is gone already.", "ok")
        return redirect(url_for("index") + ("#messages" if f.get("code") != "down" else ""))

    @app.get("/monitors/<int:monitor_id>")
    def monitor(monitor_id):
        m, board = find(monitor_id), Board(db, engine)
        view = board.site(m) if m["kind"] == "site" else board.card(m)
        points, band, failed, labels = board.last24(m["id"])
        chart = None
        if m["kind"] == "port":
            chart = board.charts(m, board.uptime(m["id"]), points, band, failed, labels, [])
        recent = [{"when": board.local(r["ts"], "%a %-d %b %H:%M:%S"), "ok": r["ok"], "ms": r["ms"], "msg": r["msg"]} for r in db.all("SELECT * FROM checks WHERE monitor_id=? ORDER BY ts DESC LIMIT 20", (m["id"],))]
        site = m["kind"] == "site" and m["state"] != "archived"
        more = {"walk": board.walk(m), "pages": board.pages(m), "files": board.files(m), "links_on": "links" not in health.skipped(db, m), "walking": engine.working_on(m["id"], "links"),
                "mail_on": m["mail_test"] and db.get("mailbox") and "form" not in health.skipped(db, m)} if site else {}
        return render_template("monitor.html", s=view, m=m, charts=chart, recent=recent, outages=board.outages(400, m["id"], 50), **more,
                               report=(db.get("public_url") or request.host_url.rstrip("/")) + f"/api/push/{m['token']}" if m["kind"] == "push" and g.user.admin else None)

    @app.get("/monitors/<int:monitor_id>/detail")
    def monitor_detail(monitor_id):
        """The inside of a row on the dashboard, loaded when somebody opens it."""
        m = find(monitor_id, "active", "paused")
        if m["kind"] != "site":
            abort(404)
        return render_template("detail.html", s=Board(db, engine, g.user).site(m))

    @app.get("/this-monitor")
    def this_monitor():
        return render_template("this_monitor.html", s=Board(db, engine).self_page())

    # ---------- the stored results as a table ----------
    def csv_file(rows, name):
        """Sent piece by piece, so a long table does not fill the memory."""
        def lines():
            out = io.StringIO()
            write = csv.writer(out)
            # a text that starts like a formula must not run in a spreadsheet
            safe = lambda v: "" if v is None else "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v
            for i, row in enumerate(rows):
                write.writerow([safe(v) for v in row])
                if i % 500 == 0:
                    yield out.getvalue()
                    out.seek(0)
                    out.truncate()
            yield out.getvalue()
        name = re.sub(r"[^A-Za-z0-9.-]+", "-", name).strip("-.") or "data"
        return Response(lines(), mimetype="text/csv", headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})

    def day(key):
        """A date from the address, or None."""
        try:
            return dt.date.fromisoformat(request.args.get(key, "")) if request.args.get(key) else None
        except ValueError:
            return None

    def table(monitor_id):
        m, a = find(monitor_id), request.args
        view = a.get("view", "checks")
        if view not in history.VIEWS or (view == "health" and m["kind"] != "site"):
            abort(404)

        return m, history.Table(db, m, view, day("from"), day("to"), bool(a.get("failed")))

    @app.get("/monitors/<int:monitor_id>/data")
    def data(monitor_id):
        m, t = table(monitor_id)
        size, total = 200, t.count()
        page = min(max(request.args.get("page", 1, type=int), 1), max((total - 1) // size + 1, 1))
        rows, chart = list(t.rows(size, (page - 1) * size)), None
        heads = t.heads()
        if t.view == "health":              # only the columns that have something
            used = [i for i in range(len(heads)) if i == 0 or any(r[i] is not None for r in rows)]
            heads, rows = [heads[i] for i in used], [[r[i] for i in used] for r in rows]
        elif len(rows) > 1:
            mean = 2 if t.view == "checks" else heads.index("Average (ms)")
            points = [(i, None if r[1] == "Failed" else r[mean], f"{r[0]} · " + ("-" if r[mean] is None else f"{r[mean]:.0f} ms")) for i, r in enumerate(reversed(rows))]
            band = None if t.view == "checks" else [(r[mean + 1], r[mean + 2]) for r in reversed(rows)]
            chart = charts.both(points, wide=(1100, 150), label="Response time", band=band, xlabels=[(0, rows[-1][0]), (len(rows) - 1, rows[0][0])])
        kept = {k: request.args[k] for k in ("view", "from", "to", "failed") if request.args.get(k)}
        return render_template("data.html", m=m, t=t, views={k: v for k, v in history.VIEWS.items() if k != "health" or m["kind"] == "site"}, heads=heads, rows=rows, chart=chart, total=total, page=page, pages=(total - 1) // size + 1, kept=kept)

    @app.get("/monitors/<int:monitor_id>/data.csv")
    def data_csv(monitor_id):
        m, t = table(monitor_id)

        return csv_file(itertools.chain([t.heads()], t.rows()), f"{m['name']}-{t.view}")

    # ---------- graphs of one measurement for many websites ----------
    def graph():
        a, admin = request.args, g.user.admin
        code, period, chosen = a.get("what", "logins"), a.get("period", "30"), [x for x in dict.fromkeys(a.getlist("where")) if x]
        if code not in {x for _, group in graphs.choices(admin) for x, _ in group} or period not in graphs.PERIODS:
            abort(404)
        sites = db.all(f"SELECT m.*, coalesce(g.name, 'No group') AS group_name FROM monitors m LEFT JOIN groups g ON g.id = m.group_id WHERE m.kind='site' AND m.state != 'archived'{g.user.scope()} ORDER BY g.position IS NULL, g.position, g.name, m.name COLLATE NOCASE")
        groups = {}
        for m in sites:
            groups.setdefault(m["group_id"] or 0, (m["group_name"], []))[1].append(m)
        wanted = {f"m{m['id']}": [m] for m in sites} | {f"g{key}": rows for key, (_, rows) in groups.items()}
        if any(x not in wanted for x in chosen):
            abort(404)
        picked = {m["id"] for x in chosen for m in wanted[x]}
        things = db.all("SELECT * FROM connections ORDER BY name COLLATE NOCASE") if code in graphs.ACCOUNT else [m for m in sites if not chosen or m["id"] in picked]
        ways = {k: "1" for k in ("same", "together") if a.get(k) == "1"}
        dates = [day("from"), day("to")] if period == "own" else [None, None]
        if all(dates):
            dates.sort()
        return graphs.build(db, code, things, period, dt.date.fromisoformat(db.day()), **{k: True for k in ways}, dates=tuple(dates)), groups, {"what": code, "period": period, "where": chosen, **ways, **{k: d.isoformat() for k, d in zip(("from", "to"), dates, strict=True) if d}}

    @app.get("/graphs")
    def graph_page():
        result, groups, kept = graph()
        return render_template("graphs.html", r=result, groups=groups, kept=kept, choices=graphs.choices(g.user.admin), periods=graphs.PERIODS, steps=graphs.STEPS, show=graphs.show, today=db.day())

    @app.get("/graphs.csv")
    def graph_csv():
        result, _, kept = graph()
        return csv_file(graphs.table(result), f"{result['label']}-{kept['period']}")

    # ---------- monthly reports ----------
    def wanted_month():
        """The month in the address, or the newest one. Reports need stored days."""
        found = report.months(db, g.user.scope())
        month = request.args.get("month") or (found[0] if found else db.day()[:7])
        if month not in found and (request.args.get("month") or found):
            abort(404)
        return month, found

    @app.get("/reports")
    def report_list():
        month, found = wanted_month()
        return render_template("reports.html", month=month, months=[(x, report.title(x)) for x in found], groups=report.overview(db, month, g.user.scope()), folded=set(request.cookies.get("folded", "").split(".")))

    @app.get("/monitors/<int:monitor_id>/report")
    def report_page(monitor_id):
        m, (month, found) = find(monitor_id), wanted_month()
        if m["kind"] != "site":
            abort(404)
        return render_template("report.html", m=m, r=report.build(db, m, month), months=[(x, report.title(x)) for x in found], sender=db.get("report_from") or db.get("board_name"), today=Board(db, engine).local(time.time(), "%-d %B %Y"))

    @app.post("/monitors/<int:monitor_id>/note")
    def report_note(monitor_id):
        m, month = find(monitor_id), request.form.get("month", "")
        if m["kind"] != "site" or not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
            abort(404)
        lines = [health.plain(line, 500) for line in request.form.get("note", "")[:5000].splitlines()]
        with db.write() as con:
            con.execute("DELETE FROM results WHERE monitor_id=? AND kind=?", (m["id"], f"note:{month}"))
            if any(lines):
                con.execute("INSERT INTO results (monitor_id, kind, data) VALUES (?, ?, ?)", (m["id"], f"note:{month}", json.dumps("\n".join(lines).strip())))
        flash("Saved.", "ok")
        return redirect(url_for("report_page", monitor_id=m["id"], month=month))

    # ---------- planned maintenance ----------
    @app.route("/maintenance", methods=["GET", "POST"])
    def work():
        values, tz, now = {"scope": f"m{request.args['monitor']}" if "monitor" in request.args else "", "when": "now", "minutes": "60", "repeat": ""}, db.tz(), time.time()
        if request.method == "POST":
            values.update(request.form.to_dict())
            try:
                new = forms.window(db, request.form)
                db.run(f"INSERT INTO maintenance ({', '.join(new)}) VALUES ({', '.join('?' * len(new))})", tuple(new.values()))
                flash("Saved. There are no alarms during this time.", "ok")
                return redirect(url_for("work"))
            except forms.FormError as e:
                flash(str(e), "bad")
        board, rows = Board(db, engine), []
        for w in db.all("SELECT * FROM maintenance ORDER BY starts"):
            when = maintenance.next_time(w, tz, now)
            rows.append({"w": w, "what": maintenance.scope_name(db, w), "on": bool(when and when[0] <= now), "over": not when, "length": duration(w["ends"] - w["starts"]), "starts": board.local((when or (w["starts"],))[0], "%a %-d %b %H:%M"), "ends": board.local((when or (0, w["ends"]))[1], "%a %-d %b %H:%M")})
        rows.sort(key=lambda r: (r["over"], not r["on"]))
        return render_template("maintenance.html", rows=[r for r in rows if not r["over"]], past=[r for r in rows if r["over"]][-10:][::-1], v=values, start=values.get("start") or board.local(now + 3600, "%Y-%m-%dT%H:00"), lengths=forms.LENGTHS, repeats=maintenance.REPEATS,
                               groups=db.all("SELECT id, name FROM groups ORDER BY position, id"), monitors=db.all("SELECT id, name FROM monitors WHERE state != 'archived' ORDER BY kind != 'site', name COLLATE NOCASE"))

    @app.post("/maintenance/<int:window_id>/end")
    def work_end(window_id):
        """Work that has begun ends now and stays in the list; anything else is deleted."""
        w, now = db.one("SELECT * FROM maintenance WHERE id=?", (window_id,)) or abort(404), time.time()
        if not w["repeat"] and w["starts"] < now < w["ends"]:
            db.run("UPDATE maintenance SET ends=? WHERE id=?", (now, w["id"]))
            flash("Ended. Alarms are on again.", "ok")
        else:
            db.run("DELETE FROM maintenance WHERE id=?", (w["id"],))
            flash("Deleted.", "ok")
        return redirect(url_for("work"))

    # ---------- add and edit ----------
    def try_pages(new, old):
        """What is wrong with the pages somebody typed just now, or None."""
        known = json.loads(old["pages"]) if old else []
        fresh = [p for p in json.loads(new["pages"]) if p not in known]
        with ThreadPoolExecutor(5) as pool:
            for p, (ok, _, msg) in zip(fresh, pool.map(lambda p: check_site(p["url"], p["text"]), fresh)):
                if not ok:
                    return f"{p['url']}: {msg}"
        if new["contact_page"] and (not old or new["contact_page"] != old["contact_page"]) and (problem := health.contact_form(new["contact_page"])["problem"]):
            return f"{problem}. A form that is added by JavaScript cannot be seen"
        return None

    def monitor_form(kind, old=None):
        values = dict(old) if old else {"interval_s": 300 if kind == "site" else 300, "source": "none", "port": 22, "every": 26, "unit": "hours"}
        if old and kind == "push":
            values["unit"] = next(u for u in ("days", "hours", "minutes") if old["interval_s"] % forms.UNITS[u] == 0 or u == "minutes")
            values["every"] = old["interval_s"] // forms.UNITS[values["unit"]]
        failed = None
        if request.method == "POST":
            f = request.form.to_dict()
            if not g.user.admin:        # others change these few fields; the rest stays as it is
                f = {**{k: v for k, v in dict(old).items() if v is not None}, **{k: v for k, v in f.items() if k in ("name", "keyword", "interval_s", "every", "unit", "anyway")}}
            values.update(f, mail_test=forms.on(f, "mail_test"))
            try:
                new = forms.monitor(db, f, kind, old)
                # try it before saving, so a typing mistake shows up now and not as an alert
                same = old and all(new.get(k) == old[k] for k in ("url", "host", "port", "keyword") if k in new)
                if kind != "push" and not same and "anyway" not in f:
                    ok, ms, msg = check_site(new["url"], new["keyword"]) if kind == "site" else check_port(new["host"], new["port"])
                    if not ok:
                        failed = msg
                    else:
                        flash(f"{new['name']} answered in {ms:.0f} ms.", "ok")
                if kind == "site" and not failed and "anyway" not in f:
                    failed = try_pages(new, old)
                if not failed:
                    monitor_id = forms.save_monitor(db, new, old)
                    if old and new.get("skip", "") != old["skip"]:
                        engine.refresh_alerts()
                    if not old or old["state"] == "active":
                        engine.check_now(monitor_id)
                    if old:
                        flash("Saved.", "ok")
                    elif kind == "site":
                        flash("Added. The full health check runs in the background and takes a few minutes.", "ok")
                    else:
                        flash("Added.", "ok")
                    return redirect(url_for("monitor", monitor_id=monitor_id))
            except forms.FormError as e:
                flash(str(e), "bad")
        values.pop("secret", None)
        values["pages"] = forms.page_lines(values.get("pages") or "")
        skip = forms.skipped(values) if kind == "site" else []
        return render_template("monitor_form.html", measures=measures(), skip=skip, everywhere=db.get("off"), kind=kind, old=old, v=values, failed=failed, groups=db.all("SELECT * FROM groups ORDER BY position, id"),
                               connections=db.all("SELECT * FROM connections ORDER BY name"), has_secret=bool(old and old["secret"]), mailbox=db.get("mailbox"),
                               jobs=db.all("SELECT id, name FROM monitors WHERE kind='push' AND state != 'archived' ORDER BY name COLLATE NOCASE"))

    @app.route("/monitors/new", methods=["GET", "POST"])
    def monitor_new():
        kind = request.args.get("kind", "site")
        return monitor_form(kind) if kind in ("site", "port", "push") else abort(404)

    @app.route("/monitors/<int:monitor_id>/edit", methods=["GET", "POST"])
    def monitor_edit(monitor_id):
        m = find(monitor_id, "active", "paused")
        if not g.user.can("edit"):
            abort(404)
        return monitor_form(m["kind"], m)

    @app.post("/monitors/<int:monitor_id>/<action>")
    def monitor_action(monitor_id, action):
        m = find(monitor_id)
        allowed = {"active": ("pause", "archive", "check") + (("links", "mail") if m["kind"] == "site" else ()), "paused": ("resume", "archive"), "archived": ("restore", "delete")}[m["state"]]
        if action not in allowed or not g.user.can({"resume": "pause", "links": "check"}.get(action, action)):
            abort(404)
        if action == "check":
            engine.check_now(m["id"])
            flash("Checking now. The full check takes a few minutes." if m["kind"] == "site" else "Checking now.", "ok")
        elif action in ("links", "mail"):
            engine.soon(m["id"], action)
            flash("The links are checked soon. A big website takes up to 15 minutes." if action == "links" else "The website sends its test email in a moment. The result is here when it arrived, or after an hour.", "ok")
        elif action == "delete":
            if not request.form.get("sure"):
                flash("Tick the box to confirm. Deleting removes the history for good.", "bad")
                return redirect(url_for("archive"))
            db.run("DELETE FROM monitors WHERE id=?", (m["id"],))
            flash(f"{m['name']} and its history were deleted.", "ok")
            return redirect(url_for("archive"))
        else:
            engine.set_state(m["id"], {"pause": "paused", "resume": "active", "archive": "archived", "restore": "active"}[action])
            if action in ("resume", "restore"):
                engine.check_now(m["id"])
            flash(f"{m['name']} " + {"pause": "is paused.", "resume": "is monitored again.", "archive": "is in the archive. Its history is kept.", "restore": "is back."}[action], "ok")
            if action == "archive":
                return redirect(url_for("index"))
        return redirect(url_for("monitor", monitor_id=m["id"]))

    @app.get("/archive")
    def archive():
        return render_template("archive.html", monitors=db.all("SELECT * FROM monitors WHERE state='archived' ORDER BY name COLLATE NOCASE"))

    # ---------- reports from backups and scheduled jobs ----------
    @app.route("/api/push/<token>", methods=["GET", "POST"])
    def push(token):
        if reports.blocked():
            return {"ok": False, "msg": "Too many wrong addresses"}, 429
        data = request.args.to_dict()
        if request.method == "POST":
            try:
                body = request.get_json(silent=True) if request.is_json else request.form.to_dict()
            except RecursionError:
                body = None
            if not isinstance(body, dict):
                return {"ok": False, "msg": "Send a JSON object"}, 400
            data.update(body)
        status = str(data.get("status", "up")).lower()
        if status not in ("up", "down"):
            return {"ok": False, "msg": "status must be up or down"}, 400
        try:
            ms = float(data["ping"]) if data.get("ping") not in (None, "") else None
            ms = ms if ms is None or 0 <= ms < 1e9 else None
        except (TypeError, ValueError):
            ms = None
        details = data.get("details")
        if details is not None:
            if not isinstance(details, dict):
                return {"ok": False, "msg": "details must be an object"}, 400
            details = {health.plain(str(k), 40): health.plain(str(v), 200) for k, v in list(details.items())[:12]}
        if not engine.report(token, status == "up", health.plain(str(data.get("msg") or ""), 300), ms, details):
            reports.take()
            return {"ok": False, "msg": "Unknown address"}, 404
        return {"ok": True}

    @app.get("/healthz")
    def healthz():
        return ({"ok": True}, 200) if engine.healthy() else ({"ok": False}, 503)

    # ---------- alerts: what is a problem ----------
    def find_rule(code):
        return next((r for r in rules.load(db) if r.code == code), None) or abort(404)

    def matches():
        """{code: names} of everything that has this alert at the moment."""
        out = {}
        for row in db.all("SELECT name, problems FROM monitors WHERE state='active' AND kind='site' UNION ALL SELECT name, problems FROM connections"):
            for p in json.loads(row["problems"]):
                out.setdefault(p[0], []).append(row["name"])
        for row in db.all("SELECT name, kind FROM monitors WHERE state='active' AND status='down'"):
            out.setdefault({"site": "down", "port": "down-port", "push": "down-job"}[row["kind"]], []).append(row["name"])
        return out

    @app.get("/alerts")
    def alerts():
        names = {f"g{r['id']}": f"group {r['name']}" for r in db.all("SELECT id, name FROM groups")} | {f"m{r['id']}": r["name"] for r in db.all("SELECT id, name FROM monitors")}
        found = rules.load(db)
        return render_template("alerts.html", groups=[(name, [r for r in found if r.group == name]) for name in rules.GROUPS], now=matches(), severities=rules.SEVERITIES,
                               scope=lambda r: f"only {names.get(f'g{r.group_id}' if r.group_id else f'm{r.monitor_id}')}" if r.group_id or r.monitor_id else "")

    def rule_form(old=None):
        values = {"name": old.name, "metric": old.metric, "op": old.op, "value": f"{old.limit:g}" if old.metric else "", "severity": old.severity, "enabled": old.enabled,
                  "scope": f"g{old.group_id}" if old.group_id else f"m{old.monitor_id}" if old.monitor_id else ""} if old else {"severity": "warning", "enabled": True, "op": "above"}
        if request.method == "POST":
            values = {**values, "enabled": False, **request.form.to_dict()}
            try:
                new = forms.rule(db, request.form, old)
                with db.write() as con:
                    con.execute(f"INSERT INTO rules ({', '.join(new)}) VALUES ({', '.join('?' * len(new))}) ON CONFLICT (code) DO UPDATE SET {', '.join(f'{k}=excluded.{k}' for k in new if k != 'code')}", tuple(new.values()))
                    engine.refresh_alerts()
                found = matches().get(new["code"], [])
                flash("Saved. " + ("The alert is off." if not new["enabled"] else f"At the moment it is open for {len(found)}: {', '.join(found[:5])}{' …' if len(found) > 5 else ''}" if found else "At the moment nothing has this alert."), "ok")
                return redirect(url_for("alerts"))
            except forms.FormError as e:
                flash(str(e), "bad")
        where = old.where if old else "site"
        kinds = {"site": "site", "port": "port", "job": "push"}
        return render_template("rule_form.html", old=old, v=values, severities=rules.SEVERITIES, ops=rules.OPS, metrics=rules.METRICS, topics=list(dict.fromkeys(m.group for m in rules.METRICS.values())),
                               groups=db.all("SELECT id, name FROM groups ORDER BY position, id") if where == "site" else [], where=where,
                               monitors=db.all("SELECT id, name FROM monitors WHERE kind=? AND state != 'archived' ORDER BY name COLLATE NOCASE", (kinds.get(where),)))

    @app.route("/alerts/new", methods=["GET", "POST"])
    def rule_new():
        return rule_form()

    @app.route("/alerts/<code>/edit", methods=["GET", "POST"])
    def rule_edit(code):
        return rule_form(find_rule(code))

    @app.post("/alerts/<code>/reset")
    def rule_reset(code):
        """Back to the built-in values. An alert somebody made is deleted."""
        old = find_rule(code)
        with db.write() as con:
            con.execute("DELETE FROM rules WHERE code=?", (code,))
            engine.refresh_alerts()
        flash(f"{old.name} was deleted." if old.own else f"{old.name} is back to normal.", "ok")
        return redirect(url_for("alerts"))

    # ---------- notifications: who hears about it, and how ----------
    def visible_rules():
        """The alerts this person can choose from. Alerts for other people's websites stay unknown."""
        def ok(r):
            if g.user.admin or not (r.own or r.where == "account"):
                return True
            if r.where == "account":
                return False
            return db.one(f"SELECT 1 FROM monitors m WHERE state != 'archived' AND id = coalesce(?, id) AND (? IS NULL OR group_id = ?){g.user.scope()}", (r.monitor_id, r.group_id, r.group_id)) is not None
        return [r for r in rules.load(db) if r.enabled and ok(r)]

    @app.get("/notifications")
    def notifications():
        board, rows = Board(db, engine, g.user), []
        for c in db.all("SELECT * FROM channels WHERE user_id=? ORDER BY id", (g.user.id,)):
            picks = list(json.loads(c["picks"]).values())
            gets = ", ".join([rules.SEVERITIES[s].lower() for s in json.loads(c["severities"])] + [f"{picks.count(p)} {p}" for p in ("always", "never") if p in picks])
            rows.append({**dict(c), "last": board.ago(c["last_ok"]), "gets": gets, "waiting": db.one("SELECT count(*) FROM outbox WHERE channel_id=?", (c["id"],))[0]})
        return render_template("notifications.html", channels=rows)

    def channel_form(kind, old=None):
        values = {**json.loads(old["config"]), "name": old["name"]} if old else \
            {"name": {"ntfy": "My phone", "email": "Email", "webhook": "Webhook"}.get(kind, ""), "server": "https://ntfy.sh", "topic": f"board-{secrets.token_hex(8)}", "port": 587, "security": "starttls"}
        rule_list = visible_rules()
        severities, picks = (json.loads(old["severities"]), json.loads(old["picks"])) if old else (["critical", "warning"], {})
        if request.method == "POST" and kind:
            values.update(request.form.to_dict())
            try:
                severities, picks = [s for s in rules.SEVERITIES if f"severity-{s}" in request.form], {k[5:]: v for k, v in request.form.items() if k.startswith("pick-")}
                name, config = forms.channel(request.form, kind, old)
                severities, picks = forms.choices(request.form, rule_list)
                with db.write() as con:
                    if old:
                        con.execute("UPDATE channels SET name=?, config=?, severities=?, picks=?, last_error='' WHERE id=?", (name, json.dumps(config), json.dumps(severities), json.dumps(picks), old["id"]))
                    elif con.execute("SELECT count(*) FROM channels WHERE user_id=?", (g.user.id,)).fetchone()[0] >= 10:
                        raise forms.FormError("You have 10 already. Delete one first.")
                    else:
                        con.execute("INSERT INTO channels (type, name, config, severities, picks, user_id) VALUES (?, ?, ?, ?, ?, ?)", (kind, name, json.dumps(config), json.dumps(severities), json.dumps(picks), g.user.id))
                flash("Saved. Use Send test to make sure it arrives.", "ok")
                return redirect(url_for("notifications"))
            except forms.FormError as e:
                flash(str(e), "bad")
        kept = [k for k in ("token", "password", "authorization") if old and json.loads(old["config"]).get(k)]
        for k in ("token", "password", "authorization"):
            values.pop(k, None)
        return render_template("alert_form.html", kind=kind, old=old, v=values, kept=kept, first=request.args.get("first"),
                               severities=rules.SEVERITIES, chosen=severities, picks=picks, topics=[(name, [r for r in rule_list if r.group == name]) for name in rules.GROUPS])

    @app.route("/notifications/new", methods=["GET", "POST"])
    def channel_new():
        kind = request.args.get("type")
        return channel_form(kind) if kind in (None, "ntfy", "email", "webhook") else abort(404)

    def find_channel(channel_id):
        return db.one("SELECT * FROM channels WHERE id=? AND user_id=?", (channel_id, g.user.id)) or abort(404)

    @app.route("/notifications/<int:channel_id>/edit", methods=["GET", "POST"])
    def channel_edit(channel_id):
        c = find_channel(channel_id)
        return channel_form(c["type"], c)

    testing, testing_lock = set(), threading.Lock()

    def start_test(user_id):
        """A test keeps one of the few threads for pages busy, so there is one per person and never more than three."""
        with testing_lock:
            if user_id in testing or len(testing) >= 3:
                return False
            testing.add(user_id)
            return True

    @app.post("/notifications/<int:channel_id>/<action>")
    def channel_action(channel_id, action):
        c = find_channel(channel_id)
        if action == "test" and not start_test(g.user.id):
            flash("Another test is still running. Try again in a moment.", "bad")
        elif action == "test" and not tests.take(f"test{g.user.id}"):
            testing.discard(g.user.id)
            flash("That were many tests. Wait 15 minutes.", "bad")
        elif action == "test":
            message = {"event": "test", "severity": "info", "title": f"Test from {db.get('board_name')}", "body": "Alerts work.", "priority": 3, "monitor": "", "url": "", "link": db.get("public_url") or "",
                       "time": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
            try:
                notify.send(c, message, g.user.admin, notify.TEST_LIMIT)
                db.run("UPDATE channels SET last_ok=?, last_error='' WHERE id=?", (time.time(), c["id"]))
                flash("Test sent. Check that it arrived.", "ok")
            except Exception as e:
                error = notify.explain(e)
                db.run("UPDATE channels SET last_error=? WHERE id=?", (error, c["id"]))
                flash(f"The test failed: {error}", "bad")
            finally:
                testing.discard(g.user.id)
        elif action == "toggle":
            with db.write() as con:
                con.execute("UPDATE channels SET enabled = NOT enabled, last_error='' WHERE id=?", (c["id"],))
                con.execute("DELETE FROM outbox WHERE channel_id=?", (c["id"],))     # nobody wants old alerts later
            flash(f"{c['name']} is {'off' if c['enabled'] else 'on'}.", "ok")
        elif action == "delete":
            db.run("DELETE FROM channels WHERE id=?", (c["id"],))
            flash(f"{c['name']} was deleted.", "ok")
        else:
            abort(404)
        return redirect(url_for("notifications"))

    # ---------- hosting accounts ----------
    @app.get("/hosting")
    def hosting():
        board = Board(db, engine)
        used = {r[0]: r[1] for r in db.all("SELECT connection_id, count(*) FROM monitors WHERE connection_id IS NOT NULL GROUP BY 1")}
        return render_template("hosting.html", accounts=[{**board.account(c), "c": c, "used": used.get(c["id"], 0)} for c in db.all("SELECT * FROM connections ORDER BY name")])

    def connection_form(old=None):
        values = dict(old) if old else {}
        if request.method == "POST":
            values.update(request.form.to_dict())
            try:
                new = forms.connection(db, request.form if old else {"name": request.form.get("name")}, old)
                with db.write() as con:
                    if old:
                        con.execute(f"UPDATE connections SET {', '.join(f'{k}=?' for k in new)}, last_day=NULL WHERE id=?", (*new.values(), old["id"]))
                    else:
                        added = con.execute(f"INSERT INTO connections ({', '.join(new)}) VALUES ({', '.join('?' * len(new))})", tuple(new.values())).lastrowid
                engine.hold.clear()
                flash("Saved." if old else "Saved. Now follow the steps on this page.", "ok")
                return redirect(url_for("hosting") if old else url_for("hosting_edit", connection_id=added))
            except forms.FormError as e:
                flash(str(e), "bad")
        return render_template("hosting_form.html", old=old, v=values, key=engine.public_key() if old and not old["token"] else "")

    @app.route("/hosting/new", methods=["GET", "POST"])
    def hosting_new():
        return connection_form()

    @app.route("/hosting/<int:connection_id>/edit", methods=["GET", "POST"])
    def hosting_edit(connection_id):
        return connection_form(db.one("SELECT * FROM connections WHERE id=?", (connection_id,)) or abort(404))

    @app.post("/hosting/<int:connection_id>/<action>")
    def hosting_action(connection_id, action):
        c = db.one("SELECT * FROM connections WHERE id=?", (connection_id,)) or abort(404)
        if action == "test" and not c["token"]:
            data = engine.run_account(c["id"], tell=False) or abort(404)
            flash(f"The connection failed: {data['error']}" if data.get("error") else "The connection works.", "bad" if data.get("error") else "ok")
        elif action in ("renew", "switch"):
            db.run("UPDATE connections SET token=?, target='', report=NULL WHERE id=?", (secrets.token_urlsafe(24), c["id"]))
            flash("Download the script and put it on the hosting account. The old way does not work any more.", "ok")
            return redirect(url_for("hosting_edit", connection_id=c["id"]))
        elif action == "delete":
            if db.one("SELECT 1 FROM monitors WHERE connection_id=?", (c["id"],)):
                flash("Websites still use this hosting account. Change them first.", "bad")
            else:
                db.run("DELETE FROM connections WHERE id=?", (c["id"],))
                flash(f"{c['name']} was removed.", "ok")
        else:
            abort(404)
        return redirect(url_for("hosting"))

    @app.get("/hosting/<int:connection_id>/sitewatchboard-report.php")
    def hosting_script(connection_id):
        """The script with the private address of this account inside."""
        c = db.one("SELECT * FROM connections WHERE id=? AND token IS NOT NULL", (connection_id,)) or abort(404)
        with open(os.path.join(CONNECTORS, "site-metrics.php"), encoding="utf-8") as f:
            text = f.read()
        base = db.get("public_url") or request.host_url.rstrip("/")
        text = text.replace("const SEND_TO = '';", "const SEND_TO = '" + re.sub(r"[^A-Za-z0-9:/._\[\]-]", "", base) + f"/api/hosting/{c['token']}';", 1)
        return send_file(io.BytesIO(text.encode()), as_attachment=True, download_name="sitewatchboard-report.php", mimetype="application/octet-stream")

    @app.post("/api/hosting/<token>")
    def hosting_report(token):
        if reports.blocked():
            return {"ok": False, "msg": "Too many wrong addresses"}, 429
        if not db.one("SELECT 1 FROM connections WHERE token=?", (token,)):
            reports.take()
            return {"ok": False, "msg": "Unknown address"}, 404
        try:
            data = request.get_json(silent=True)
        except RecursionError:
            data = None
        if not isinstance(data, dict) or data.get("schema") != 1:
            return {"ok": False, "msg": "This is not a report of the SiteWatchBoard script"}, 400
        report = health.read_report(data)
        count = engine.hosting_report(token, report)
        return {"ok": True, "msg": f"Report received: {len(report['sites'])} websites, {count} of them are monitored"}

    @app.get("/download/<name>")
    def download(name):
        if name == "site-metrics.php":
            return send_file(os.path.join(CONNECTORS, name), as_attachment=True, mimetype="application/octet-stream")
        if name != "sitewatchboard-connector.zip":
            abort(404)
        out, folder = io.BytesIO(), os.path.join(CONNECTORS, "sitewatchboard-connector")
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for item in sorted(os.listdir(folder)):
                if not item.startswith("."):
                    z.write(os.path.join(folder, item), f"sitewatchboard-connector/{item}")
        out.seek(0)
        return send_file(out, as_attachment=True, download_name=name, mimetype="application/zip")

    # ---------- settings ----------
    @app.route("/settings", methods=["GET", "POST"])
    def settings():
        if request.method == "POST":
            f = request.form
            try:
                values = {"board_name": forms.text(f, "board_name", "Dashboard name", 60), "timezone": zone(f.get("timezone", "")), "daily_time": f.get("daily_time", ""),
                          "public_url": forms.text(f, "public_url", "Public address", required=False).rstrip("/"), "watchdog_url": forms.text(f, "watchdog_url", "Watchdog address", 500, required=False),
                          "fails_to_alert": forms.number(f, "fails_to_alert", "Failed checks", 1, 20), "reminder_hours": forms.number(f, "reminder_hours", "Reminder", 0, 168),
                          "report_from": forms.text(f, "report_from", "Name on reports", 100, required=False)}
                if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", values["daily_time"]):
                    raise forms.FormError("The daily time must look like 06:30.")
                for key in ("public_url", "watchdog_url"):
                    if values[key]:
                        values[key] = forms.address(values[key]).rstrip("/")
                if key := forms.text(f, "psi_key", "PageSpeed key", required=False):
                    values["psi_key"] = key
                elif f.get("forget_psi"):
                    values["psi_key"] = ""
                values["require_two_step"] = forms.on(f, "require_two_step")
                if "keep_checks" in f:
                    values.update(forms.keep(f))
                db.set(**values)
                flash("Saved.", "ok")
                return redirect(url_for("settings"))
            except forms.FormError as e:
                flash(str(e), "bad")
        return render_template("settings.html", zones=sorted(zoneinfo.available_timezones()), form=request.form, has_psi=bool(db.get("psi_key")), size=os.path.getsize(db.path) / 1e6, stored=db.one("SELECT count(*) FROM checks")[0],
                               groups=db.all("SELECT g.*, (SELECT count(*) FROM monitors m WHERE m.group_id = g.id) AS used FROM groups g ORDER BY position, id"))

    @app.route("/settings/measurements", methods=["GET", "POST"])
    def measurements():
        if request.method == "POST":
            db.set(off=forms.skipped({**request.form.to_dict(), "measures": "1"}))
            engine.refresh_alerts()
            flash("Saved.", "ok")
            return redirect(url_for("measurements"))
        return render_template("measurements.html", measures=measures(), off=db.get("off"))

    @app.route("/settings/mailbox", methods=["GET", "POST"])
    def test_mailbox():
        old = db.get("mailbox")
        values = {"port": 993, **old}
        if request.method == "POST" and request.form.get("action") == "remove":
            db.set(mailbox={}, mailbox_error="")
            flash("Removed. No test emails are sent any more.", "ok")
            return redirect(url_for("test_mailbox"))
        if request.method == "POST":
            values.update(request.form.to_dict())
            try:
                new = forms.mailbox(request.form, old)
                try:
                    mailbox.look(new)
                except net.NetError as e:
                    raise forms.FormError(f"The mailbox does not open. {e}") from None
                db.set(mailbox=new, mailbox_error="")
                flash("Saved. The mailbox opens.", "ok")
                return redirect(url_for("test_mailbox"))
            except forms.FormError as e:
                flash(str(e), "bad")
        values.pop("password", None)
        users = db.all("SELECT id, name FROM monitors WHERE mail_test=1 AND state='active' ORDER BY name COLLATE NOCASE")
        return render_template("mailbox.html", v=values, stored=bool(old), error=db.get("mailbox_error"), users=users)

    @app.post("/settings/groups")
    def groups():
        f, action = request.form, request.form.get("action")
        try:
            if action == "add":
                forms.add_group(db, f.get("name"))
                flash("Group added.", "ok")
                return redirect(url_for("settings") + "#groups")
            row = db.one("SELECT * FROM groups WHERE id=?", (f.get("id"),)) or abort(404)
            if action == "rename":
                name = forms.text(f, "name", "Group name", 60)
                if db.one("SELECT 1 FROM groups WHERE name=? AND id != ?", (name, row["id"])):
                    raise forms.FormError("There is already a group with this name.")
                db.run("UPDATE groups SET name=? WHERE id=?", (name, row["id"]))
                flash("Group renamed.", "ok")
            elif action in ("up", "down"):
                with db.write() as con:
                    order = [r["id"] for r in con.execute("SELECT id FROM groups ORDER BY position, id")]
                    at = order.index(row["id"])
                    to = at + (-1 if action == "up" else 1)
                    if 0 <= to < len(order):
                        order[at], order[to] = order[to], order[at]
                    for position, group_id in enumerate(order, 1):
                        con.execute("UPDATE groups SET position=? WHERE id=?", (position, group_id))
            elif action == "delete":
                if db.one("SELECT 1 FROM rules WHERE group_id=?", (row["id"],)):
                    raise forms.FormError("An alert is only for this group. Change that alert first.")
                with db.write() as con:
                    con.execute("UPDATE monitors SET group_id=NULL WHERE group_id=?", (row["id"],))
                    con.execute("DELETE FROM groups WHERE id=?", (row["id"],))
                flash("Group deleted. Its websites are now under Other websites.", "ok")
            else:
                abort(404)
        except forms.FormError as e:
            flash(str(e), "bad")
        return redirect(url_for("settings") + "#groups")

    @app.post("/settings/export")
    def export():
        data = forms.export(db, bool(request.form.get("secrets")))
        return Response(json.dumps(data, indent=2, ensure_ascii=False), mimetype="application/json", headers={"Content-Disposition": f"attachment; filename=sitewatchboard-{db.day()}.json"})

    @app.post("/settings/import")
    def import_():
        try:
            file = request.files.get("file")
            try:
                data = json.loads(file.read()) if file else None
            except (ValueError, RecursionError):
                data = None
            added, skipped, notes = forms.restore(db, data)
            flash(f"{added} added, {skipped} already here.", "ok")
            for note in notes[:20]:
                flash(note, "warn")
        except forms.FormError as e:
            flash(str(e), "bad")
        except (ValueError, TypeError, KeyError, AttributeError, sqlite3.InterfaceError, sqlite3.ProgrammingError):     # a value of the wrong kind
            flash("The file is damaged. Nothing was imported.", "bad")
        return redirect(url_for("settings"))

    app.net = net
    return app
