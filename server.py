"""Zero-dependency HTTP API for Google News URL resolution."""

from __future__ import annotations

import hmac
import json
import os
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from resolver import GoogleNewsResolver, ResolverError
from scraper import scrape


HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8080"))
API_KEY = os.getenv("API_KEY", "")
MAX_BODY_BYTES = 1_000_000
RESOLVER = GoogleNewsResolver()


class Handler(BaseHTTPRequestHandler):
    server_version = "GoogleNewsResolver/1.0"

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        if not API_KEY:
            return True
        supplied = self.headers.get("Authorization", "")
        expected = f"Bearer {API_KEY}"
        return hmac.compare_digest(supplied, expected)

    def _read_json(self) -> dict[str, Any]:
        content_type = self.headers.get_content_type()
        if content_type != "application/json":
            raise ResolverError("Content-Type must be application/json")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ResolverError("Invalid Content-Length") from exc
        if length <= 0 or length > MAX_BODY_BYTES:
            raise ResolverError("Request body must be between 1 byte and 1 MB")
        try:
            payload = json.loads(self.rfile.read(length))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ResolverError("Request body is not valid JSON") from exc
        if not isinstance(payload, dict):
            raise ResolverError("JSON body must be an object")
        return payload

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/") == "/health":
            self._json(HTTPStatus.OK, {"status": "ok"})
            return
        self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._authorized():
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "Unauthorized"})
            return
        try:
            payload = self._read_json()
            path = self.path.rstrip("/")
            if path == "/v1/decode":
                urls = payload.get("urls")
                if urls is None and payload.get("url") is not None:
                    urls = [payload["url"]]
                if not isinstance(urls, list) or not all(isinstance(url, str) for url in urls):
                    raise ResolverError("Provide url as a string or urls as an array of strings")
                results = RESOLVER.decode_many(urls)
                success = [result["source_url"] for result in results if result["status"] == "success"]
                self._json(
                    HTTPStatus.OK,
                    {
                        "status": "complete" if len(success) == len(results) else "partial",
                        "requested_count": len(results),
                        "resolved_count": len(success),
                        "source_urls": success,
                        "items": results,
                    },
                )
                return

            if path == "/v1/search":
                result = RESOLVER.search_and_resolve(
                    query=payload.get("query", ""),
                    country=payload.get("country", "TH"),
                    language=payload.get("language", "th"),
                    lookback_days=int(payload.get("lookback_days", 3)),
                    max_items=int(payload.get("max_items", 20)),
                )
                self._json(HTTPStatus.OK, result)
                return

            if path == "/v1/scrape":
                self._json(HTTPStatus.OK, scrape(payload))
                return

            self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
        except (re.error, ResolverError, TypeError, ValueError) as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception:
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Internal server error"})

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{self.address_string()} - {fmt % args}")


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Google News Resolver listening on http://{HOST}:{PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
