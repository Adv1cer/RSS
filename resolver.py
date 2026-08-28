"""Resolve Google News RSS article URLs to their original publisher URLs.

The old Google News URL format can be decoded locally.  The current format
requires a short exchange with Google News to obtain a signature/timestamp and
then a batchexecute call.  That protocol is undocumented and may change.
"""

from __future__ import annotations

import base64
import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
GOOGLE_HOST = "news.google.com"
BATCHEXECUTE_URL = "https://news.google.com/_/DotsSplashUi/data/batchexecute"
MAX_BATCH_SIZE = 50


class ResolverError(RuntimeError):
    """A Google News URL could not be resolved."""


@dataclass(frozen=True)
class CacheEntry:
    source_url: str
    method: str
    expires_at: float


class GoogleNewsResolver:
    def __init__(
        self,
        *,
        timeout: float | None = None,
        workers: int | None = None,
        cache_ttl: int | None = None,
        request_delay: float | None = None,
        proxy_url: str | None = None,
    ) -> None:
        self.timeout = timeout or float(os.getenv("HTTP_TIMEOUT_SECONDS", "15"))
        self.workers = max(1, min(workers or int(os.getenv("DECODE_WORKERS", "2")), 4))
        self.cache_ttl = cache_ttl or int(os.getenv("CACHE_TTL_SECONDS", "21600"))
        self.request_delay = (
            request_delay
            if request_delay is not None
            else float(os.getenv("GOOGLE_REQUEST_DELAY_SECONDS", "0.25"))
        )
        self.proxy_url = proxy_url or os.getenv("PROXY_URL")
        self._cache: dict[str, CacheEntry] = {}
        self._cache_lock = threading.Lock()
        self._request_lock = threading.Lock()
        self._last_request_at = 0.0

        handlers: list[urllib.request.BaseHandler] = []
        if self.proxy_url:
            handlers.append(
                urllib.request.ProxyHandler(
                    {"http": self.proxy_url, "https": self.proxy_url}
                )
            )
        self._opener = urllib.request.build_opener(*handlers)

    @staticmethod
    def _validate_http_url(value: str) -> urllib.parse.SplitResult:
        if not isinstance(value, str) or len(value) > 8192:
            raise ResolverError("URL must be a string no longer than 8192 characters")
        parsed = urllib.parse.urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ResolverError("URL must be an absolute HTTP or HTTPS URL")
        return parsed

    @staticmethod
    def _article_id(source_url: str) -> str | None:
        parsed = GoogleNewsResolver._validate_http_url(source_url)
        if parsed.hostname.lower().rstrip(".") != GOOGLE_HOST:
            return None
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) < 2 or parts[-2] not in {"articles", "read"}:
            raise ResolverError("Unsupported Google News URL path")
        article_id = parts[-1]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", article_id):
            raise ResolverError("Invalid Google News article identifier")
        return article_id

    @staticmethod
    def _read_varint(data: bytes, offset: int = 0) -> tuple[int, int]:
        value = 0
        shift = 0
        for index in range(offset, min(len(data), offset + 10)):
            byte = data[index]
            value |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return value, index + 1
            shift += 7
        raise ResolverError("Invalid protobuf length prefix")

    @classmethod
    def _try_offline_decode(cls, article_id: str) -> str | None:
        try:
            padded = article_id + "=" * (-len(article_id) % 4)
            data = base64.urlsafe_b64decode(padded)
        except Exception:
            return None

        prefix = bytes((0x08, 0x13, 0x22))
        suffix = bytes((0xD2, 0x01, 0x00))
        if data.startswith(prefix):
            data = data[len(prefix) :]
        if data.endswith(suffix):
            data = data[: -len(suffix)]

        try:
            length, start = cls._read_varint(data)
            candidate = data[start : start + length].decode("utf-8")
            parsed = cls._validate_http_url(candidate)
            if parsed.hostname:
                return candidate
        except (ResolverError, UnicodeDecodeError):
            pass

        # Some older records contain the URL after another protobuf field.
        match = re.search(rb"https?://[^\x00-\x20\"']+", data)
        if match:
            try:
                candidate = match.group(0).decode("utf-8")
                cls._validate_http_url(candidate)
                return candidate
            except (ResolverError, UnicodeDecodeError):
                return None
        return None

    def _throttle(self) -> None:
        if self.request_delay <= 0:
            return
        with self._request_lock:
            remaining = self.request_delay - (time.monotonic() - self._last_request_at)
            if remaining > 0:
                time.sleep(remaining)
            self._last_request_at = time.monotonic()

    def _request(
        self,
        url: str,
        *,
        method: str = "GET",
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> str:
        request_headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
        if headers:
            request_headers.update(headers)
        request = urllib.request.Request(
            url, data=data, headers=request_headers, method=method
        )

        last_error: Exception | None = None
        for attempt in range(3):
            self._throttle()
            try:
                with self._opener.open(request, timeout=self.timeout) as response:
                    charset = response.headers.get_content_charset() or "utf-8"
                    return response.read().decode(charset, errors="replace")
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code != 429 and not 500 <= exc.code < 600:
                    break
                retry_after = exc.headers.get("Retry-After")
                delay = min(float(retry_after), 30.0) if retry_after and retry_after.isdigit() else 2**attempt
                time.sleep(delay)
            except (urllib.error.URLError, TimeoutError) as exc:
                last_error = exc
                time.sleep(2**attempt)
        raise ResolverError(f"Google request failed: {last_error}")

    def _get_decoding_params(self, article_id: str) -> tuple[str, str]:
        errors: list[str] = []
        for path in ("articles", "rss/articles"):
            url = f"https://{GOOGLE_HOST}/{path}/{article_id}"
            try:
                page = self._request(url)
                signature_match = re.search(r'data-n-a-sg=["\']([^"\']+)', page)
                timestamp_match = re.search(r'data-n-a-ts=["\']([^"\']+)', page)
                if signature_match and timestamp_match:
                    return (
                        html.unescape(signature_match.group(1)),
                        html.unescape(timestamp_match.group(1)),
                    )
                errors.append(f"{path}: decoding attributes not found")
            except ResolverError as exc:
                errors.append(f"{path}: {exc}")
        raise ResolverError("; ".join(errors))

    @classmethod
    def _find_gart_url(cls, node: Any) -> str | None:
        if isinstance(node, list):
            if len(node) >= 2 and node[0] == "garturlres" and isinstance(node[1], str):
                try:
                    cls._validate_http_url(node[1])
                    return node[1]
                except ResolverError:
                    return None
            for child in node:
                found = cls._find_gart_url(child)
                if found:
                    return found
        elif isinstance(node, dict):
            for child in node.values():
                found = cls._find_gart_url(child)
                if found:
                    return found
        elif isinstance(node, str) and "garturlres" in node:
            try:
                return cls._find_gart_url(json.loads(node))
            except json.JSONDecodeError:
                return None
        return None

    @classmethod
    def _parse_batchexecute(cls, response_text: str) -> str:
        cleaned = response_text.lstrip()
        if cleaned.startswith(")]}'"):
            cleaned = cleaned[4:].lstrip("\r\n")

        candidates = [cleaned]
        candidates.extend(part for part in re.split(r"\r?\n\r?\n", cleaned) if part.strip())
        for candidate in candidates:
            try:
                parsed = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            found = cls._find_gart_url(parsed)
            if found:
                return found
        raise ResolverError("Google batchexecute response did not contain a source URL")

    def _decode_online(self, article_id: str, signature: str, timestamp: str) -> str:
        try:
            timestamp_number = int(timestamp)
        except ValueError as exc:
            raise ResolverError("Google returned an invalid decoding timestamp") from exc
        inner_request = json.dumps(
            [
                "garturlreq",
                [
                    [
                        "X",
                        "X",
                        ["X", "X"],
                        None,
                        None,
                        1,
                        1,
                        "US:en",
                        None,
                        1,
                        None,
                        None,
                        None,
                        None,
                        None,
                        0,
                        1,
                    ],
                    "X",
                    "X",
                    1,
                    [1, 1, 1],
                    1,
                    1,
                    None,
                    0,
                    0,
                    None,
                    0,
                ],
                article_id,
                timestamp_number,
                signature,
            ],
            separators=(",", ":"),
        )
        rpc = ["Fbv4je", inner_request, None, "generic"]
        body = urllib.parse.urlencode({"f.req": json.dumps([[rpc]])}).encode()
        response = self._request(
            f"{BATCHEXECUTE_URL}?rpcids=Fbv4je",
            method="POST",
            data=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                "Referer": "https://news.google.com/",
            },
        )
        return self._parse_batchexecute(response)

    def decode(self, source_url: str) -> dict[str, Any]:
        try:
            article_id = self._article_id(source_url)
            if article_id is None:
                return {
                    "status": "success",
                    "input_url": source_url,
                    "source_url": source_url,
                    "method": "passthrough",
                    "cached": False,
                }

            now = time.monotonic()
            with self._cache_lock:
                entry = self._cache.get(article_id)
                if entry and entry.expires_at > now:
                    return {
                        "status": "success",
                        "input_url": source_url,
                        "source_url": entry.source_url,
                        "method": entry.method,
                        "cached": True,
                    }

            resolved = self._try_offline_decode(article_id)
            method = "offline"
            if not resolved:
                signature, timestamp = self._get_decoding_params(article_id)
                resolved = self._decode_online(article_id, signature, timestamp)
                method = "batchexecute"

            parsed = self._validate_http_url(resolved)
            if parsed.hostname.lower().rstrip(".") == GOOGLE_HOST:
                raise ResolverError("Decoded URL still points to Google News")

            with self._cache_lock:
                self._cache[article_id] = CacheEntry(
                    source_url=resolved,
                    method=method,
                    expires_at=now + self.cache_ttl,
                )
            return {
                "status": "success",
                "input_url": source_url,
                "source_url": resolved,
                "method": method,
                "cached": False,
            }
        except Exception as exc:
            return {
                "status": "error",
                "input_url": source_url,
                "source_url": None,
                "error": str(exc),
            }

    def decode_many(self, urls: list[str]) -> list[dict[str, Any]]:
        if not urls or len(urls) > MAX_BATCH_SIZE:
            raise ResolverError(f"urls must contain between 1 and {MAX_BATCH_SIZE} items")
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            return list(pool.map(self.decode, urls))

    @staticmethod
    def _iso_pub_date(value: str | None) -> str | None:
        if not value:
            return None
        try:
            parsed = parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.isoformat()
        except (TypeError, ValueError):
            return value

    def search_and_resolve(
        self,
        *,
        query: str,
        country: str = "TH",
        language: str = "th",
        lookback_days: int = 3,
        max_items: int = 20,
    ) -> dict[str, Any]:
        query = query.strip()
        country = country.upper().strip()
        language = language.lower().strip()
        if not query or len(query) > 300:
            raise ResolverError("query must contain between 1 and 300 characters")
        if not re.fullmatch(r"[A-Z]{2}", country):
            raise ResolverError("country must be a two-letter country code")
        if not re.fullmatch(r"[a-z]{2}(?:-[a-z]{2})?", language):
            raise ResolverError("language must look like th, en, or en-us")
        if not 1 <= lookback_days <= 7:
            raise ResolverError("lookback_days must be between 1 and 7")
        if not 1 <= max_items <= MAX_BATCH_SIZE:
            raise ResolverError(f"max_items must be between 1 and {MAX_BATCH_SIZE}")

        language_base = language.split("-", 1)[0]
        hl = "en-US" if language_base == "en" else language_base
        search_query = query if re.search(r"\bwhen:\d+[hd]\b", query) else f"{query} when:{lookback_days}d"
        params = urllib.parse.urlencode(
            {
                "q": search_query,
                "hl": hl,
                "gl": country,
                "ceid": f"{country}:{language_base}",
            }
        )
        feed_url = f"https://{GOOGLE_HOST}/rss/search?{params}"
        xml_text = self._request(
            feed_url,
            headers={"Accept": "application/rss+xml, application/xml, text/xml"},
        )

        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError as exc:
            raise ResolverError(f"Google News returned invalid RSS: {exc}") from exc

        raw_items: list[dict[str, Any]] = []
        for item in root.findall(".//item")[:max_items]:
            google_url = (item.findtext("link") or "").strip()
            if not google_url:
                continue
            source = item.find("source")
            raw_items.append(
                {
                    "title": (item.findtext("title") or "").strip() or None,
                    "publisher": ((source.text or "").strip() if source is not None else None),
                    "publisher_url": (source.get("url") if source is not None else None),
                    "published_at": self._iso_pub_date(item.findtext("pubDate")),
                    "google_news_url": google_url,
                }
            )

        decoded = self.decode_many([item["google_news_url"] for item in raw_items]) if raw_items else []
        items: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        seen: set[str] = set()
        for raw, result in zip(raw_items, decoded):
            if result["status"] != "success" or not result.get("source_url"):
                errors.append(
                    {
                        "google_news_url": raw["google_news_url"],
                        "error": result.get("error", "Unknown decode error"),
                    }
                )
                continue
            source_url = result["source_url"]
            if source_url in seen:
                continue
            seen.add(source_url)
            items.append(
                {
                    **raw,
                    "source_url": source_url,
                    "decode_method": result["method"],
                }
            )

        return {
            "status": "complete" if len(items) == len(raw_items) else "partial",
            "query": query,
            "country": country,
            "language": language,
            "lookback_days": lookback_days,
            "requested_items": max_items,
            "rss_items_found": len(raw_items),
            "resolved_count": len(items),
            "failed_count": len(errors),
            "source_urls": [item["source_url"] for item in items],
            "items": items,
            "errors": errors,
        }
