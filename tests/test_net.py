import http.client
import socket
import threading
import time

import pytest

from sitewatchboard import net


@pytest.mark.parametrize("address", ["127.0.0.1", "10.1.2.3", "192.168.1.1", "172.16.0.1", "169.254.169.254", "100.64.0.1", "0.0.0.0", "224.0.0.1", "::1", "fe80::1%en0", "fd00::1",
                                     "::ffff:192.168.1.1", "64:ff9b::7f00:1", "2002:c0a8:0101::1"])
def test_private_addresses_are_refused(address):
    assert not net.is_public(address)


@pytest.mark.parametrize("address", ["1.1.1.1", "93.184.216.34", "2606:4700:4700::1111", "::ffff:1.1.1.1"])
def test_public_addresses_are_allowed(address):
    assert net.is_public(address)


@pytest.mark.parametrize("typed, wanted", [("example.com", "https://example.com/"), (" HTTP://Example.COM:80 ", "http://example.com/"), ("https://example.com:8443/a b?x=1#top", "https://example.com:8443/a%20b?x=1"),
                                           ("https://münchen.example/", "https://xn--mnchen-3ya.example/"), ("https://[2606:4700::1]/", "https://[2606:4700::1]/"), ("https://example.com./x", "https://example.com/x")])
def test_addresses_get_one_spelling(typed, wanted):
    assert net.normal_url(typed) == wanted
    assert net.normal_url(net.normal_url(typed)) == wanted


@pytest.mark.parametrize("bad", ["", "ftp://example.com", "https://", "https://user:pw@example.com", "javascript:alert(1)", "https://exa mple.com", "https://-x.com:99999", "https://a..b", "file:///etc/passwd", "https://1.2.3", "https://example.com:x"])
def test_bad_addresses(bad):
    with pytest.raises(net.NetError):
        net.normal_url(bad)


def test_fetch_and_redirect(site):
    site.routes["/old"] = lambda h, b: (301, {"Location": "/new"}, b"")
    site.routes["/new"] = lambda h, b: (200, {"X-Test": "yes"}, "héllo".encode())
    r = net.fetch(site.url + "old")
    assert (r.status, r.text(), r.headers["x-test"], r.url) == (200, "héllo", "yes", site.url + "new")
    assert site.seen[0][2]["Host"] == f"127.0.0.1:{site.port}" and "SiteWatchBoard" in site.seen[0][2]["User-Agent"]


def test_redirect_loop(site):
    site.routes["/"] = lambda h, b: (302, {"Location": "/"}, b"")
    with pytest.raises(net.NetError, match="Too many redirects"):
        net.fetch(site.url)


def test_credentials_do_not_follow_a_redirect_to_another_host(site):
    site.routes["/"] = lambda h, b: (307, {"Location": f"http://localhost:{site.port}/there"}, b"")
    net.fetch(site.url, "POST", {"Authorization": "secret"}, b"x")
    assert site.seen[0][2]["Authorization"] == "secret" and "Authorization" not in site.seen[1][2]


def test_private_address_is_blocked(site, monkeypatch):
    monkeypatch.delenv("SWB_ALLOW_PRIVATE")
    with pytest.raises(net.NetError, match="private network"):
        net.fetch(site.url)
    assert not site.seen


def test_redirect_to_private_address_is_blocked(site, monkeypatch):
    monkeypatch.delenv("SWB_ALLOW_PRIVATE")
    real = socket.create_connection
    monkeypatch.setattr(net, "resolve", lambda host, port, real=net.resolve: ["127.0.0.1"] if host == "public.example" else real(host, port))
    monkeypatch.setattr(socket, "create_connection", lambda a, **kw: real(a, **kw))
    site.routes["/"] = lambda h, b: (302, {"Location": f"http://127.0.0.1:{site.port}/secret"}, b"")
    with pytest.raises(net.NetError, match="private network"):
        net.fetch(f"http://public.example:{site.port}/")
    assert [s[1] for s in site.seen] == ["/"]


def test_slow_server_is_cut_off(site):
    site.delay = 3
    start = time.monotonic()
    with pytest.raises(net.NetError, match="timed out"):
        net.fetch(site.url, timeout=0.5)
    assert time.monotonic() - start < 2


def test_dripping_server_is_cut_off(monkeypatch):
    """One byte at a time never triggers a normal socket timeout."""
    monkeypatch.setenv("SWB_ALLOW_PRIVATE", "1")
    server = socket.create_server(("127.0.0.1", 0))

    def drip():
        con, _ = server.accept()
        try:
            for ch in b"HTTP/1.1 200 OK\r\nX-Slow: " + b"a" * 500:
                con.sendall(bytes([ch]))
                time.sleep(0.05)
        except OSError:
            pass
    threading.Thread(target=drip, daemon=True).start()
    start = time.monotonic()
    with pytest.raises(net.NetError, match="timed out|too long"):
        net.fetch(f"http://127.0.0.1:{server.getsockname()[1]}/", timeout=1)
    assert time.monotonic() - start < 2.5
    server.close()


def test_big_page_is_cut(site):
    site.body = b"x" * 500_000
    r = net.fetch(site.url, max_bytes=100_000)
    assert r.truncated and len(r.body) < 200_000


def test_clear_messages(site):
    with pytest.raises(net.NetError, match="refused"):
        net.fetch("http://127.0.0.1:1/")
    with pytest.raises(net.NetError, match="was not found"):
        net.fetch("http://does-not-exist.invalid/")
    assert "Invalid answer" in net.describe(http.client.BadStatusLine("x"))


def test_online_can_be_switched_off(monkeypatch):
    assert net.online("") and not net.online("127.0.0.1:1")
