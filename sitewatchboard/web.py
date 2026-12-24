"""The pages, the login and the report address."""
import datetime as dt
import hmac
import io
import ipaddress
import json
import os
import re
import secrets
import time
import zipfile
import zoneinfo

from flask import Flask, Response, abort, flash, g, redirect, render_template, request, send_file, session, url_for
from flask.sessions import SecureCookieSessionInterface
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

from . import __version__, forms, net, notify
from .board import Board
from .engine import check_port, check_site, duration

HERE = os.path.dirname(os.path.abspath(__file__))
CONNECTORS = os.environ.get("SWB_CONNECTORS") or os.path.join(os.path.dirname(HERE), "connectors")
OPEN_PAGES = {"login", "setup", "push", "healthz", "static"}
CSP = ("default-src 'none'; style-src 'self' 'unsafe-inline'; script-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")


class Sessions(SecureCookieSessionInterface):
    def get_cookie_secure(self, app):
        return request.is_secure


class Limiter:
    """Counts failures per address; in memory is enough for one process."""

    def __init__(self, most, seconds):
        self.most, self.seconds, self.seen = most, seconds, {}

    @staticmethod
    def who():
        try:
            ip = ipaddress.ip_address((request.remote_addr or "").split("%")[0])
            return str(ipaddress.ip_network(f"{ip}/64", strict=False)) if ip.version == 6 else str(ip)
        except ValueError:
            return "?"

    def blocked(self):
        now, who = time.time(), self.who()
        self.seen[who] = [t for t in self.seen.get(who, []) if now - t < self.seconds]
        if len(self.seen) > 5000:
            self.seen = {k: v for k, v in self.seen.items() if v and now - v[-1] < self.seconds}
        return len(self.seen.get(who, [])) >= self.most

    def fail(self):
        self.seen.setdefault(self.who(), []).append(time.time())

    def clear(self):
        self.seen.pop(self.who(), None)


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
    attempts, reports = Limiter(10, 900), Limiter(60, 60)
    app.setup_code = setup_code
    dummy_hash = generate_password_hash(secrets.token_hex(8))

    # ---------- every request ----------
    @app.before_request
    def gate():
        name = request.endpoint
        if name in ("static", "healthz", "push"):
            return None
        g.user = db.get("username")
        g.logged_in = bool(g.user) and session.get("epoch") == db.get("session_epoch")
        if not g.user and name != "setup":
            return redirect(url_for("setup"))
        if g.user and not g.logged_in and name not in OPEN_PAGES:
            if request.method == "POST":
                flash("Please log in again.", "bad")
            return redirect(url_for("login"))
        if request.method == "POST" and not hmac.compare_digest(str(session.get("csrf", "-")), request.form.get("csrf", "")):
            flash("The page was open for too long. Please try again.", "bad")
            return redirect(url_for(name) if name in ("login", "setup") else url_for("index"))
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
        return {"csrf": csrf, "board_name": db.get("board_name"), "logged_in": g.get("logged_in"), "version": __version__,
                "unsafe": not request.is_secure and not private, "duration": duration, "setting": db.get, "INTERVALS": forms.INTERVALS}

    @app.errorhandler(404)
    @app.errorhandler(405)
    @app.errorhandler(413)
    @app.errorhandler(500)
    def problem(error):
        text = {404: "This page does not exist.", 405: "This action is not possible here.", 413: "The file is too large."}.get(getattr(error, "code", 500), "Something went wrong. The log has the details.")
        if request.endpoint == "push":
            return {"ok": False, "msg": text}, getattr(error, "code", 500)
        return render_template("message.html", title="Problem", text=text), getattr(error, "code", 500) or 500

    def find(monitor_id, *states):
        m = db.one("SELECT * FROM monitors WHERE id=?", (monitor_id,))
        if not m or (states and m["state"] not in states):
            abort(404)
        return m

    # ---------- first start and login ----------
    def set_password(password, repeat):
        if len(password) < 10:
            raise forms.FormError("The password needs at least 10 characters.")
        if len(password) > 500:
            raise forms.FormError("The password is too long.")
        if password != repeat:
            raise forms.FormError("The two passwords are different.")
        return generate_password_hash(password)

    def zone(value):
        try:
            zoneinfo.ZoneInfo(value)
        except (ValueError, OSError, zoneinfo.ZoneInfoNotFoundError):
            raise forms.FormError("Choose a time zone from the list.") from None
        return value

    def start_session():
        session.clear()
        session.permanent = True
        session["epoch"] = db.get("session_epoch")

    @app.route("/setup", methods=["GET", "POST"])
    def setup():
        if g.user:
            return redirect(url_for("index"))
        if request.method == "POST":
            f = request.form
            try:
                if attempts.blocked():
                    raise forms.FormError("Too many wrong codes. Wait 15 minutes.")
                typed = re.sub(r"[^A-Z0-9]", "", f.get("code", "").upper())
                if not app.setup_code or not hmac.compare_digest(typed, app.setup_code.replace("-", "")):
                    attempts.fail()
                    raise forms.FormError("The setup code is wrong. It is in the log of the app: docker compose logs app")
                values = {"username": forms.text(f, "username", "User name", 60), "board_name": forms.text(f, "board_name", "Dashboard name", 60),
                          "timezone": zone(f.get("timezone", "")), "password_hash": set_password(f.get("password", ""), f.get("repeat", ""))}
                with db.write():
                    if db.get("username"):
                        abort(404)
                    db.set(**values, public_url=request.host_url.rstrip("/"))
                app.setup_code = None
                attempts.clear()
                start_session()
                flash("Your login is ready. Now choose how you want to get alerts.", "ok")
                return redirect(url_for("channel_new", first=1))
            except forms.FormError as e:
                flash(str(e), "bad")
        return render_template("setup.html", zones=sorted(zoneinfo.available_timezones()), form=request.form)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if g.logged_in:
            return redirect(url_for("index"))
        if request.method == "POST":
            if attempts.blocked():
                flash("Too many wrong logins. Wait 15 minutes.", "bad")
                return render_template("login.html"), 429
            right_name = hmac.compare_digest(request.form.get("username", "").strip().encode(), g.user.encode())
            right_password = check_password_hash(db.get("password_hash") if right_name else dummy_hash, request.form.get("password", "")[:500])
            if right_name and right_password:
                attempts.clear()
                start_session()
                return redirect(url_for("index"))
            attempts.fail()
            flash("User name or password is wrong.", "bad")
        return render_template("login.html")

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    # ---------- dashboard ----------
    @app.get("/")
    def index():
        return render_template("board.html", b=Board(db, engine).page())

    @app.get("/monitors/<int:monitor_id>")
    def monitor(monitor_id):
        m, board = find(monitor_id), Board(db, engine)
        view = board.site(m) if m["kind"] == "site" else board.card(m)
        points, band, failed, labels = board.last24(m["id"])
        chart = None
        if m["kind"] == "port":
            chart = board.charts(m, board.uptime(m["id"]), points, band, failed, labels, [])
        recent = [{"when": board.local(r["ts"], "%a %-d %b %H:%M:%S"), "ok": r["ok"], "ms": r["ms"], "msg": r["msg"]} for r in db.all("SELECT * FROM checks WHERE monitor_id=? ORDER BY ts DESC LIMIT 20", (m["id"],))]
        return render_template("monitor.html", s=view, m=m, charts=chart, recent=recent, outages=board.outages(400, m["id"], 50),
                               report=(db.get("public_url") or request.host_url.rstrip("/")) + f"/api/push/{m['token']}" if m["kind"] == "push" else None)

    # ---------- add and edit ----------
    def monitor_form(kind, old=None):
        values = dict(old) if old else {"interval_s": 300 if kind == "site" else 300, "want_speed": 1, "want_mail": 1, "source": "none", "port": 22, "every": 26, "unit": "hours"}
        if old and kind == "push":
            values["unit"] = next(u for u in ("days", "hours", "minutes") if old["interval_s"] % forms.UNITS[u] == 0 or u == "minutes")
            values["every"] = old["interval_s"] // forms.UNITS[values["unit"]]
        failed = None
        if request.method == "POST":
            f = request.form.to_dict()
            values.update({"want_speed": 0, "want_mail": 0} if kind == "site" else {}, **f)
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
                if not failed:
                    monitor_id = forms.save_monitor(db, new, old)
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
        return render_template("monitor_form.html", kind=kind, old=old, v=values, failed=failed, groups=db.all("SELECT * FROM groups ORDER BY position, id"),
                               connections=db.all("SELECT * FROM connections ORDER BY name"), has_secret=bool(old and old["secret"]))

    @app.route("/monitors/new", methods=["GET", "POST"])
    def monitor_new():
        kind = request.args.get("kind", "site")
        return monitor_form(kind) if kind in ("site", "port", "push") else abort(404)

    @app.route("/monitors/<int:monitor_id>/edit", methods=["GET", "POST"])
    def monitor_edit(monitor_id):
        m = find(monitor_id, "active", "paused")
        return monitor_form(m["kind"], m)

    @app.post("/monitors/<int:monitor_id>/<action>")
    def monitor_action(monitor_id, action):
        m = find(monitor_id)
        allowed = {"active": ("pause", "archive", "check"), "paused": ("resume", "archive"), "archived": ("restore", "delete")}[m["state"]]
        if action not in allowed:
            abort(404)
        if action == "check":
            engine.check_now(m["id"])
            flash("Checking now. The full check takes a few minutes." if m["kind"] == "site" else "Checking now.", "ok")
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
            body = request.get_json(silent=True) if request.is_json else request.form.to_dict()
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
            details = {str(k)[:40]: str(v)[:200] for k, v in list(details.items())[:12]}
        if not engine.report(token, status == "up", str(data.get("msg") or "")[:300], ms, details):
            reports.fail()
            return {"ok": False, "msg": "Unknown address"}, 404
        return {"ok": True}

    @app.get("/healthz")
    def healthz():
        return ({"ok": True}, 200) if engine.healthy() else ({"ok": False}, 503)

    # ---------- alerts ----------
    @app.get("/alerts")
    def alerts():
        board = Board(db, engine)
        rows = [{**dict(c), "last": board.ago(c["last_ok"]), "waiting": db.one("SELECT count(*) FROM outbox WHERE channel_id=?", (c["id"],))[0]} for c in db.all("SELECT * FROM channels ORDER BY id")]
        return render_template("alerts.html", channels=rows)

    def channel_form(kind, old=None):
        values = {**json.loads(old["config"]), "name": old["name"]} if old else \
            {"name": {"ntfy": "My phone", "email": "Email", "webhook": "Webhook"}.get(kind, ""), "server": "https://ntfy.sh", "topic": f"board-{secrets.token_hex(8)}", "port": 587, "security": "starttls"}
        if request.method == "POST" and kind:
            values.update(request.form.to_dict())
            try:
                name, config = forms.channel(request.form, kind, old)
                with db.write() as con:
                    if old:
                        con.execute("UPDATE channels SET name=?, config=?, last_error='' WHERE id=?", (name, json.dumps(config), old["id"]))
                    else:
                        con.execute("INSERT INTO channels (type, name, config) VALUES (?, ?, ?)", (kind, name, json.dumps(config)))
                flash("Saved. Use Send test to make sure it arrives.", "ok")
                return redirect(url_for("alerts"))
            except forms.FormError as e:
                flash(str(e), "bad")
        kept = [k for k in ("token", "password", "authorization") if old and json.loads(old["config"]).get(k)]
        for k in ("token", "password", "authorization"):
            values.pop(k, None)
        return render_template("alert_form.html", kind=kind, old=old, v=values, kept=kept, first=request.args.get("first"))

    @app.route("/alerts/new", methods=["GET", "POST"])
    def channel_new():
        kind = request.args.get("type")
        return channel_form(kind) if kind in (None, "ntfy", "email", "webhook") else abort(404)

    def find_channel(channel_id):
        return db.one("SELECT * FROM channels WHERE id=?", (channel_id,)) or abort(404)

    @app.route("/alerts/<int:channel_id>/edit", methods=["GET", "POST"])
    def channel_edit(channel_id):
        c = find_channel(channel_id)
        return channel_form(c["type"], c)

    @app.post("/alerts/<int:channel_id>/<action>")
    def channel_action(channel_id, action):
        c = find_channel(channel_id)
        if action == "test":
            message = {"event": "test", "title": f"Test from {db.get('board_name')}", "body": "Alerts work.", "priority": 3, "monitor": "", "url": "", "link": db.get("public_url") or "",
                       "time": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
            try:
                notify.SENDERS[c["type"]](json.loads(c["config"]), message)
                db.run("UPDATE channels SET last_ok=?, last_error='' WHERE id=?", (time.time(), c["id"]))
                flash("Test sent. Check that it arrived.", "ok")
            except Exception as e:
                error = notify.explain(e)
                db.run("UPDATE channels SET last_error=? WHERE id=?", (error, c["id"]))
                flash(f"The test failed: {error}", "bad")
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
        return redirect(url_for("alerts"))

    # ---------- hosting accounts ----------
    @app.get("/hosting")
    def hosting():
        board = Board(db, engine)
        used = {r[0]: r[1] for r in db.all("SELECT connection_id, count(*) FROM monitors WHERE connection_id IS NOT NULL GROUP BY 1")}
        return render_template("hosting.html", accounts=[{**board.account(c), "c": c, "used": used.get(c["id"], 0)} for c in db.all("SELECT * FROM connections ORDER BY name")])

    def connection_form(old=None):
        values = dict(old) if old else {"port": 22, "php": "php", "script": "bin/site-metrics.php"}
        if request.method == "POST":
            values.update(request.form.to_dict())
            try:
                new = forms.connection(db, request.form, old)
                with db.write() as con:
                    if old:
                        con.execute(f"UPDATE connections SET {', '.join(f'{k}=?' for k in new)}, last_day=NULL WHERE id=?", (*new.values(), old["id"]))
                    else:
                        con.execute(f"INSERT INTO connections ({', '.join(new)}) VALUES (?, ?, ?, ?, ?)", tuple(new.values()))
                engine.hold.clear()
                flash("Saved. The connection is tested in the background.", "ok")
                return redirect(url_for("hosting"))
            except forms.FormError as e:
                flash(str(e), "bad")
        return render_template("hosting_form.html", old=old, v=values, key=engine.public_key())

    @app.route("/hosting/new", methods=["GET", "POST"])
    def hosting_new():
        return connection_form()

    @app.route("/hosting/<int:connection_id>/edit", methods=["GET", "POST"])
    def hosting_edit(connection_id):
        return connection_form(db.one("SELECT * FROM connections WHERE id=?", (connection_id,)) or abort(404))

    @app.post("/hosting/<int:connection_id>/<action>")
    def hosting_action(connection_id, action):
        c = db.one("SELECT * FROM connections WHERE id=?", (connection_id,)) or abort(404)
        if action == "test":
            data = engine.ssh.account(c)
            db.run("UPDATE connections SET last_day=?, last_data=?, problems=? WHERE id=?",
                   (db.day(), json.dumps({**data, "checked": time.time()}), json.dumps([("account", data["error"])] if data.get("error") else []), c["id"]))
            flash(f"The connection failed: {data['error']}" if data.get("error") else "The connection works.", "bad" if data.get("error") else "ok")
        elif action == "delete":
            if db.one("SELECT 1 FROM monitors WHERE connection_id=?", (c["id"],)):
                flash("Websites still use this hosting account. Change them first.", "bad")
            else:
                db.run("DELETE FROM connections WHERE id=?", (c["id"],))
                flash(f"{c['name']} was removed.", "ok")
        else:
            abort(404)
        return redirect(url_for("hosting"))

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
                          "fails_to_alert": forms.number(f, "fails_to_alert", "Failed checks", 1, 20), "reminder_hours": forms.number(f, "reminder_hours", "Reminder", 0, 168)}
                if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", values["daily_time"]):
                    raise forms.FormError("The daily time must look like 06:30.")
                for key in ("public_url", "watchdog_url"):
                    if values[key]:
                        values[key] = forms.address(values[key]).rstrip("/")
                if key := forms.text(f, "psi_key", "PageSpeed key", required=False):
                    values["psi_key"] = key
                elif f.get("forget_psi"):
                    values["psi_key"] = ""
                db.set(**values)
                flash("Saved.", "ok")
                return redirect(url_for("settings"))
            except forms.FormError as e:
                flash(str(e), "bad")
        return render_template("settings.html", zones=sorted(zoneinfo.available_timezones()), form=request.form, has_psi=bool(db.get("psi_key")),
                               groups=db.all("SELECT g.*, (SELECT count(*) FROM monitors m WHERE m.group_id = g.id) AS used FROM groups g ORDER BY position, id"))

    @app.post("/settings/password")
    def password():
        try:
            if attempts.blocked():
                raise forms.FormError("Too many wrong passwords. Wait 15 minutes.")
            if not check_password_hash(db.get("password_hash"), request.form.get("current", "")[:500]):
                attempts.fail()
                raise forms.FormError("The current password is wrong.")
            db.set(password_hash=set_password(request.form.get("password", ""), request.form.get("repeat", "")), session_epoch=db.get("session_epoch") + 1)
            attempts.clear()
            start_session()
            flash("Password changed. All other devices are logged out.", "ok")
        except forms.FormError as e:
            flash(str(e), "bad")
        return redirect(url_for("settings"))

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
        return redirect(url_for("settings"))

    app.net = net
    return app
