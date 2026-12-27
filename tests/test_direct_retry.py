"""fetch_mode=direct: the caller retries a page Zyte was banned from by fetching it ourselves (oxjob #1712)."""
import base64
import importlib
import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

sys.modules.setdefault("unidecode", types.SimpleNamespace(unidecode=lambda value: value))
sys.modules.setdefault("magic", types.SimpleNamespace(Magic=lambda mime=True: types.SimpleNamespace(from_buffer=lambda content: "text/html")))

from openalex_taxicab import deadline
from openalex_taxicab.harvest import Harvester
from openalex_taxicab.http_cache import http_get

HTML = b"<html><head><meta name='citation_title' content='A paper'></head><body>" + b"x" * 5000 + b"</body></html>"


def fake_direct_response(url, status=200, content=HTML):
    resp = MagicMock()
    resp.content = content
    resp.iter_content = lambda size: iter([content])
    resp.headers = {"Content-Type": "text/html"}
    resp.status_code = status
    resp.url = url
    return resp


def zyte_must_not_be_called(*args, **kwargs):
    raise AssertionError("a direct retry must not call Zyte")


class ForceDirectHttpGetTests(unittest.TestCase):
    def tearDown(self):
        deadline.clear()

    def test_force_direct_fetches_without_zyte(self):
        url = "https://repository.example.edu/items/123"
        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=zyte_must_not_be_called), \
                patch("openalex_taxicab.http_cache.requests.get", return_value=fake_direct_response(url)) as get:
            r = http_get(url, force_direct=True)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(get.call_args.args[0], url)
        self.assertIn("A paper", r.content)

    def test_force_direct_skips_publisher_recipes(self):
        url = "https://onlinelibrary.wiley.com/doi/pdfdirect/10.1111/ijsw.12017"
        with patch("openalex_taxicab.http_cache._fetch_wiley_pdf", side_effect=AssertionError("recipe ran")), \
                patch("openalex_taxicab.http_cache._fetch_wiley_pdfdirect", side_effect=AssertionError("recipe ran")), \
                patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=zyte_must_not_be_called), \
                patch("openalex_taxicab.http_cache.requests.get", return_value=fake_direct_response(url)):
            r = http_get(url, force_direct=True)
        self.assertEqual(r.status_code, 200)

    def test_force_direct_keeps_status_of_a_refusal(self):
        url = "https://repository.example.edu/items/403"
        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=zyte_must_not_be_called), \
                patch("openalex_taxicab.http_cache.requests.get",
                      return_value=fake_direct_response(url, status=403, content=b"<html>no</html>")):
            r = http_get(url, force_direct=True)
        self.assertEqual(r.status_code, 403)

    def test_default_still_goes_through_zyte(self):
        url = "https://repository.example.edu/items/456"
        with patch("openalex_taxicab.http_cache.call_with_zyte_api", return_value={"status": 404}) as zyte, \
                patch("openalex_taxicab.http_cache.requests.get", side_effect=AssertionError("went direct")):
            http_get(url)
        self.assertEqual(zyte.call_count, 1)

    def test_force_direct_follows_linkinghub_stub_once(self):
        """oxjob #1790: the stub is never returned as the page; its target is fetched the normal way."""
        stub_url = "https://linkinghub.elsevier.com/retrieve/pii/S1053077025007591"
        target = "https://jcardioanesthesia.com/retrieve/pii/S1053077025007591"
        stub = (b'<html><head><title>Redirecting</title></head><body><input type="hidden" name="redirectURL" '
                b'value="https%3A%2F%2Fjcardioanesthesia.com%2Fretrieve%2Fpii%2FS1053077025007591" id="redirectURL"/>'
                b'</body></html>')
        article = "<html><head><meta name='citation_title' content='The article'></head></html>"
        zyte_answer = {"statusCode": 200, "url": target, "httpResponseHeaders": [],
                       "httpResponseBody": base64.b64encode(article.encode()).decode()}
        with patch("openalex_taxicab.http_cache.requests.get",
                   return_value=fake_direct_response(stub_url, content=stub)) as get, \
                patch("openalex_taxicab.http_cache.call_with_zyte_api", return_value=zyte_answer) as zyte:
            r = http_get(stub_url, force_direct=True)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(zyte.call_count, 1)
        self.assertEqual(zyte.call_args.args[0], target)
        self.assertIn("The article", r.content)

    def test_force_direct_keeps_an_ordinary_linkinghub_page(self):
        url = "https://linkinghub.elsevier.com/retrieve/pii/S0000000000000000"
        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=zyte_must_not_be_called), \
                patch("openalex_taxicab.http_cache.requests.get", return_value=fake_direct_response(url)):
            r = http_get(url, force_direct=True)
        self.assertIn("A paper", r.content)


class HarvestFetchModeTests(unittest.TestCase):
    def setUp(self):
        self.harvester = Harvester(s3=object())

    def _harvest(self, **kwargs):
        with patch("openalex_taxicab.harvest.http_get", side_effect=deadline.DeadlineExceeded("stop")) as get:
            self.harvester.harvest("https://example.org/a", "oai:x", "pmh", **kwargs)
        return get.call_args.kwargs

    def test_direct_mode_reaches_http_get(self):
        self.assertTrue(self._harvest(fetch_mode="direct")["force_direct"])

    def test_default_and_unknown_modes_use_zyte(self):
        self.assertFalse(self._harvest()["force_direct"])
        self.assertFalse(self._harvest(fetch_mode="zyte")["force_direct"])


class AppFetchModeTests(unittest.TestCase):
    def test_post_passes_fetch_mode_through(self):
        os.environ.setdefault("R2_ACCOUNT_ID", "test-account")
        os.environ.setdefault("R2_ACCESS_KEY_ID", "test-access-key")
        os.environ.setdefault("R2_SECRET_ACCESS_KEY", "test-secret-key")
        sys.modules.pop("app", None)
        with patch("boto3.client"):
            app_module = importlib.import_module("app")
        client = app_module.app.test_client()
        result = {"id": None, "url": "https://example.org/a", "status_code": 504}
        with patch.object(app_module.harvester, "harvest", return_value=result) as harvest:
            client.post("/taxicab", json={"url": "https://example.org/a", "native_id": "oai:x",
                                          "native_id_namespace": "pmh", "fetch_mode": "direct"})
            client.post("/taxicab", json={"url": "https://example.org/a", "native_id": "oai:x",
                                          "native_id_namespace": "pmh"})
        self.assertEqual(harvest.call_args_list[0].kwargs["fetch_mode"], "direct")
        self.assertIsNone(harvest.call_args_list[1].kwargs["fetch_mode"])


if __name__ == "__main__":
    unittest.main()


class FakeStream:
    """A response whose body arrives one chunk per `delay` seconds; close() ends the stream with an error."""

    def __init__(self, chunks, delay):
        self.chunks, self.delay, self.closed = chunks, delay, False
        self.status_code, self.url, self.headers = 200, "https://slow.example.edu/big.pdf", {}

    def iter_content(self, size):
        import time as _t
        for c in self.chunks:
            if self.closed:
                raise ConnectionError("connection closed")
            _t.sleep(self.delay)
            yield c

    def close(self):
        self.closed = True


class GetWithinBudgetTests(unittest.TestCase):
    def tearDown(self):
        deadline.clear()

    def test_slow_download_stops_at_the_budget(self):
        from time import time as now
        from openalex_taxicab.http_cache import get_within_budget
        deadline.start(budget=3)
        slow = FakeStream([b"x" * 1000] * 50, delay=0.2)  # 10 s of body
        t0 = now()
        with patch("openalex_taxicab.http_cache.requests.get", return_value=slow):
            with self.assertRaises(deadline.DeadlineExceeded):
                get_within_budget("https://slow.example.edu/big.pdf")
        self.assertLess(now() - t0, 3.5)
        self.assertTrue(slow.closed)

    def test_fast_download_returns_the_whole_body(self):
        from openalex_taxicab.http_cache import get_within_budget
        deadline.start(budget=10)
        fast = FakeStream([b"%PDF-", b"y" * 100], delay=0)
        with patch("openalex_taxicab.http_cache.requests.get", return_value=fast) as get:
            resp, body = get_within_budget("https://fast.example.edu/a.pdf", connect_timeout=60, read_timeout=60)
        self.assertEqual(body, b"%PDF-" + b"y" * 100)
        connect, first_byte = get.call_args.kwargs["timeout"]
        self.assertLessEqual(connect + first_byte, 10.01)
        self.assertLessEqual(connect, 2.51)
        self.assertTrue(get.call_args.kwargs["stream"])

    def test_force_direct_harvest_answers_504_when_download_runs_out(self):
        from time import time as now
        slow = FakeStream([b"<html>" + b"x" * 1000] * 50, delay=0.2)
        harvester = Harvester(s3=object())
        with patch("openalex_taxicab.http_cache.requests.get", return_value=slow), \
                patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=zyte_must_not_be_called), \
                patch.object(deadline, "REQUEST_BUDGET_SECONDS", 3):
            deadline_start = deadline.start
            with patch("openalex_taxicab.harvest.deadline.start", side_effect=lambda started_at=None: deadline_start(started_at, budget=3)):
                t0 = now()
                result = harvester.harvest("https://slow.example.edu/item/1", "oai:x", "pmh", fetch_mode="direct")
        self.assertEqual(result["status_code"], 504)
        self.assertIsNone(result["id"])
        self.assertLess(now() - t0, 3.5)


class StalledServer:
    """A local HTTP server that sends a few body bytes every 0.5 s for `trickle` seconds, then goes
    quiet for `stall` seconds (a download that stops arriving after the budget timer has started)."""

    def __init__(self, trickle=3.0, stall=30, protocol="HTTP/1.0"):
        import http.server
        import threading as _th

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = protocol

            def do_GET(self):
                import time as _t
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", "100000")
                self.end_headers()
                t_end = _t.time() + trickle
                while _t.time() < t_end:
                    self.wfile.write(b"%PDF-1.4\n")
                    self.wfile.flush()
                    _t.sleep(0.5)
                _t.sleep(stall)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/stalled.pdf"
        _th.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class BlockedReadTests(unittest.TestCase):
    """18 Oct (oxjob #1712): direct downloads ran to 93 s because closing the response from the timer
    thread did not wake a read already blocked on the socket; it waited out its own read timeout."""

    def tearDown(self):
        deadline.clear()

    def test_stalled_download_stops_at_the_budget(self):
        self._stops_at_the_budget("HTTP/1.0")  # the response owns the socket

    def test_stalled_keep_alive_download_stops_at_the_budget(self):
        self._stops_at_the_budget("HTTP/1.1")  # the pooled connection owns the socket

    def _stops_at_the_budget(self, protocol):
        from time import time as now
        from openalex_taxicab.http_cache import get_within_budget
        server = StalledServer(trickle=3.6, stall=30, protocol=protocol)
        try:
            deadline.start(budget=4)
            t0 = now()
            with self.assertRaises(deadline.DeadlineExceeded):
                get_within_budget(server.url, connect_timeout=60, read_timeout=60)
            self.assertLess(now() - t0, 4.5)
        finally:
            server.stop()


class FileServer:
    """A local HTTP server that answers every GET with these headers and body chunks, and counts the bytes it sent."""

    def __init__(self, headers, chunks=()):
        import http.server
        import threading as _th
        self.sent = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                self.send_response(200)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                chunked = "Transfer-Encoding" in headers
                try:
                    for c in chunks:
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(c), c) if chunked else c)
                        outer.sent += len(c)
                    if chunked:
                        self.wfile.write(b"0\r\n\r\n")
                except OSError:
                    pass  # the client hung up, as it should on a refused file
                self.close_connection = True

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/file"
        _th.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


PDF_TYPE = {"Content-Type": "application/pdf"}
CHUNKED = {**PDF_TYPE, "Transfer-Encoding": "chunked"}
VIDEO = {"Content-Type": "video/mp4", "Content-Length": "5000"}


class RefusedFileTests(unittest.TestCase):
    """27 Dec (oxjob #1712): direct fetches read scanned books and videos of up to 1.5 GB into memory, and the killed
    worker lost its other fetches. They stop at 100 MB now, and never ask Zyte or the retry job for the file."""

    RETRIED = "Invalid content type from .*, got None"  # the 400s the retry job asks for again

    def setUp(self):
        zyte = patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=zyte_must_not_be_called)
        self.zyte = zyte.start()
        self.addCleanup(zyte.stop)
        self.addCleanup(deadline.clear)

    def serve(self, headers, chunks=()):
        server = FileServer(headers, chunks)
        self.addCleanup(server.stop)
        return server

    def refused(self, fetch, reason):
        """fetch() is refused for this reason, with its response closed, and Zyte isn't asked."""
        import requests
        from openalex_taxicab.http_cache import FileRefused
        closed = []
        close = requests.Response.close
        with patch.object(requests.Response, "close", lambda r: (closed.append(r.url), close(r))[1]):
            with self.assertRaises(FileRefused) as caught:
                fetch()
        self.assertNotIsInstance(caught.exception, requests.exceptions.RequestException)
        self.assertRegex(str(caught.exception), reason)
        self.assertNotRegex(str(caught.exception), self.RETRIED)
        self.assertTrue(closed)
        self.zyte.assert_not_called()

    def refused_with_and_without_a_budget(self, url, reason):
        for budget in (None, 20):
            with self.subTest(budget=budget):
                deadline.start(budget=budget) if budget else deadline.clear()
                self.refused(lambda: http_get(url, force_direct=True), reason)

    def test_big_content_length_is_refused_before_the_body(self):
        server = self.serve({**PDF_TYPE, "Content-Length": "363000000"})
        self.refused_with_and_without_a_budget(
            server.url, f"^File too big from {server.url}: over 100000000 bytes$")

    def test_chunked_body_stops_at_the_limit(self):
        server = self.serve(CHUNKED, [b"%PDF-1.4\n"] + [b"x" * 1_000_000] * 100)
        with patch("openalex_taxicab.http_cache.RANGE_MAX_PDF_BYTES", 200_000):
            self.refused_with_and_without_a_budget(server.url, "^File too big from .*: over 200000 bytes$")
        self.assertLess(server.sent, 100_000_000)  # both fetches together: neither read the whole 100 MB

    def test_video_and_audio_are_refused(self):
        for kind in ("video/mp4", "Audio/MPEG"):
            server = self.serve({**VIDEO, "Content-Type": kind})
            self.refused_with_and_without_a_budget(server.url, f"^Not a page or PDF from {server.url}: {kind}$")

    def test_a_normal_pdf_still_works(self):
        pdf = b"%PDF-1.4\n" + b"x" * 200_000 + b"\n%%EOF\n"
        for headers in ({**PDF_TYPE, "Content-Length": str(len(pdf))}, CHUNKED):
            server = self.serve(headers, [pdf])
            for budget in (None, 20):
                with self.subTest(headers=headers, budget=budget):
                    deadline.start(budget=budget) if budget else deadline.clear()
                    r = http_get(server.url, force_direct=True)
                    self.assertEqual((r.status_code, r.content), (200, pdf))

    def test_dspace7_rest_file_is_refused(self):
        page = fake_direct_response("https://repo.example.edu/bitstreams/0a1b-2c/download")
        video = fake_direct_response("https://repo.example.edu/server/api/core/bitstreams/0a1b-2c/content")
        video.headers = VIDEO
        with patch("openalex_taxicab.http_cache.requests.get", side_effect=[page, video]) as get, \
                patch("openalex_taxicab.http_cache.dspace7_content_url", return_value=None), \
                patch("openalex_taxicab.http_cache._is_empty_dspace7_shell", return_value=True):
            with self.assertRaisesRegex(ValueError, "^Not a page or PDF from .*/content: video/mp4$"):
                http_get(page.url, force_direct=True)
        self.assertEqual(get.call_count, 2)
        video.close.assert_called_once()

    def test_fixed_address_file_is_refused(self):
        import requests
        from openalex_taxicab import fixed_address
        server = self.serve(VIDEO)
        with patch.object(fixed_address, "usable", return_value=True), \
                patch.object(fixed_address, "proxies", return_value=None), \
                patch.object(fixed_address, "session", return_value=requests.Session()), \
                patch.object(fixed_address, "mark_refused") as mark_refused:
            self.refused(lambda: http_get(server.url), "^Not a page or PDF from ")
        mark_refused.assert_not_called()

    def test_direct_fetch_past_fastly_passes_the_refusal_on(self):
        server = self.serve(VIDEO)
        self.refused(lambda: Harvester._direct_past_fastly(server.url, None, walled=object()), "^Not a page or PDF")

    def test_taxicab_route_answers_400(self):
        server = self.serve({**PDF_TYPE, "Content-Length": "1500000000"})
        env = {"R2_ACCOUNT_ID": "test-account", "R2_ACCESS_KEY_ID": "test-access-key",
               "R2_SECRET_ACCESS_KEY": "test-secret-key"}
        sys.modules.pop("app", None)
        with patch.dict(os.environ, env), patch("boto3.client"):
            app_module = importlib.import_module("app")
        answer = app_module.app.test_client().post("/taxicab", json={
            "url": server.url, "native_id": "oai:x", "native_id_namespace": "pmh", "fetch_mode": "direct"})
        self.assertEqual(answer.status_code, 400)
        self.assertEqual(answer.get_json()["error"], f"File too big from {server.url}: over 100000000 bytes")
        self.zyte.assert_not_called()
