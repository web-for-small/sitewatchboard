"""People: logins, two-step login, invitations, and who may see and do what."""
import base64
import hashlib
import hmac
import json
import re
import secrets
import struct
import time

from flask import abort, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from . import forms

ACTIONS = {"check": "Check now", "ack": "Acknowledge alarms and notices, which also stops their reminders", "pause": "Pause and resume",
           "edit": "Change the name, the check interval and the text that must be on the page"}
# Pages a person without administrator rights can open. Everything else is refused, also pages added later.
LIMITED = {"index", "monitor", "monitor_detail", "data", "data_csv", "graph_page", "graph_csv", "monitor_edit", "monitor_action", "acknowledge", "report_list", "report_page", "notifications", "channel_new", "channel_edit", "channel_action", "account", "password", "two_step", "logout", "login", "setup", "welcome"}
WITHOUT_TWO_STEP = {"account", "password", "two_step", "logout"}
LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
SESSION_DAYS, INVITE_DAYS = 30, 7


class User:
    def __init__(self, db, row):
        self.db, self.row = db, row
        self.id, self.name, self.admin = row["id"], row["username"], row["role"] == "admin"
        self.everything = self.admin or bool(row["all_monitors"])
        self.actions, self.two_step = set(json.loads(row["actions"])), bool(row["totp_secret"])

    def can(self, action):
        return self.admin or action in self.actions

    def scope(self, column="m.id"):
        """A piece of SQL that leaves only what this person may see."""
        return "" if self.everything else f" AND {column} IN (SELECT monitor_id FROM user_monitors WHERE user_id={int(self.id)})"

    def sees(self, m):
        return self.admin or (m["state"] != "archived" and (self.everything or self.db.one("SELECT 1 FROM user_monitors WHERE user_id=? AND monitor_id=?", (self.id, m["id"])) is not None))


# ---------- passwords and codes ----------
def hashed(password, repeat):
    if len(password) < 10:
        raise forms.FormError("The password needs at least 10 characters.")
    if len(password) > 500:
        raise forms.FormError("The password is too long.")
    if password != repeat:
        raise forms.FormError("The two passwords are different.")
    return generate_password_hash(password)


def new_stamp():
    """Every session carries the stamp of its user. A new stamp logs out all devices."""
    return secrets.token_hex(8)


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def same(a, b):
    """Compare two secrets without telling by the time how much of them is right. Any characters are allowed."""
    return hmac.compare_digest(str(a).encode("utf-8", "replace"), str(b).encode("utf-8", "replace"))


def totp(secret, step):
    """RFC 6238: the six digits an authenticator app shows during one 30-second step."""
    mac = hmac.new(base64.b32decode(secret), struct.pack(">Q", step), "sha1").digest()
    at = mac[-1] & 15
    return f"{(int.from_bytes(mac[at:at + 4], 'big') & 0x7fffffff) % 1000000:06d}"


def matching_step(secret, typed, after=0, now=None):
    """The step a code belongs to, allowing for a clock that is 30 seconds off. A used step does not count again."""
    current = int((time.time() if now is None else now) // 30)
    return next((s for s in (current, current - 1, current + 1) if s > after and same(totp(secret, s), typed)), None)


def second_step(db, user_id, typed):
    """Check an authenticator code or a recovery code and use it up."""
    typed = re.sub(r"[^A-Z0-9]", "", typed.upper()[:40])
    with db.write() as con:
        row = con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not row or not row["totp_secret"]:
            return False
        if re.fullmatch(r"[0-9]{6}", typed):
            step = matching_step(row["totp_secret"], typed, row["totp_step"])
            if step:
                con.execute("UPDATE users SET totp_step=? WHERE id=?", (step, user_id))
            return bool(step)
        codes = json.loads(row["recovery"])
        if digest(typed) not in codes:
            return False
        codes.remove(digest(typed))
        con.execute("UPDATE users SET recovery=? WHERE id=?", (json.dumps(codes), user_id))
        return True


def qr(name, board, secret):
    from urllib.parse import quote

    import segno
    from markupsafe import Markup
    label = quote(f"{board}:{name}", safe="")
    return Markup(segno.make(f"otpauth://totp/{label}?secret={secret}&issuer={quote(board, safe='')}", error="m").svg_inline(scale=5, border=3, light="#fff"))


def add_user(con, name, role="user", password_hash=""):
    if con.execute("SELECT 1 FROM users WHERE username=?", (name,)).fetchone():
        raise forms.FormError("There is already a user with this name.")
    return con.execute("INSERT INTO users (username, password_hash, role, stamp, created) VALUES (?, ?, ?, ?, ?)", (name, password_hash, role, new_stamp(), time.time())).lastrowid


# ---------- pages ----------
def register(app, db, attempts, codes):
    nobody = generate_password_hash(secrets.token_hex(8))

    def by_id(user_id):
        return db.one("SELECT * FROM users WHERE id=?", (user_id,))

    def start_session(user_id):
        session.clear()
        session.permanent = True
        session.update(user=user_id, stamp=by_id(user_id)["stamp"], at=int(time.time()), id=secrets.token_hex(8))
        db.run("UPDATE users SET last_login=? WHERE id=?", (time.time(), user_id))

    def session_id():
        return digest(" ".join(str(session.get(key, "")) for key in ("user", "stamp", "at", "id")))      # logins from before 1.8.2 have no id

    def current():
        """The logged-in person, read fresh from the database on every request."""
        row = by_id(session.get("user")) if session.get("user") else None
        if row and same(row["stamp"], session.get("stamp", "")) and 0 <= time.time() - session.get("at", 0) < SESSION_DAYS * 86400 \
                and not db.one("SELECT 1 FROM ended_sessions WHERE id=?", (session_id(),)):
            return User(db, row)
        return None

    def invite(user_id):
        token = secrets.token_urlsafe(24)
        db.run("UPDATE users SET invite=?, invite_until=? WHERE id=?", (digest(token), time.time() + INVITE_DAYS * 86400, user_id))
        return (db.get("public_url") or request.host_url.rstrip("/")) + url_for("welcome", token=token)

    def confirm_password():
        if not attempts.take():
            raise forms.FormError("Too many wrong passwords. Wait 15 minutes.")
        if not check_password_hash(g.user.row["password_hash"], request.form.get("current", "")[:500]):
            raise forms.FormError("The current password is wrong.")
        attempts.give_back()

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if g.user:
            return redirect(url_for("index"))
        waiting = session.get("half") if 0 <= time.time() - session.get("half_at", 0) < 300 else None
        row = by_id(waiting) if waiting else None
        if row and (row["stamp"] != session.get("half_stamp") or not row["totp_secret"]):
            row = None
        if request.method == "GET" and request.args.get("again"):
            row = None
        if request.method == "POST" and "code" in request.form:
            if not row:
                flash("That took too long. Please log in again.", "bad")
                return redirect(url_for("login", again=1))
            # the second limit is per person, so many addresses together cannot guess the code either
            if not attempts.take() or not codes.take(row["id"]):
                flash("Too many wrong codes. Wait 15 minutes.", "bad")
                return render_template("login.html", step=2), 429
            if second_step(db, row["id"], request.form["code"]):
                attempts.give_back()
                codes.give_back(row["id"])
                start_session(row["id"])
                left = len(json.loads(by_id(row["id"])["recovery"]))
                if left < 3:
                    flash(f"Only {left} recovery codes are left. Make new ones under My login.", "warn")
                return redirect(url_for("index"))
            flash("The code is wrong or was used already. Wait for the next one.", "bad")
        elif request.method == "POST":
            if not attempts.take():
                flash("Too many wrong logins. Wait 15 minutes.", "bad")
                return render_template("login.html", step=1), 429
            row = db.one("SELECT * FROM users WHERE username=?", (request.form.get("username", "").strip()[:60],))
            if check_password_hash(row["password_hash"] if row and row["password_hash"] else nobody, request.form.get("password", "")[:500]) and row and row["password_hash"]:
                attempts.give_back()
                if not row["totp_secret"]:
                    start_session(row["id"])
                    return redirect(url_for("index"))
                session.update(half=row["id"], half_at=int(time.time()), half_stamp=row["stamp"])
                return redirect(url_for("login"))
            row = None
            flash("User name or password is wrong.", "bad")
        return render_template("login.html", step=2 if row else 1)

    @app.post("/logout")
    def logout():
        """The cookie alone would stay valid, so the session is also written down as ended."""
        with db.write() as con:
            con.execute("DELETE FROM ended_sessions WHERE until < ?", (time.time(),))
            con.execute("INSERT OR IGNORE INTO ended_sessions VALUES (?, ?)", (session_id(), time.time() + SESSION_DAYS * 86400))
        session.clear()
        return redirect(url_for("login"))

    @app.route("/welcome/<token>", methods=["GET", "POST"])
    def welcome(token):
        """An invitation, or a link for a new password. It works once."""
        row = db.one("SELECT * FROM users WHERE invite=? AND invite_until > ?", (digest(token), time.time())) if not attempts.blocked() else None
        if not row:
            attempts.take()
            return render_template("message.html", title="This link does not work", text="It was used already or is too old. Ask for a new one."), 404
        if request.method == "POST":
            try:
                new = hashed(request.form.get("password", ""), request.form.get("repeat", ""))
                if not db.run("UPDATE users SET password_hash=?, stamp=?, invite='', invite_until=0 WHERE id=? AND invite=?", (new, new_stamp(), row["id"], digest(token))).rowcount:
                    abort(404)
                session.clear()
                if row["totp_secret"]:
                    flash("Your password is saved. Please log in.", "ok")
                    return redirect(url_for("login"))
                start_session(row["id"])
                flash("Your login is ready.", "ok")
                return redirect(url_for("index"))
            except forms.FormError as e:
                flash(str(e), "bad")
        return render_template("welcome.html", name=row["username"])

    # ---------- my own login ----------
    @app.get("/account")
    def account():
        return render_template("account.html", left=len(json.loads(g.user.row["recovery"])), must=db.get("require_two_step") and not g.user.two_step)

    @app.post("/account/password")
    def password():
        try:
            confirm_password()
            db.run("UPDATE users SET password_hash=?, stamp=?, invite='', invite_until=0 WHERE id=?", (hashed(request.form.get("password", ""), request.form.get("repeat", "")), new_stamp(), g.user.id))
            start_session(g.user.id)
            flash("Password changed. All other devices are logged out.", "ok")
        except forms.FormError as e:
            flash(str(e), "bad")
        return redirect(url_for("account"))

    def give_codes(secret=None):
        fresh = ["".join(secrets.choice(LETTERS) for _ in range(10)) for _ in range(8)]
        with db.write() as con:
            con.execute("UPDATE users SET recovery=? WHERE id=?", (json.dumps([digest(c) for c in fresh]), g.user.id))
            if secret:
                con.execute("UPDATE users SET totp_secret=?, totp_step=?, stamp=? WHERE id=?", (*secret, new_stamp(), g.user.id))
        if secret:
            start_session(g.user.id)
        return render_template("two_step.html", codes=[f"{c[:5]}-{c[5:]}" for c in fresh])

    @app.post("/account/two-step")
    def two_step():
        action, secret = request.form.get("action"), session.get("new_secret")
        try:
            if action == "confirm" and secret and not g.user.two_step:
                step = matching_step(secret, re.sub(r"[^0-9]", "", request.form.get("code", ""))[:6])
                if step:
                    return give_codes((secret, step))
                flash("The code is wrong. Check that the clock of your phone is right and try the next code.", "bad")
            elif action == "start" and not g.user.two_step:
                confirm_password()
                secret = session["new_secret"] = base64.b32encode(secrets.token_bytes(20)).decode()
            elif action == "codes" and g.user.two_step:
                confirm_password()
                return give_codes()
            elif action == "off" and g.user.two_step:
                confirm_password()
                db.run("UPDATE users SET totp_secret='', totp_step=0, recovery='[]' WHERE id=?", (g.user.id,))
                flash("Two-step login is off.", "ok")
                return redirect(url_for("account"))
            else:
                return redirect(url_for("account"))
        except forms.FormError as e:
            flash(str(e), "bad")
            return redirect(url_for("account"))
        return render_template("two_step.html", secret=secret, qr=qr(g.user.name, db.get("board_name"), secret))

    # ---------- administrators manage people ----------
    def find_user(user_id):
        return by_id(user_id) or abort(404)

    def user_form(old=None):
        values = {"username": "", "role": "user", "all_monitors": 0}
        picked, actions = set(), set()
        if old:
            values, actions = dict(old), set(json.loads(old["actions"]))
            picked = {r[0] for r in db.all("SELECT monitor_id FROM user_monitors WHERE user_id=?", (old["id"],))}
        if request.method == "POST":
            f = request.form
            picked, actions = {forms.whole(i) for i in f.getlist("monitor")} - {None}, {a for a in f.getlist("may") if a in ACTIONS}
            values = {**values, "username": f.get("username", ""), "role": f.get("role"), "all_monitors": f.get("scope") == "all"}
            try:
                name, role = forms.text(f, "username", "User name", 60), forms.choice(f, "role", "Role", ("admin", "user"))
                if old and old["id"] == g.user.id and role != "admin":
                    raise forms.FormError("You cannot take away your own administrator rights. Another administrator can.")
                with db.write() as con:
                    if old:
                        if con.execute("SELECT 1 FROM users WHERE username=? AND id != ?", (name, old["id"])).fetchone():
                            raise forms.FormError("There is already a user with this name.")
                        user_id = old["id"]
                        con.execute("UPDATE users SET username=?, role=? WHERE id=?", (name, role, user_id))
                    else:
                        user_id = add_user(con, name, role)
                    con.execute("UPDATE users SET all_monitors=?, actions=? WHERE id=?", (int(role == "user" and f.get("scope") == "all"), json.dumps(sorted(actions) if role == "user" else []), user_id))
                    con.execute("DELETE FROM user_monitors WHERE user_id=?", (user_id,))
                    if role == "user" and f.get("scope") != "all":
                        con.executemany("INSERT INTO user_monitors SELECT ?, id FROM monitors WHERE id=?", [(user_id, i) for i in picked])
                    last_admin(con)
                if old:
                    flash("Saved.", "ok")
                    return redirect(url_for("users"))
                return render_template("user_link.html", name=name, link=invite(user_id), fresh=True)
            except forms.FormError as e:
                flash(str(e), "bad")
        return render_template("user_form.html", old=old, v=values, picked=picked, may=actions, ACTIONS=ACTIONS,
                               monitors=db.all("""SELECT m.id, m.name, m.kind, m.state, g.name AS grp FROM monitors m LEFT JOIN groups g ON g.id = m.group_id
                                                  ORDER BY m.kind != 'site', g.position IS NULL, g.position, m.name COLLATE NOCASE"""))

    def last_admin(con):
        if not con.execute("SELECT 1 FROM users WHERE role='admin' AND password_hash != ''").fetchone():
            raise forms.FormError("At least one administrator has to stay.")

    @app.get("/users")
    def users():
        from .board import Board
        board = Board(db, None)
        rows = [{"u": r, "last": board.ago(r["last_login"]), "count": db.one("SELECT count(*) FROM user_monitors WHERE user_id=?", (r["id"],))[0], "actions": [ACTIONS[a] for a in json.loads(r["actions"]) if a in ACTIONS],
                 "invited": not r["password_hash"], "expired": r["invite_until"] < time.time()} for r in db.all("SELECT * FROM users ORDER BY role != 'admin', username")]
        return render_template("users.html", users=rows)

    @app.route("/users/new", methods=["GET", "POST"])
    def user_new():
        return user_form()

    @app.route("/users/<int:user_id>/edit", methods=["GET", "POST"])
    def user_edit(user_id):
        return user_form(find_user(user_id))

    @app.post("/users/<int:user_id>/<action>")
    def user_action(user_id, action):
        u = find_user(user_id)
        if action == "link":
            return render_template("user_link.html", name=u["username"], link=invite(u["id"]), fresh=not u["password_hash"])
        if u["id"] == g.user.id:
            flash("Use My login for your own account.", "bad")
        elif action == "logout":
            db.run("UPDATE users SET stamp=? WHERE id=?", (new_stamp(), u["id"]))
            flash(f"{u['username']} is logged out on all devices.", "ok")
        elif action == "no-two-step":
            db.run("UPDATE users SET totp_secret='', totp_step=0, recovery='[]', stamp=? WHERE id=?", (new_stamp(), u["id"]))
            flash(f"Two-step login of {u['username']} is off. They can set it up again.", "ok")
        elif action == "delete":
            if not request.form.get("sure"):
                flash("Tick the box to confirm.", "bad")
            else:
                db.run("DELETE FROM users WHERE id=?", (u["id"],))
                flash(f"{u['username']} was deleted and cannot log in any more.", "ok")
        else:
            abort(404)
        return redirect(url_for("users"))

    return current, start_session
