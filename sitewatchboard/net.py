"""Outgoing connections that cannot be aimed at private networks.

Every address is resolved first, checked, and then the connection is made to exactly that
address. Redirects go through the same check, so a public site cannot bounce us to a router
or a cloud metadata service. SWB_ALLOW_PRIVATE=1 turns this off for home networks.
"""
import contextlib
import contextvars
import http.client
import ipaddress
import os
import re
import socket
import ssl
import threading
import time
import urllib.parse

from . import __version__

UA = f"SiteWatchBoard/{__version__} (+https://github.com/web-for-small/sitewatchboard)"
NAT64 = ipaddress.ip_network("64:ff9b::/96")
HOSTNAME = re.compile(r"^(?=.{1,253}$)[a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?(\.[a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?)*$")


class NetError(Exception):
    """A failure with a message that is safe and useful to show."""


_strict = contextvars.ContextVar("strict", default=False)


@contextlib.contextmanager
def public_only(on=True):
    """Addresses typed by limited users never reach the private network, whatever SWB_ALLOW_PRIVATE says."""
    token = _strict.set(on)
    try:
        yield
    finally:
        _strict.reset(token)


class _Limit:
    def __init__(self):
        self.lock, self.open, self.over = threading.Lock(), [], False

    def watch(self, sock):
        with self.lock:
            if self.over:
                sock.close()
                raise NetError("Connection timed out")
            # a copy stays valid when TLS takes over the connection and replaces the socket
            self.open.append(sock.dup())
        return sock

    def end(self):
        with self.lock:
            self.over = True
            for sock in self.open:
                cut(sock)


_limit = contextvars.ContextVar("limit", default=None)


@contextlib.contextmanager
def time_limit(seconds):
    """Everything connected inside is cut off after this time, whatever the other side does to keep it going."""
    limit = _Limit()
    token, timer = _limit.set(limit), threading.Timer(seconds, limit.end)
    timer.daemon = True
    timer.start()
    try:
        yield
    except Exception:
        if limit.over:
            raise NetError("The server took too long to answer") from None
        raise
    finally:
        timer.cancel()
        _limit.reset(token)
        with limit.lock:
            for sock in limit.open:
                sock.close()
            limit.open.clear()


def allow_private():
    return not _strict.get() and os.environ.get("SWB_ALLOW_PRIVATE", "") in ("1", "true", "yes")


def is_public(address):
    ip = ipaddress.ip_address(address.split("%")[0])
    if ip.version == 6:
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip in NAT64:
            ip = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        elif ip.sixtofour:
            ip = ip.sixtofour
    return ip.is_global and not ip.is_multicast


def clean_host(host):
    """Lower-case ASCII host name or IP address. Raises NetError when it is not one."""
    host = (host or "").strip().strip("[]").rstrip(".").lower()
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    try:
        host = host.encode("idna").decode() if not host.isascii() else host
    except UnicodeError:
        raise NetError("That host name is not valid.") from None
    if not HOSTNAME.match(host) or host.rsplit(".", 1)[-1].isdigit():
        raise NetError("That host name is not valid.")
    return host


def resolve(host, port):
    """Addresses we are allowed to connect to, in the order the system prefers."""
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise NetError(f"DNS: {host} was not found") from None
    addresses = list(dict.fromkeys(item[4][0] for item in found))
    if not allow_private():
        addresses = [a for a in addresses if is_public(a)]
        if not addresses:
            raise NetError(f"{host} is on a private network." + ("" if _strict.get() else " Set SWB_ALLOW_PRIVATE=1 to monitor private addresses."))
    return addresses


def connect(host, port, timeout):
    error = None
    addresses = resolve(host, port)
    deadline = time.monotonic() + timeout
    for index, address in enumerate(addresses[:4]):
        left = deadline - time.monotonic()
        if left <= 0:
            break
        try:
            # keep some time for the next address when the first one does not answer
            sock = socket.create_connection((address, port), timeout=left if index == len(addresses[:4]) - 1 else max(left / 2, 1))
            return _limit.get().watch(sock) if _limit.get() else sock
        except OSError as e:
            error = e
    raise NetError(describe(error) if error else "Connection timed out")


def describe(error):
    if isinstance(error, NetError):
        return str(error)
    if isinstance(error, ssl.SSLCertVerificationError):
        return f"SSL certificate problem: {error.verify_message}"
    if isinstance(error, ssl.SSLError):
        return f"SSL problem: {error.reason or error}"
    if isinstance(error, (TimeoutError, socket.timeout)):
        return "Connection timed out"
    if isinstance(error, ConnectionRefusedError):
        return "Connection refused"
    if isinstance(error, ConnectionResetError):
        return "Connection was reset by the server"
    if isinstance(error, http.client.HTTPException):
        return f"Invalid answer from the server ({type(error).__name__})"
    return (getattr(error, "strerror", None) or str(error) or type(error).__name__)[:200]


def parse_url(url):
    """Checked parts of an http(s) address."""
    try:
        parts = urllib.parse.urlsplit((url or "").strip())
        port = parts.port
    except ValueError:
        raise NetError("That address is not valid.") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise NetError("The address must start with https:// or http://")
    if parts.username is not None or parts.password is not None:
        raise NetError("Addresses with a user name or password are not supported.")
    host = clean_host(parts.hostname)
    path = urllib.parse.quote(parts.path or "/", safe="/%:@!$&'()*+,;=~-._")
    query = urllib.parse.quote(parts.query, safe="/%:@!$&'()*+,;=~-._?")
    return parts.scheme, host, port or (443 if parts.scheme == "https" else 80), path + (f"?{query}" if query else "")


def normal_url(url):
    """The address in one standard spelling. https:// is added when the scheme is missing."""
    url = (url or "").strip()
    if "://" not in url:
        url = "https://" + url
    scheme, host, port, path = parse_url(url)
    shown = f"[{host}]" if ":" in host else host
    default = 443 if scheme == "https" else 80
    return f"{scheme}://{shown}{'' if port == default else f':{port}'}{path}"


class _Connection(http.client.HTTPConnection):
    """http.client closes the socket as soon as the headers are in; we still need it for the time limits."""

    def close(self):
        pass


def cut(sock):
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


class Response:
    def __init__(self, status, headers, body, url, ttfb_ms, total_ms, truncated):
        self.status, self.headers, self.body, self.url = status, headers, body, url
        self.ttfb_ms, self.total_ms, self.truncated = ttfb_ms, total_ms, truncated

    def text(self):
        return self.body.decode("utf-8", "replace")


def fetch(url, method="GET", headers=None, data=None, timeout=20, max_bytes=3_000_000, redirects=5):
    """HTTP request with a total time limit. Raises NetError."""
    started = time.monotonic()
    deadline = started + timeout
    send = {"User-Agent": UA, "Accept": "*/*", "Accept-Encoding": "identity", "Connection": "close", **(headers or {})}
    first_host = None
    for _ in range(redirects + 1):
        scheme, host, port, path = parse_url(url)
        first_host = first_host or (scheme, host, port)
        if (scheme, host, port) != first_host:     # never pass credentials on to another host
            send = {k: v for k, v in send.items() if k.lower() not in ("authorization", "x-swb-sig", "x-swb-time")}
        sock = guard = None
        try:
            left = deadline - time.monotonic()
            if left <= 0:
                raise NetError("Connection timed out")
            sock = connect(host, port, left)
            if scheme == "https":
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
            con = _Connection(host, port, timeout=timeout)
            if scheme == "https":
                con.default_port = 443              # keeps ":443" out of the Host header
            con.sock = sock
            sock.settimeout(max(deadline - time.monotonic(), 0.1))
            # a server that sends one byte at a time would never hit the socket timeout, so cut it off
            guard = threading.Timer(max(deadline - time.monotonic(), 0.1), cut, (sock,))
            guard.daemon = True
            guard.start()
            con.request(method, path, body=data, headers=send)
            answer = con.getresponse()
            ttfb = (time.monotonic() - started) * 1000
            got = {k.lower(): v for k, v in answer.getheaders()}
            if answer.status in (301, 302, 303, 307, 308) and got.get("location") and redirects:
                url = urllib.parse.urljoin(url, got["location"])
                if answer.status == 303 or (answer.status in (301, 302) and method == "POST"):
                    method, data = "GET", None
                    send.pop("Content-Type", None)
                continue
            body, truncated = b"", False
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise NetError("The page took too long to load")
                sock.settimeout(left)
                chunk = answer.read1(65536)
                if not chunk:
                    if time.monotonic() >= deadline:
                        raise NetError("The page took too long to load")
                    break
                body += chunk
                if len(body) >= max_bytes:
                    truncated = True
                    break
            return Response(answer.status, got, body, url, ttfb, (time.monotonic() - started) * 1000, truncated)
        except (OSError, http.client.HTTPException) as e:
            raise NetError("Connection timed out" if time.monotonic() >= deadline else describe(e)) from None
        finally:
            if guard is not None:
                guard.cancel()
            if sock is not None:
                sock.close()
    raise NetError("Too many redirects")


def tls_days_left(host, port=443, timeout=15):
    """Days until the certificate expires, or None when it cannot be read."""
    try:
        with connect(host, port, timeout) as raw:
            with ssl.create_default_context().wrap_socket(raw, server_hostname=host) as tls:
                return int((ssl.cert_time_to_seconds(tls.getpeercert()["notAfter"]) - time.time()) // 86400)
    except (OSError, NetError, KeyError, ValueError):
        return None


def online(targets=None):
    """True when this server itself has internet. Used before blaming a website."""
    if targets is None:
        targets = os.environ.get("SWB_ONLINE_CHECK", "1.1.1.1:443,8.8.8.8:53,9.9.9.9:53")
    targets = [t.strip() for t in targets.split(",") if t.strip()]
    if not targets:
        return True
    for target in targets:
        host, _, port = target.rpartition(":")
        try:
            socket.create_connection((host, int(port)), timeout=4).close()
            return True
        except (OSError, ValueError):
            continue
    return False
