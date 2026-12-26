import hashlib
import http.server
import ssl
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from estat_client import _http as fetch

FAST = {"backoff": 0, "timeout": 5}


class _Handler(http.server.BaseHTTPRequestHandler):
    # Tests register a handler per path in server.routes.
    def log_message(self, *args):
        pass

    def _route(self):
        return self.server.routes[self.path]

    def do_GET(self):
        self.server.hits[self.path] = self.server.hits.get(self.path, 0) + 1
        self._route()(self)

    def do_HEAD(self):
        self.server.hits[self.path] = self.server.hits.get(self.path, 0) + 1
        self._route()(self)


def _send(handler, status, body=b"", headers=None):
    handler.send_response(status)
    for key, value in (headers or {}).items():
        handler.send_header(key, value)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(body)


def _fail_then(status_sequence, body):
    """Answer with each status in turn, then 200 with body."""
    remaining = list(status_sequence)

    def route(handler):
        if remaining:
            _send(handler, remaining.pop(0))
        else:
            _send(handler, 200, body)

    return route


def _truncated_then(body):
    """Cut the first response short, then send the whole body."""
    state = {"calls": 0}

    def route(handler):
        state["calls"] += 1
        if state["calls"] == 1:
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body[: len(body) // 2])
            handler.wfile.flush()
            handler.close_connection = True
        else:
            _send(handler, 200, body)

    return route


class FetchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.server.routes = {}
        cls.server.hits = {}
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def route(self, path, handler):
        self.server.routes[path] = handler
        self.server.hits[path] = 0
        return self.base + path

    def test_retries_server_errors(self):
        url = self.route("/flaky", _fail_then([500, 503, 429], b"ok"))
        self.assertEqual(fetch.fetch(url, **FAST), b"ok")
        self.assertEqual(self.server.hits["/flaky"], 4)

    def test_gives_up_after_retries(self):
        url = self.route("/down", _fail_then([500] * 10, b"never"))
        with self.assertRaises(HTTPError):
            fetch.fetch(url, retries=2, **FAST)
        self.assertEqual(self.server.hits["/down"], 3)

    def test_does_not_retry_client_errors(self):
        url = self.route("/forbidden", _fail_then([403] * 10, b"never"))
        with self.assertRaises(HTTPError):
            fetch.fetch(url, **FAST)
        self.assertEqual(self.server.hits["/forbidden"], 1)

    def test_retries_extra_status_and_hides_url_behind_label(self):
        url = self.route("/window?key=secret", _fail_then([404], b"ok"))
        with self.assertLogs("estat_client", "WARNING") as logs:
            self.assertEqual(fetch.fetch(url, retry_status=(404,), label="window", **FAST), b"ok")
        self.assertNotIn("secret", logs.output[0])

    def test_retries_truncated_body(self):
        body = b"x" * 10_000
        url = self.route("/truncated", _truncated_then(body))
        self.assertEqual(fetch.fetch(url, **FAST), body)
        self.assertEqual(self.server.hits["/truncated"], 2)

    def test_retries_connection_refused(self):
        # Nothing listens on this port.
        with self.assertLogs("estat_client", "WARNING") as logs, self.assertRaises(OSError):
            fetch.fetch("http://127.0.0.1:9/", retries=2, **FAST)
        self.assertEqual(len(logs.records), 2)

    def test_does_not_retry_an_untrusted_certificate(self):
        error = URLError(ssl.SSLCertVerificationError("unable to get local issuer certificate"))
        with patch.object(fetch, "urlopen", side_effect=error) as urlopen, self.assertRaises(URLError):
            fetch.fetch("https://example.com/", **FAST)
        self.assertEqual(urlopen.call_count, 1)

def _conditional(body, etag):
    """Answer 304 when If-None-Match equals etag, else 200 with body."""

    def route(handler):
        if handler.headers.get("If-None-Match") == etag:
            _send(handler, 304)
        else:
            _send(handler, 200, body, {"ETag": etag, "Content-Type": "text/csv; charset=utf-8"})

    return route


class FetchFileTest(unittest.TestCase):
    setUpClass = FetchTest.__dict__["setUpClass"]
    tearDownClass = FetchTest.__dict__["tearDownClass"]
    route = FetchTest.route

    def test_records_source_file_row(self):
        url = self.route("/a.csv", _conditional(b"a,b\n", '"v1"'))
        with tempfile.TemporaryDirectory() as tmp:
            row = fetch.fetch_file(url, Path(tmp) / "a.csv", **FAST)
        self.assertEqual(row["sha256"], hashlib.sha256(b"a,b\n").hexdigest())
        self.assertEqual(row["bytes"], 4)
        self.assertEqual(row["media_type"], "text/csv")
        self.assertEqual(row["etag"], '"v1"')
        self.assertIsNone(row["last_modified"])

    def test_skips_download_when_unchanged(self):
        url = self.route("/b.csv", _conditional(b"x\n", '"v1"'))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "b.csv"
            first = fetch.fetch_file(url, path, **FAST)
            second = fetch.fetch_file(url, path, previous=first, **FAST)
        self.assertIs(second, first)
        self.assertEqual(self.server.hits["/b.csv"], 2)

    def test_creates_the_folder(self):
        url = self.route("/d.csv", _conditional(b"z\n", '"v1"'))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "data" / "2026" / "d.csv"
            fetch.fetch_file(url, path, **FAST)
            self.assertEqual(path.read_bytes(), b"z\n")
        self.assertEqual(self.server.hits["/d.csv"], 1)

    def test_downloads_when_file_is_missing(self):
        url = self.route("/c.csv", _conditional(b"y\n", '"v1"'))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.csv"
            first = fetch.fetch_file(url, path, **FAST)
            path.unlink()
            second = fetch.fetch_file(url, path, previous=first, **FAST)
            self.assertTrue(path.exists())
        self.assertEqual(second["sha256"], first["sha256"])


class ReplacingTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "out.ndjson"
        self.path.write_text("previous\n")

    def tearDown(self):
        self.dir.cleanup()

    def test_replaces_on_success(self):
        with fetch.replacing(self.path) as partial:
            partial.write_text("new\n")
        self.assertEqual(self.path.read_text(), "new\n")
        self.assertFalse(partial.exists())

    def test_keeps_previous_when_block_raises(self):
        with self.assertRaises(RuntimeError):
            with fetch.replacing(self.path) as partial:
                partial.write_text("")
                raise RuntimeError("0 rows")
        self.assertEqual(self.path.read_text(), "previous\n")
        self.assertFalse(partial.exists())

