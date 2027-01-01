"""Broken links: once a week this walks through a website like a very patient visitor.

It is gentle: one page at a time, with a pause after each, and never more than a fixed number of pages. A link only counts
as broken when it failed on two different days. Many big websites refuse every program, so a refusal is no proof of
anything: those links are listed as "could not be checked"."""
import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser

from . import net

PAGES, LINKS, SECONDS = 100, 1000, 15 * 60      # the most for one website
PAGE_BYTES, FILE_BYTES = 1_500_000, 4000        # of a file only the beginning is needed
SOURCES, STORED = 5, 200                        # pages remembered per link, links remembered per website
REFUSALS = 3                                    # after so many a server is left alone
DAYS = 2                                        # different days a link must fail on
PARTS, PARTS_SECONDS = 60, 120                  # style and script files of one website, and the time for all of them
# addresses that do something when they are opened, or that only make sense in a browser
ACTIONS = re.compile(r"log-?out|sign-?out|wp-login|/wp-admin|/xmlrpc|add-to-cart|remove_item|unsubscribe|delete|/cdn-cgi/|/feed/?$", re.I)
PLAIN = {"p", "page_id", "cat", "tag", "paged", "page", "lang", "post_type", "product", "id"}      # parts after the ? that only choose a page
FILE = re.compile(r"\.(?!html?$|php$|aspx?$)[a-z0-9]{2,5}$", re.I)
WRONG = ("DNS:", "Connection refused", "That ", "The address must", "SSL certificate problem: certificate has expired", "SSL certificate problem: Hostname mismatch",
         "SSL certificate problem: IP address mismatch", "SSL certificate problem: self-signed")


class Page(HTMLParser):
    """The links and forms of one page."""

    def __init__(self, url, text):
        super().__init__()
        self.base, self.links, self.parts, self.form, self._fields = url, {}, [], False, None
        try:
            self.feed(text)
            self.close()
        except AssertionError:
            pass            # broken HTML: what was found so far is good enough

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in reversed(attrs)}        # the first one counts, as in a browser
        if tag == "base" and a.get("href"):
            self.base = self._join(a["href"]) or self.base
        elif tag in ("a", "area") and "sponsored" not in a.get("rel", "").lower().split():      # a visit there could count as a paid click
            self._add(a.get("href"), False)
        elif tag in ("img", "script", "iframe"):
            # LiteSpeed Cache loads delayed scripts from data-src
            delayed = tag == "script" and a.get("type", "").lower() == "litespeed/javascript"
            self._add(a.get("src") or (a.get("data-src") if delayed else ""), True, tag == "script")
        elif tag == "link" and (rel := {"stylesheet", "icon"} & set(a.get("rel", "").lower().split())):
            self._add(a.get("href"), True, "stylesheet" in rel)
        elif tag == "form":
            self._fields = 0
        elif self._fields is not None and tag in ("textarea", "input"):
            # a message box, or at least three fields to type in: a search, login or newsletter form has fewer
            self._fields += 3 if tag == "textarea" and a.get("name") != "comment" else a.get("type", "text").lower() in ("text", "email", "tel") if tag == "input" else 0
            self.form = self.form or self._fields >= 3

    def handle_endtag(self, tag):
        if tag == "form":
            self._fields = None

    def _join(self, address):
        if re.fullmatch(r"\s*https?:/*\s*", address, re.I):
            return "http://"        # somebody forgot to fill it in
        try:
            return urllib.parse.urldefrag(urllib.parse.urljoin(self.base, address.strip()))[0]
        except ValueError:
            return address.strip()

    def _add(self, address, file, part=False):
        address = (address or "").strip()
        if not address or address[0] == "#" or re.match(r"(?!https?:)[a-z][a-z0-9+.-]*:", address, re.I):
            return          # an anchor, or mailto:, tel:, data: and so on
        address = self._join(address)
        if len(address) <= 2000:
            self.links.setdefault(address, file)
            if part and address not in self.parts:
                self.parts.append(address)


def has_form(url):
    """(is there a contact form?, what is wrong). None when the page could not be opened."""
    try:
        r = net.fetch(url, timeout=30)
    except net.NetError as e:
        return None, str(e)
    if r.status >= 400:
        return None, f"HTTP {r.status}"
    return Page(r.url, r.text()).form, ""


def files(pages, old, stop=None):
    """The style and script files these pages need, only those on the same website: {"files": how many, "bad": {file: {"why", "page"}}}.
    `old`: files that failed before. They stay when nothing new is known about them. None when no page opened."""
    public, end = _public(pages[0]), time.monotonic() + PARTS_SECONDS
    needed, opened, bad, looked = {}, set(), {}, set()

    def load(url, most):
        # a page must never lead this monitor into its own private network
        with net.public_only(public):
            return net.fetch(url, timeout=20, max_bytes=most)
    for page in pages:
        if time.monotonic() > end or (stop and stop.is_set()):
            break
        try:
            r = load(page, PAGE_BYTES)
        except net.NetError:
            continue            # other checks tell about pages that do not open
        if r.status >= 400 or _site(r.url) != _site(page):
            continue
        opened.add(page)
        for file in Page(r.url, r.text()).parts:
            if _site(file) == _site(page):
                needed.setdefault(file, page)
    if not opened:
        return None
    for file, page in list(needed.items())[:PARTS]:
        if time.monotonic() > end or (stop and stop.is_set()):
            break
        status, error = 0, ""
        try:
            status = load(file, FILE_BYTES).status
        except net.NetError as e:
            error = str(e)
        looked.add(file)
        if judge(status, error, True) == "bad":
            bad[file] = {"why": error or f"HTTP {status}", "page": page}
    for file, b in old.items():
        if file not in looked and b["page"] in pages and (file in needed or b["page"] not in opened):
            bad[file] = b
    return {"files": len(needed), "bad": bad}


def missing(bad):
    return f"{len(bad)} style or script file{'s do' if len(bad) != 1 else ' does'} not load, so pages can look broken or not work"


def _site(url):
    """What makes two addresses the same website. None when the address is not valid."""
    try:
        _, host, port, _ = net.parse_url(url)
    except net.NetError:
        return None
    return host.removeprefix("www."), 0 if port in (80, 443) else port


def _public(url):
    try:
        with net.public_only():
            net.resolve(*net.parse_url(url)[1:3])
        return True
    except net.NetError:
        return False


def judge(status, error, own):
    """"ok", "bad" or "unsure" for one answer."""
    if error:
        return "bad" if own or error.startswith(WRONG) else "unsure"
    if status < 400:
        return "ok"
    if status in (404, 410) or (500 <= status < 600 and (own or status != 503)):     # shops and firewalls send 503 to programs
        return "bad"
    return "unsure"


class Walk:
    """One visit. `old`: links that failed before, {address: {"why", "first", "last", "days", "pages"}}."""

    def __init__(self, url, old, today, pause=0.3, stop=None):
        self.url, self.old, self.today, self.pause, self.stop = url, old, today, pause, stop
        self.home, self.public = _site(url), _public(url)
        self.end = time.monotonic() + SECONDS
        self.found, self.verdicts, self.seen, self.refused, self.only = {}, {}, set(), {}, None
        self.count, self.cut = 0, False

    def over(self):
        if time.monotonic() < self.end and not (self.stop and self.stop.is_set()):
            return False
        self.cut = True         # something was left out
        return True

    def _look(self, url, own, most):
        """Open one address and note what came back."""
        site = _site(url)
        if self.refused.get(site, 0) >= REFUSALS:
            self.verdicts[url] = ("unsure", "The server refused earlier requests")
            return None
        answer, error = None, ""
        try:
            # a link must never lead into the private network of this monitor, whatever a website says
            with net.public_only(self.public or not own):
                answer = net.fetch(url, timeout=20, max_bytes=most)
        except net.NetError as e:
            error = str(e)
        verdict = judge(answer.status if answer else 0, error, own)
        if "is on a private network" in error:
            verdict, error = ("bad" if self.public else "unsure"), "Leads into a private network"
        if answer and answer.status in (403, 429):
            self.refused[site] = self.refused.get(site, 0) + 1
        self.verdicts[url] = (verdict, error or f"HTTP {answer.status}")
        rest = min(max(answer.total_ms / 1000, self.pause), 3) if answer else self.pause        # the server is idle at least half of the time
        time.sleep(rest if self.pause else 0)
        return answer

    def _read(self, url):
        """Open a page of this website and collect what it links to."""
        r = self._look(url, True, PAGE_BYTES)
        if not r or r.status >= 400 or "html" not in r.headers.get("content-type", "html") or _site(r.url) != self.home:
            return []
        self.seen |= {url, urllib.parse.urldefrag(r.url)[0]}
        fresh = []
        for link, file in Page(r.url, r.text()).links.items():
            parts = urllib.parse.urlsplit(link) if _site(link) == self.home else None
            if parts and (ACTIONS.search(link) or (parts.query and not file and not FILE.search(parts.path) and not set(urllib.parse.parse_qs(parts.query, True)) <= PLAIN)):
                continue
            if self.only is not None and link not in self.only:
                continue
            if link not in self.found:
                if len(self.found) >= LINKS:
                    self.cut = True
                    continue
                self.found[link] = {"pages": [], "page": bool(parts) and not file and not FILE.search(parts.path)}
                fresh.append(link)
            if url not in self.found[link]["pages"] and len(self.found[link]["pages"]) < SOURCES:
                self.found[link]["pages"].append(url)
        return fresh

    def everything(self):
        """Follow all links from the homepage. False when even that did not open."""
        waiting = [self.url]
        while waiting and not self.over():
            url = waiting.pop(0)
            if url in self.seen:
                continue
            if self.count >= PAGES:
                self.cut = True
                break
            fresh = self._read(url)
            if not self.count and url not in self.seen:
                return False
            self.count += url in self.seen
            waiting += [u for u in fresh if self.found[u]["page"]]
        self._check([u for u in self.found if u not in self.verdicts and u not in self.seen and not (self.cut and self.found[u]["page"])])
        return self.count > 0

    def again(self):
        """Only look at the links that failed before: are they still there, and do they still fail?"""
        self.only = set(self.old)
        for url in list(dict.fromkeys(p for entry in self.old.values() for p in entry["pages"]))[:PAGES]:
            if not self.over():
                self._read(url)
        self._check([u for u in self.found if u not in self.verdicts])

    def _check(self, links):
        own, other = [], {}
        for link in links:
            site = _site(link)
            own.append(link) if site == self.home else other.setdefault(site, []).append(link)

        def one_after_the_other(items, ours):
            for link in items:
                if self.over():
                    return
                self._look(link, ours, FILE_BYTES)
                if not ours and self.pause and len(items) > 1:
                    time.sleep(1)
        one_after_the_other(own, True)
        with ThreadPoolExecutor(4, "link") as pool:
            list(pool.map(lambda items: one_after_the_other(items, False), other.values()))

    def result(self):
        """(links that failed, links nobody can check)"""
        bad, unsure = {}, []
        for link, f in self.found.items():
            verdict, why = self.verdicts.get(link, (None, ""))
            before = self.old.get(link)
            if verdict == "bad":
                bad[link] = {"why": why, "first": before["first"] if before else self.today, "last": self.today, "days": before["days"] + (before["last"] != self.today) if before else 1, "pages": f["pages"]}
            elif verdict == "unsure":
                unsure.append([link, why, f["pages"][0]])
            elif verdict is None and before:
                bad[link] = before
        for link, before in self.old.items():       # its page was not opened this time, so nothing new is known
            if link not in self.found and (self.cut or not any(p in self.seen or self.verdicts.get(p, ("",))[0] == "bad" for p in before["pages"])):
                bad[link] = before
        return dict(list(bad.items())[:STORED]), unsure[:STORED]


def inspect(url, old, now, today, full=True, pause=0.3, stop=None):
    """What is stored about the links of a website, or None when it did not open. `old`: what was stored before."""
    walk = Walk(url, (old or {}).get("bad", {}), today, pause, stop)
    if not full:
        walk.again()
        bad, _ = walk.result()
        return {**old, "bad": bad}
    if not walk.everything():
        return None
    bad, unsure = walk.result()
    return {"full": now, "pages": walk.count, "links": sum(link in walk.verdicts for link in walk.found), "cut": walk.cut, "bad": bad, "unsure": unsure}


def summary(data):
    """The numbers for the daily record."""
    broken = sum(b["days"] >= DAYS for b in data["bad"].values())
    return {"broken": broken, "once": len(data["bad"]) - broken, "unsure": len(data["unsure"]), "pages": data["pages"], "links": data["links"], "cut": data["cut"], "full": data["full"]}
