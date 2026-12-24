import datetime as dt
import hashlib
import hmac
import json
import os
import stat
import time

import pytest

from sitewatchboard import health, net


def test_registered_domain():
    assert health.registered_domain("www.shop.example.co.uk") == "example.co.uk"
    assert health.registered_domain("example.com") == "example.com"
    for shared in ("name.pages.dev", "name.github.io", "192.0.2.1", "2606:4700::1", "localhost"):
        assert health.registered_domain(shared) is None


@pytest.mark.parametrize("line", ["Registry Expiry Date: 2031-05-06T04:00:00Z", "Expiry date:  06-May-2031", "paid-till: 2031.05.06", "expire: 06.05.2031"])
def test_whois_dates(line):
    assert health.whois_expiry(f"Domain: x\n{line}\n") == dt.date(2031, 5, 6)


def test_whois_without_date():
    assert health.whois_expiry("Domain: x\nExpires: never\n") is None


def test_mail_records(monkeypatch):
    answers = {("example.com", "MX"): ["10 mail.example.com."], ("example.com", "TXT"): ["other", "v=spf1 -all"], ("_dmarc.example.com", "TXT"): ["v=DMARC1; p=reject; rua=mailto:x@example.com"]}
    monkeypatch.setattr(health, "_lookup", lambda n, k: answers.get((n, k), []))
    assert health.mail_records("example.com") == {"mx": True, "spf": True, "dmarc": "reject"}
    assert health.mail_records("other.com") == {"mx": False, "spf": False, "dmarc": None}
    answers[("example.com", "MX")] = ["0 ."]
    assert health.mail_records("example.com")["mx"] is False
    monkeypatch.setattr(health, "_lookup", lambda n, k: None)
    assert "error" in health.mail_records("example.com")


def test_blacklist_ignores_refused_questions(monkeypatch):
    monkeypatch.setattr(health.socket, "getaddrinfo", lambda *a: [(0, 0, 0, "", ("1.2.3.4", 0))])
    monkeypatch.setattr(health, "_lookup", lambda n, k: ["127.255.255.254"] if "spamhaus" in n else [])
    assert health.blacklist("example.com") == {"ip": "1.2.3.4", "listed": []}
    monkeypatch.setattr(health, "_lookup", lambda n, k: ["127.0.0.2"] if n == "4.3.2.1.zen.spamhaus.org" else [])
    assert health.blacklist("example.com")["listed"] == ["zen.spamhaus.org"]


def test_homepage(site):
    site.headers = {"Strict-Transport-Security": "x", "X-Frame-Options": "DENY", "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'", "Server": "nginx"}
    site.body = b"cheap VIAGRA and casino, but not specialist"
    r = health.homepage(site.url)
    assert (r["status"], r["sec_headers"], r["spam_words"], r["server"]) == (200, 3, 2, "nginx")
    assert "error" in health.homepage("http://127.0.0.1:1/")


def google(score):
    audits = {n: {"numericValue": 1000} for n in ("largest-contentful-paint", "cumulative-layout-shift", "total-blocking-time", "total-byte-weight")}
    return json.dumps({"lighthouseResult": {"categories": {"performance": {"score": score}}, "audits": audits}}).encode()


def test_page_speed_retries_and_hides_the_key(monkeypatch):
    calls = []

    def fetch(url, **kw):
        calls.append(url)
        return net.Response(*((500, {}, b'{"error":{"message":"bad KEY123"}}') if len(calls) == 1 else (200, {}, google(0.93))), url, 1, 1, False)
    monkeypatch.setattr(net, "fetch", fetch)
    r = health.page_speed("https://example.com/", "KEY123", pause=0)
    assert r["mobile"]["score"] == 93 and r["desktop"]["score"] == 93 and len(calls) == 3
    monkeypatch.setattr(net, "fetch", lambda url, **kw: net.Response(400, {}, b'{"error":{"message":"bad KEY123"}}', url, 1, 1, False))
    assert health.page_speed("https://example.com/", "KEY123", pause=0)["mobile"] == {"error": "bad ***"}


def test_plugin_signature(site):
    secret = "s" * 40

    def endpoint(h, body):
        want = hmac.new(secret.encode(), f"{h.headers['X-SWB-Time']}\nPOST\n/sitewatchboard/v1/health".encode(), hashlib.sha256).hexdigest()
        ok = h.command == "POST" and h.headers["X-SWB-Sig"] == want and abs(time.time() - int(h.headers["X-SWB-Time"])) < 5
        return (200, {}, json.dumps({"schema": 1, "wp": {"version": "7.0"}, "php_errors": 0, "junk": 1}).encode()) if ok else (404, {}, b"{}")
    site.routes["/wp-json/sitewatchboard/v1/health"] = endpoint
    assert health.plugin_data(site.url, secret) == {"wp": {"version": "7.0"}, "php_errors": 0}
    site.status = 404
    assert "wrong secret" in health.plugin_data(site.url, "x" * 40)["plugin_error"]


def test_plugin_with_plain_permalinks(site):
    site.routes["/wp-json/sitewatchboard/v1/health"] = lambda h, b: (404, {}, b"")
    site.routes["/"] = lambda h, b: (200, {}, b'{"schema":1,"wp":{"version":"7.0"}}') if "rest_route=/sitewatchboard/v1/health" in h.path else (200, {}, b"home")
    assert health.plugin_data(site.url, "s" * 40)["wp"]["version"] == "7.0"


def test_plugin_behind_a_redirect_explains_itself(site):
    site.routes["/wp-json/sitewatchboard/v1/health"] = lambda h, b: (301, {"Location": "https://www.example.com/"}, b"")
    assert "https://www.example.com/" in health.plugin_data(site.url, "s" * 40)["plugin_error"]


SITE_JSON = json.dumps({"docroot": "x", "wp": {"version": "7.0"}, "log": {"http_5xx": 2}, "php_errors": 1})
USAGE = json.dumps({"result": {"data": [{"id": "disk_usage", "usage": 9_000_000_000, "maximum": 10_000_000_000}, {"id": "cachedmysqldiskusage", "usage": 500_000_000}, {"id": "filesusage", "usage": 1234}]}})
MYSQL = json.dumps({"result": {"data": [{"disk_usage": 100_000_000}, {"disk_usage": 200_000_000}]}})


@pytest.fixture
def fake_ssh(tmp_path, monkeypatch):
    """A stand-in for the ssh program: writes down how it was called and answers like a server."""
    (tmp_path / "bin").mkdir()
    program = tmp_path / "bin" / "ssh"
    program.write_text(f"""#!/bin/sh
for a in "$@"; do echo "$a" >> {tmp_path}/args; last="$a"; done
case "$last" in
  *uapi*) cat {tmp_path}/account;;
  *) cat {tmp_path}/answer; [ -f {tmp_path}/fail ] && {{ echo "Permission denied (publickey)." >&2; exit 255; }}; exit 0;;
esac
""")
    program.chmod(program.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{tmp_path}/bin:{os.environ['PATH']}")
    monkeypatch.setenv("SWB_ALLOW_PRIVATE", "1")
    (tmp_path / "answer").write_text(SITE_JSON)
    (tmp_path / "account").write_text(USAGE + "\n@@SPLIT@@\n" + MYSQL)
    return tmp_path


CONNECTION = {"target": "user@localhost", "port": 2222, "php": "/opt/php83/bin/php", "script": "bin/site-metrics.php"}


def test_ssh(fake_ssh):
    ssh = health.SSH(str(fake_ssh))
    r = ssh.site(CONNECTION, "example.com", "", dt.date(2026, 12, 9))
    assert r == {"wp": {"version": "7.0"}, "log": {"http_5xx": 2}, "php_errors": 1}
    args = (fake_ssh / "args").read_text().splitlines()
    assert args[-1] == "/opt/php83/bin/php ~/bin/site-metrics.php example.com - 09/Dec/2026 09-Dec-2026"
    assert args[-3:-1] == ["--", "user@localhost"] and "2222" in args and "BatchMode=yes" in args
    assert ssh.account(CONNECTION) == {"disk_gb": 8.8, "disk_pct": 88.0, "files": 1234, "db_mb": 300}
    (fake_ssh / "answer").write_text("command not found")
    assert "did not send data" in ssh.site(CONNECTION, "example.com", "", dt.date(2026, 12, 9))["ssh_error"]
    (fake_ssh / "account").write_text("nope")
    assert "error" in ssh.account(CONNECTION)
    (fake_ssh / "fail").touch()
    assert ssh.site(CONNECTION, "example.com", "", dt.date(2026, 12, 9))["ssh_error"] == "SSH: Permission denied (publickey)."


def wp(**kw):
    return {"http": {"status": 200, "spam_words": 0}, "wp": {"version": "7.0", "core_checksums_ok": True, **kw}}


def test_updates_are_counted_per_plugin():
    today = wp(plugins_to_update=["old", "new"])
    health.add_waiting(today, [wp(plugins_to_update=["old"]), {"http": {}}, wp(plugins_to_update=["old", "gone"]), wp()])
    assert today["updates_waiting"] == {"plugin:old": 3, "plugin:new": 1}
    assert health.problems(today, None) == [("updates", "Updates waiting for 3 days or more: old")]
    assert health.notices(today)[0][::2] == ("Update", 0)


def test_unrelated_updates_do_not_add_up():
    today = wp(plugins_to_update=["c"])
    health.add_waiting(today, [wp(plugins_to_update=["b"]), wp(plugins_to_update=["a"])])
    assert not health.problems(today, None) and health.notices(today) == [("Update", "1 plugin", 2, "updates")]


def test_core_updates():
    today = wp(core_updates=1, core_update_type="major", core_update_version="8.0")
    health.add_waiting(today, [wp(core_updates=1)] * 12)
    assert today["core_waiting_days"] == 13 and not health.problems(today, None) and health.notices(today) == [("Update", "WordPress 8.0", 1, "updates")]
    health.add_waiting(today, [wp(core_updates=1)] * 13)
    assert health.problems(today, None)[0][0] == "core-major"
    today = wp(core_updates=1, core_update_type="minor", core_update_version="7.0.1")
    health.add_waiting(today, [])
    assert health.problems(today, None)[0][0] == "core-minor"


def test_every_alarm():
    record = {"http": {"error": "HTTP", "spam_words": 5}, "tls_days": 13, "domain_days": 29, "wp": {"core_checksums_ok": False}, "php_fatals": 1, "log": {"http_5xx": 20}, "uptime_24h": 98.9,
              "blacklist": {"listed": ["zen"]}, "psi": {"mobile": {"score": 80}}}
    found = dict(health.problems(record, {"http": {"spam_words": 1}, "psi": {"mobile": {"score": 95}}}))
    assert set(found) == {"unreachable", "spam", "tls", "domain", "core-files", "fatal", "5xx", "uptime", "blacklist", "speed"}
    assert found["fatal"] == "1 fatal PHP error yesterday"
    assert health.problems({"http": {"status": 200, "spam_words": 5}, "tls_days": 14, "domain_days": 30, "uptime_24h": 99}, None) == []


def test_every_notice():
    record = {"tls_days": 20, "domain_days": 59, "wp": {"cron_overdue": 5, "registration_open": True, "new_users": 5}, "php_errors": 5, "uptime_24h": 99.5, "log": {"auth": {"login_posts": 50, "register_posts": 50}}, "ssh_error": "x"}
    assert len(health.notices(record)) == 9 and not health.problems(record, None)
    assert health.notices({}) == []


def test_collect_puts_it_together(site, monkeypatch):
    monkeypatch.setattr(health, "page_speed", lambda url, key: {"mobile": {"score": 1}})
    m = {"url": site.url, "want_mail": 1, "want_speed": 1, "source": "none"}
    r = health.collect(m, psi_key="k")
    assert r["http"]["status"] == 200 and r["domain"] is None and r["tls_days"] is None and r["psi"]["mobile"]["score"] == 1
    assert "psi" not in health.collect(m)
