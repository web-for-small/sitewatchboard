"""Start the app, or run one of the small commands: healthcheck, reset-password, import-kuma."""
import os
import secrets
import shutil
import signal
import sys
import tempfile
import urllib.request

from werkzeug.security import generate_password_hash

from . import __version__
from .db import Database


def data_dir():
    folder = os.environ.get("SWB_DATA", "/data")
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        probe = os.path.join(folder, ".write-test")
        open(probe, "w").close()
        os.remove(probe)
    except OSError as e:
        raise SystemExit(f"The data folder {folder} cannot be written: {e.strerror}. Check its owner and rights.") from None
    return folder


def serve():
    from waitress import create_server

    from .engine import Engine
    from .web import create_app, new_setup_code

    os.umask(0o077)
    folder = data_dir()
    db = Database(os.path.join(folder, "sitewatchboard.db"))
    engine = Engine(db, folder)
    code = None if db.one("SELECT 1 FROM users") else new_setup_code()
    app = create_app(db, engine, code)
    host, port = os.environ.get("SWB_HOST", "0.0.0.0"), int(os.environ.get("SWB_PORT", "8080"))
    # proxy headers are handled (or ignored) by the app itself, see SWB_PROXY
    server = create_server(app, host=host, port=port, threads=8, ident=None, clear_untrusted_proxy_headers=False)

    def stop(*_):
        engine.stop()
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
    engine.start()
    print(f"SiteWatchBoard {__version__} is running on port {port}", flush=True)
    if code:
        print(f"\n    Setup code: {code}\n\nOpen the address of this server and type the code to create your login.\n", flush=True)
    try:
        server.run()
    finally:
        engine.stop()


def healthcheck():
    port = os.environ.get("SWB_PORT", "8080")
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as r:
            return 0 if r.status == 200 else 1
    except OSError:
        return 1


def reset_password():
    """reset-password [user name]; without a name it is the first administrator"""
    from .accounts import new_stamp

    db = Database(os.path.join(data_dir(), "sitewatchboard.db"))
    name = " ".join(sys.argv[2:])
    user = db.one("SELECT * FROM users WHERE username=?", (name,)) if name else db.one("SELECT * FROM users WHERE role='admin' ORDER BY id")
    if not user:
        print(f"There is no user named {name}." if name else "There is no login yet. Open the app and use the setup code from the log.")
        return 1
    password = secrets.token_urlsafe(12)
    db.run("UPDATE users SET password_hash=?, stamp=?, totp_secret='', totp_step=0, recovery='[]', invite='', invite_until=0 WHERE id=?", (generate_password_hash(password), new_stamp(), user["id"]))
    print(f"User name: {user['username']}\nNew password: {password}\nChange it under My login after you log in." + ("\nTwo-step login was turned off. Please set it up again." if user["totp_secret"] else ""))
    return 0


def import_kuma():
    """import-kuma [--no-jobs] <file, or - for standard input>"""
    from .forms import FormError
    from .kuma import load

    names = [a for a in sys.argv[2:] if a != "--no-jobs"]
    if len(names) != 1:
        print("Use: import-kuma [--no-jobs] kuma-copy.db   (or - to read it from standard input)")
        return 2
    db = Database(os.path.join(data_dir(), "sitewatchboard.db"))
    with tempfile.NamedTemporaryFile(suffix=".db") as copy:
        if names[0] == "-":
            shutil.copyfileobj(sys.stdin.buffer, copy)
            copy.flush()
        try:
            added, skipped, notes = load(db, copy.name if names[0] == "-" else names[0], jobs="--no-jobs" not in sys.argv)
        except FormError as e:
            print(e)
            return 1
    print(f"{added} added, {skipped} already here.", *notes, sep="\n")
    return 0


def main():
    commands = {"serve": serve, "healthcheck": healthcheck, "reset-password": reset_password, "import-kuma": import_kuma}
    name = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if name in ("version", "--version"):
        print(__version__)
        return 0
    if name not in commands:
        print(f"Unknown command. Use one of: {', '.join(commands)}, version")
        return 2
    return commands[name]()


if __name__ == "__main__":
    sys.exit(main())
