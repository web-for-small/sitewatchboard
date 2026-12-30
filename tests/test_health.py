import datetime as dt
import hashlib
import hmac
import json
import os
import re
import shutil
import stat
import subprocess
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


def test_blacklist_only_believes_a_list_that_knows_its_test_address(monkeypatch):
    zen, other = "zen.spamhaus.org", "b.barracudacentral.org"
    monkeypatch.setattr(health.socket, "getaddrinfo", lambda *a: [(0, 0, 0, "", ("1.2.3.4", 0))])
    lists = {f"2.0.0.127.{zen}": ["127.0.0.2"], f"2.0.0.127.{other}": ["127.0.0.2"]}
    good, silent = lambda n, k: lists.get(n, []), lambda n, k: None
    monkeypatch.setattr(health, "_lookup", good)
    monkeypatch.setattr(health, "_direct", silent)
    assert health.blacklist("example.com") == {"ip": "1.2.3.4", "listed": []}
    lists[f"4.3.2.1.{zen}"] = ["127.0.0.2"]
    assert health.blacklist("example.com") == {"ip": "1.2.3.4", "listed": [zen]}
    # refused in two ways: with a special answer, and by saying that nothing is listed
    for refusal in (["127.255.255.254"], []):
        monkeypatch.setattr(health, "_lookup", lambda n, k: refusal if "spamhaus" in n else good(n, k))
        monkeypatch.setattr(health, "_direct", silent)
        assert health.blacklist("example.com") == {"ip": "1.2.3.4", "unknown": [zen], "listed": []}
        monkeypatch.setattr(health, "_direct", good)
        assert health.blacklist("example.com") == {"ip": "1.2.3.4", "listed": [zen]}
    monkeypatch.setattr(health, "_lookup", silent)
    monkeypatch.setattr(health, "_direct", silent)
    assert health.blacklist("example.com") == {"ip": "1.2.3.4", "unknown": [zen, other]}


def test_homepage(site):
    site.headers = {"Strict-Transport-Security": "x", "X-Frame-Options": "DENY", "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'", "Server": "nginx"}
    site.body = b"cheap VIAGRA and casino, but not specialist"
    r = health.homepage(site.url)
    assert (r["status"], r["sec_headers"], r["spam_words"], r["server"]) == (200, 3, 2, "nginx")
    assert "error" in health.homepage("http://127.0.0.1:1/")


def google(score, **more):
    audits = {n: {"numericValue": 1000} for n in ("largest-contentful-paint", "cumulative-layout-shift", "total-blocking-time", "total-byte-weight")}
    return json.dumps({"lighthouseResult": {"categories": {"performance": {"score": score}, **{k.replace("_", "-"): {"score": v} for k, v in more.items()}}, "audits": audits}}).encode()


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


def test_all_scores_come_from_one_question(monkeypatch):
    calls, answer = [], {"accessibility": 1, "best_practices": 0.96, "seo": 0.66}

    def fetch(url, **kw):
        calls.append(url)
        return net.Response(200, {}, google(0.9, **answer), url, 1, 1, False)
    monkeypatch.setattr(net, "fetch", fetch)
    r = health.page_speed("https://example.com/", "K", pause=0)
    assert len(calls) == 2 and all(url.count("category=") == 4 and "category=best-practices" in url for url in calls)
    assert [r["mobile"][k] for k in ("score", "access", "practice", "seo")] == [90, 100, 96, 66] and r["desktop"]["seo"] == 66
    answer.update(accessibility=None, seo="x")      # no score is not an error
    r = health.page_speed("https://example.com/", "K", pause=0)["mobile"]
    assert r["score"] == 90 and r["practice"] == 96 and "access" not in r and "seo" not in r and "error" not in r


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


def test_a_big_website_is_asked_again(site, monkeypatch):
    asked = []
    monkeypatch.setattr(health.time, "sleep", lambda s: s and asked.append(s))
    answers = [{"unfinished": True, "wp": {"version": "7.2"}}, {"unfinished": True, "wp": {"version": "7.2"}}, {"wp": {"version": "7.2", "uploads_php": 0}}]
    site.routes["/wp-json/sitewatchboard/v1/health"] = lambda h, b: (200, {}, json.dumps({"schema": 1, **answers[min(len(asked), len(answers) - 1)]}).encode())
    assert health.plugin_data(site.url, "s" * 40) == {"wp": {"version": "7.2", "uploads_php": 0}} and len(asked) == 2
    answers[2:] = [answers[0]]          # never ready: take what is there
    asked.clear()
    assert health.plugin_data(site.url, "s" * 40) == {"wp": {"version": "7.2"}} and len(asked) == 3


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
    assert today["updates_waiting"] == {"plugin:old": 3, "plugin:new": 1} and health.updates_text(today) == "2 plugins"


def test_unrelated_updates_do_not_add_up():
    today = wp(plugins_to_update=["c"])
    health.add_waiting(today, [wp(plugins_to_update=["b"]), wp(plugins_to_update=["a"])])
    assert today["updates_waiting"] == {"plugin:c": 1}


def test_core_updates():
    today = wp(core_updates=1, core_update_type="major", core_update_version="8.0")
    health.add_waiting(today, [wp(core_updates=1)] * 12)
    assert today["core_waiting_days"] == 13 and health.updates_text(today) == "WordPress 8.0" and health.updates_text({}) == ""


def test_collect_puts_it_together(site, monkeypatch):
    monkeypatch.setattr(health, "page_speed", lambda url, key: {"mobile": {"score": 1}})
    m = {"url": site.url, "source": "none"}
    r = health.collect(m, psi_key="k")
    assert r["http"]["status"] == 200 and r["domain"] is None and r["tls_days"] is None and r["psi"]["mobile"]["score"] == 1
    assert "psi" not in health.collect(m)


# ---------- our WordPress plugin ----------
PLUGIN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "connectors", "sitewatchboard-connector", "sitewatchboard-connector.php")


def test_the_plugin_version_is_the_same_everywhere():
    with open(PLUGIN) as f:
        text = f.read()
    assert re.findall(r"Version: +(\S+)|const VERSION = '(.+)'", text) == [(health.CONNECTOR, ""), ("", health.CONNECTOR)]


@pytest.mark.skipif(not shutil.which("php"), reason="needs PHP")
def test_the_plugin():
    r = subprocess.run(["php", os.path.join(os.path.dirname(__file__), "connector.php")], capture_output=True, text=True)
    assert r.returncode == 0 and "checks passed" in r.stdout, r.stdout + r.stderr


# ---------- a hacked website that answers nonsense ----------
GOOD = {"schema": 1, "wp": {"version": "7.0", "php": "8.4.1", "core_updates": 1, "core_update_type": "minor", "core_update_version": "7.0.1", "plugin_updates": 1, "theme_updates": 1, "plugins_to_update": ["seo"],
                            "themes_to_update": [2024], "plugins_active": 5, "admins": 1, "db_mb": 5.5, "autoload_kb": 100, "core_modified": 0, "core_missing": 0, "core_checksums_ok": True,
                            "cron_overdue": 0, "registration_open": False, "new_users": 0, "logins_failed": 3, "logins_ok": 1, "mails_failed": 0, "uploads_php": 1, "folder_mb": 210.5, "plugins_verified": 4,
                            "search_hidden": False, "errors_shown": True, "plugins_changed": ["seo"], "plugins_closed": [], "plugins_old": ["old"], "suspicious_files": ["uploads/x.php"]}, "plugin": "1.1.0",
        "php_errors": 2, "php_fatals": 1, "php_error_groups": [{"msg": "Oops", "n": 1, "first": "01:01:01", "last": "01:01:01", "fatal": True, "times": ["01:01:01"], "requests": [], "events": 1}]}
JUNK = ["x", "", -1, float("inf"), float("nan"), 10 ** 400, [], {}, [[1]], {"a": 1}, True, [None], [{"msg": None}], ["x" * 5000] * 700, "\ud800", ["\ud800"], [{"msg": "\ud800", "n": 1}], 0.5]


def answer(site, data):
    body = data if isinstance(data, bytes) else json.dumps(data).encode()
    site.routes["/wp-json/sitewatchboard/v1/health"] = lambda h, b: (200, {}, body)


def test_a_normal_answer_stays_as_it_is(site):
    answer(site, {**GOOD, "unknown": 1, "php_error_groups": [{**GOOD["php_error_groups"][0], "unknown": 1}]})
    want = {k: v for k, v in GOOD.items() if k != "schema"}
    assert health.plugin_data(site.url, "s" * 40) == {**want, "wp": {**GOOD["wp"], "themes_to_update": ["2024"]}}
    log = {"requests": 9, "http_5xx": 0, "http_4xx": 1, "mb": 0.4, "wp_login_hits": 2, "xmlrpc_hits": 0, "auth": {"login_posts": 1, "login_ok": 1, "login_blocked": 0, "register_posts": 0, "register_blocked": 0,
           "xmlrpc_posts": 0, "unique_ips": 1, "top_ips": [["192.0.2.1", 1]]}}
    wrong = []
    assert health.tidy({"log": log, "wp": {"core_checksums_ok": None}}, health.INSIDE, wrong) == {"log": log, "wp": {}} and not wrong


def test_wrong_values_are_left_out_and_reported(site):
    answer(site, {**GOOD, "wp": {**GOOD["wp"], "core_updates": "many", "version": "7.0\ud800\n<b>"}, "php_errors": [1]})
    r = health.plugin_data(site.url, "s" * 40)
    assert "core_updates" not in r["wp"] and "php_errors" not in r and r["wp"]["version"] == "7.0 <b>" and r["wp"]["admins"] == 1
    assert r["plugin_error"] == "WordPress plugin: values that make no sense were left out (core_updates, php_errors)"
    for value in (-1, 10 ** 13, True, "5"):
        wrong = []
        assert health.tidy({"php_errors": value}, health.INSIDE, wrong) == {} and wrong == ["php_errors"]
    answer(site, b"[" * 200_000)
    assert "unexpected answer" in health.plugin_data(site.url, "s" * 40)["plugin_error"]


def test_nonsense_never_breaks_the_dashboard(site, db, engine, browser, add, monkeypatch):
    monkeypatch.setattr(health, "blacklist", lambda host: {})
    m = add(url=site.url, source="plugin", secret="s" * 40)["id"]
    places = [("wp",)] + [("wp", k) for k in GOOD["wp"]] + [(k,) for k in GOOD if k.startswith("php")] + [("php_error_groups", 0, k) for k in GOOD["php_error_groups"][0]]
    for n, junk in enumerate(JUNK):
        # every value is replaced once by every kind of nonsense, a few places at a time
        for part in range(4):
            data = json.loads(json.dumps(GOOD))
            for place in places[part::4]:
                spot = data
                for step in place[:-1]:
                    spot = spot[step] if isinstance(spot, (dict, list)) and spot and (step in spot if isinstance(spot, dict) else isinstance(spot[0], dict)) else {}
                if isinstance(spot, dict):
                    spot[place[-1]] = json.loads(json.dumps(junk))
            answer(site, data)
            db.run("DELETE FROM daily")
            engine.run_daily(m)
            assert db.one("SELECT 1 FROM daily"), (n, part)
            for page in ("/", f"/monitors/{m}", f"/monitors/{m}/data?view=health"):
                assert browser.get(page).status_code == 200, (junk, part, page)


def test_ssh_answers_have_limits(fake_ssh, monkeypatch):
    ssh, day = health.SSH(str(fake_ssh)), dt.date(2026, 12, 9)
    (fake_ssh / "answer").write_text(json.dumps({"wp": {"version": "7.0", "admins": "x"}, "log": {"auth": [1], "requests": 5}}))
    r = ssh.site(CONNECTION, "example.com", "", day)
    assert r["wp"] == {"version": "7.0"} and r["log"] == {"requests": 5, "auth": {}} and "(admins, auth)" in r["ssh_error"]
    for broken in ('{"result": {"data": ["x"]}}', '{"result": {"data": [{"id": "disk_usage", "usage": 1e999}]}}', "[" * 200_000):
        (fake_ssh / "account").write_text(broken + "\n@@SPLIT@@\n" + MYSQL)
        assert "error" in ssh.account(CONNECTION)
    monkeypatch.setattr(health.SSH, "MOST", 1000)
    (fake_ssh / "answer").write_text("x" * 5000)
    assert ssh.site(CONNECTION, "example.com", "", day)["ssh_error"] == "SSH: the answer is too long"
    program = fake_ssh / "bin" / "ssh"
    program.write_text("#!/bin/sh\nexec sleep 20\n")
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        ssh.run(CONNECTION, "x", 0.5)
    program.write_text("#!/bin/sh\nexec yes >&2\n")
    with pytest.raises(subprocess.TimeoutExpired):
        ssh.run(CONNECTION, "x", 0.5)
    assert time.monotonic() - started < 10
