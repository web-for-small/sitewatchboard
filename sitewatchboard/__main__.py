"""Start the app, or run one of the small commands: healthcheck, reset-password."""
import os
import secrets
import signal
import sys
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
    code = None if db.get("username") else new_setup_code()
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
    db = Database(os.path.join(data_dir(), "sitewatchboard.db"))
    if not db.get("username"):
        print("There is no login yet. Open the app and use the setup code from the log.")
        return 1
    password = secrets.token_urlsafe(12)
    db.set(password_hash=generate_password_hash(password), session_epoch=db.get("session_epoch") + 1)
    print(f"User name: {db.get('username')}\nNew password: {password}\nChange it under Settings after you log in.")
    return 0


def main():
    commands = {"serve": serve, "healthcheck": healthcheck, "reset-password": reset_password}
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
