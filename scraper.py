"""Zero-dependency breadth-first web scraper with per-request settings."""

from __future__ import annotations

import ipaddress
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from html.parser import HTMLParser
from typing import Any

from resolver import USER_AGENT, ResolverError

LIMITS = {"max_depth": 5, "max_pages": 200, "timeout": 60, "max_chars": 200_000}
MAX_BYTES = 5_000_000
SKIP_TAGS = {"script", "style", "noscript", "template", "svg", "head"}


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.links: list[str] = []
        self.text: list[str] = []
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in SKIP_TAGS:
            self._skip += 1
        if tag == "title":
            self._in_title = True
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)

    def handle_endtag(self, tag: str) -> None:
        if tag in SKIP_TAGS and self._skip:
            self._skip -= 1
        if tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        elif not self._skip and data.strip():
            self.text.append(data.strip())


def _check_public(url: str) -> None:
    """Block SSRF: only http(s) to public IPs."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ResolverError(f"Only http(s) URLs are allowed: {url}")
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or 443)
    except socket.gaierror as exc:
        raise ResolverError(f"Cannot resolve host: {parts.hostname}") from exc
    for info in infos:
        if not ipaddress.ip_address(info[4][0].split("%")[0]).is_global:
            raise ResolverError(f"Host resolves to a non-public address: {parts.hostname}")


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        _check_public(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SafeRedirect)


def _setting(payload: dict[str, Any], key: str, default: int) -> int:
    value = int(payload.get(key, default))
    if not 0 <= value <= LIMITS[key]:
        raise ResolverError(f"{key} must be between 0 and {LIMITS[key]}")
    return value


def _fetch(url: str, timeout: int, headers: dict[str, str]) -> tuple[str, str]:
    _check_public(url)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **headers})
    with _OPENER.open(req, timeout=timeout) as resp:
        if "html" not in resp.headers.get_content_type():
            raise ResolverError(f"Not HTML: {resp.headers.get_content_type()}")
        raw = resp.read(MAX_BYTES)
        return resp.geturl(), raw.decode(resp.headers.get_content_charset() or "utf-8", "replace")


def scrape(payload: dict[str, Any]) -> dict[str, Any]:
    urls = payload.get("urls") or ([payload["url"]] if payload.get("url") else None)
    if not isinstance(urls, list) or not urls or not all(isinstance(u, str) for u in urls):
        raise ResolverError("Provide url as a string or urls as an array of strings")
    max_depth = _setting(payload, "max_depth", 0)
    max_pages = _setting(payload, "max_pages", 10)
    timeout = _setting(payload, "timeout", 15) or 15
    max_chars = _setting(payload, "max_chars", 20_000)
    delay = max(0.0, min(float(payload.get("delay_seconds", 0.5)), 10.0))
    same_domain = bool(payload.get("same_domain", True))
    include_links = bool(payload.get("include_links", False))
    headers = payload.get("headers") or {}
    if not isinstance(headers, dict) or not all(isinstance(v, str) for v in headers.values()):
        raise ResolverError("headers must be an object of strings")
    include = [re.compile(p) for p in payload.get("include_patterns", [])]
    exclude = [re.compile(p) for p in payload.get("exclude_patterns", [])]

    roots = {urllib.parse.urlsplit(u).hostname for u in urls}
    queue = deque((u, 0) for u in urls)
    seen = set(urls)
    items: list[dict[str, Any]] = []

    # ponytail: sequential crawl, add a thread pool if large crawls get slow
    while queue and len(items) < max_pages:
        url, depth = queue.popleft()
        if items:
            time.sleep(delay)
        try:
            final_url, body = _fetch(url, timeout, headers)
        except (ResolverError, urllib.error.URLError, OSError, ValueError) as exc:
            items.append({"url": url, "depth": depth, "status": "error", "error": str(exc)})
            continue
        parser = _PageParser()
        parser.feed(body)
        text = "\n".join(parser.text)
        links = []
        for href in parser.links:
            link = urllib.parse.urldefrag(urllib.parse.urljoin(final_url, href))[0]
            if link.startswith(("http://", "https://")):
                links.append(link)
        item = {
            "url": url,
            "final_url": final_url,
            "depth": depth,
            "status": "success",
            "title": parser.title.strip(),
            "text": text[:max_chars],
            "truncated": len(text) > max_chars,
        }
        if include_links:
            item["links"] = list(dict.fromkeys(links))
        items.append(item)
        if depth >= max_depth:
            continue
        for link in links:
            if link in seen:
                continue
            if same_domain and urllib.parse.urlsplit(link).hostname not in roots:
                continue
            if include and not any(p.search(link) for p in include):
                continue
            if any(p.search(link) for p in exclude):
                continue
            seen.add(link)
            queue.append((link, depth + 1))

    ok = sum(1 for i in items if i["status"] == "success")
    return {
        "status": "complete" if ok == len(items) else "partial",
        "page_count": len(items),
        "success_count": ok,
        "items": items,
    }


if __name__ == "__main__":
    p = _PageParser()
    p.feed("<html><head><title>T</title><script>x</script></head><body><p>Hi</p><a href='/a'>A</a></body></html>")
    assert p.title == "T" and p.text == ["Hi", "A"] and p.links == ["/a"], (p.title, p.text, p.links)
    for bad in ("http://127.0.0.1/", "http://10.0.0.1/", "file:///etc/passwd"):
        try:
            _check_public(bad)
            raise AssertionError(bad)
        except ResolverError:
            pass
    print("ok")
