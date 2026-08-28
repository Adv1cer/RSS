import json
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from resolver import GoogleNewsResolver
import server as api_server


OLD_GOOGLE_URL = (
    "https://news.google.com/__i/rss/rd/articles/"
    "CBMiSGh0dHBzOi8vdGVjaGNydW5jaC5jb20vMjAyMi8xMC8yNy9u"
    "ZXcteW9yay1wb3N0LWhhY2tlZC1vZmZlbnNpdmUtdHdlZXRzL9IBAA?oc=5"
)
OLD_SOURCE_URL = "https://techcrunch.com/2022/10/27/new-york-post-hacked-offensive-tweets/"


class FakeResolver(GoogleNewsResolver):
    def __init__(self):
        super().__init__(request_delay=0)
        self.responses = []

    def _request(self, *args, **kwargs):
        if not self.responses:
            raise AssertionError("Unexpected network request")
        return self.responses.pop(0)


class ResolverTests(unittest.TestCase):
    def test_old_url_decodes_offline(self):
        resolver = GoogleNewsResolver(request_delay=0)
        result = resolver.decode(OLD_GOOGLE_URL)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["source_url"], OLD_SOURCE_URL)
        self.assertEqual(result["method"], "offline")

    def test_non_google_url_passes_through(self):
        resolver = GoogleNewsResolver(request_delay=0)
        result = resolver.decode("https://example.com/news/1")
        self.assertEqual(result["method"], "passthrough")
        self.assertEqual(result["source_url"], "https://example.com/news/1")

    def test_parse_batchexecute(self):
        inner = json.dumps(["garturlres", "https://example.com/article"])
        response = ")]}'\n\n" + json.dumps([["wrb.fr", "Fbv4je", inner]])
        self.assertEqual(
            GoogleNewsResolver._parse_batchexecute(response),
            "https://example.com/article",
        )

    def test_current_url_uses_online_protocol(self):
        resolver = FakeResolver()
        resolver.responses = [
            '<c-wiz><div jscontroller="x" data-n-a-sg="sig" data-n-a-ts="123"></div></c-wiz>',
            ")]}'\n\n"
            + json.dumps(
                [["wrb.fr", "Fbv4je", json.dumps(["garturlres", "https://example.org/current"])]]
            ),
        ]
        result = resolver.decode("https://news.google.com/rss/articles/AU_yqL-test?oc=5")
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["source_url"], "https://example.org/current")
        self.assertEqual(result["method"], "batchexecute")

    def test_search_resolves_rss_and_keeps_metadata(self):
        resolver = FakeResolver()
        resolver.responses = [
            f"""<?xml version="1.0" encoding="UTF-8"?>
            <rss><channel><item>
              <title>Example title</title>
              <link>{OLD_GOOGLE_URL.replace('&', '&amp;')}</link>
              <pubDate>Wed, 27 Oct 2022 12:00:00 GMT</pubDate>
              <source url="https://techcrunch.com">TechCrunch</source>
            </item></channel></rss>"""
        ]
        result = resolver.search_and_resolve(query="AI", max_items=1)
        self.assertEqual(result["resolved_count"], 1)
        self.assertEqual(result["items"][0]["publisher"], "TechCrunch")
        self.assertEqual(result["source_urls"], [OLD_SOURCE_URL])


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.previous_api_key = api_server.API_KEY
        api_server.API_KEY = "test-key"
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), api_server.Handler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.httpd.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=2)
        api_server.API_KEY = cls.previous_api_key

    def request_json(self, path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers={
                "Authorization": "Bearer test-key",
                "Content-Type": "application/json",
            },
            method="POST" if payload is not None else "GET",
        )
        with urllib.request.urlopen(request, timeout=3) as response:
            return response.status, json.load(response)

    def test_health_endpoint(self):
        status, body = self.request_json("/health")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"status": "ok"})

    def test_decode_endpoint(self):
        status, body = self.request_json("/v1/decode", {"url": OLD_GOOGLE_URL})
        self.assertEqual(status, 200)
        self.assertEqual(body["source_urls"], [OLD_SOURCE_URL])


if __name__ == "__main__":
    unittest.main()
