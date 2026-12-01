"""oxjob #2784: PDFs over Zyte's ~10 MB body limit are fetched in byte ranges after the Zyte API's 520."""
import base64
import re
import sys
import threading
import time
import types
import unittest
from unittest.mock import patch

import requests

sys.modules.setdefault("unidecode", types.SimpleNamespace(unidecode=lambda value: value))
sys.modules.setdefault("magic", types.SimpleNamespace(Magic=lambda mime=True: types.SimpleNamespace(from_buffer=lambda content: "text/html")))

from openalex_taxicab import deadline, http_cache, zyte_key
from openalex_taxicab.http_cache import http_get

URL = "https://repositorio.example.edu/bitstream/123/tese.pdf"
CHUNK = 1000
PROBE = 100


def reply(data):
    return types.SimpleNamespace(json=lambda: data)


class FakeZyte:
    """Stands in for the Zyte API: the plain GET answers 520 (body over the limit), HEAD and Range GETs answer like
    a site serving `body`. Knobs make the site misbehave one way each."""

    def __init__(self, body, content_type="application/pdf", send_length=True, head_status=200, range_status=206,
                 bad_range_start=None, get_status=520, accept_ranges=None, etag=lambda start: '"v1"',
                 raise_at=None, echo_first_bytes_at=None, head_headers=None, range_delay=0.0):
        self.body = body
        self.content_type = content_type
        self.send_length = send_length
        self.head_status = head_status
        self.range_status = range_status
        self.bad_range_start = bad_range_start
        self.get_status = get_status
        self.accept_ranges = accept_ranges
        self.etag = etag
        self.raise_at = raise_at
        self.echo_first_bytes_at = echo_first_bytes_at
        self.head_headers = head_headers
        self.range_delay = range_delay
        self.calls = []
        self.lock = threading.Lock()

    def __call__(self, api_url, auth=None, json=None, **kwargs):
        with self.lock:
            self.calls.append((auth[0], json, kwargs))
        if json.get("httpRequestMethod") == "HEAD":
            headers = [{"name": "Content-Type", "value": self.content_type}]
            if self.send_length:
                headers.append({"name": "Content-Length", "value": str(len(self.body))})
            if self.accept_ranges:
                headers.append({"name": "Accept-Ranges", "value": self.accept_ranges})
            headers += self.head_headers or []
            return reply({"url": json["url"], "statusCode": self.head_status, "httpResponseHeaders": headers})
        ranges = [h["value"] for h in json.get("customHttpRequestHeaders", []) if h["name"] == "Range"]
        if ranges:
            start, end = map(int, re.match(r"bytes=(\d+)-(\d+)", ranges[0]).groups())
            time.sleep(self.range_delay)
            if start == self.raise_at:
                raise requests.exceptions.ReadTimeout("slow range")
            if self.range_status != 206:
                return reply({"url": json["url"], "statusCode": self.range_status, "httpResponseHeaders": [],
                              "httpResponseBody": base64.b64encode(self.body[:CHUNK]).decode()})
            first = start + 1 if start == self.bad_range_start else start
            part = self.body[first:end + 1]
            if start == self.echo_first_bytes_at:
                part = self.body[:end + 1 - start]
            headers = [{"name": "Content-Range", "value": f"bytes {first}-{end}/{len(self.body)}"}]
            tag = self.etag(start)
            if tag is not None:
                headers.append({"name": "ETag", "value": tag})
            return reply({"url": json["url"] + "?final", "statusCode": 206, "httpResponseHeaders": headers,
                          "httpResponseBody": base64.b64encode(part).decode()})
        if self.get_status == 520:
            return reply({"type": "/download/temporary-error", "title": "Website Ban", "status": 520})
        return reply({"type": "/request/unprocessable", "status": self.get_status})

    def head_calls(self):
        return [j for _, j, _ in self.calls if j.get("httpRequestMethod") == "HEAD"]

    def range_calls(self):
        return [j for _, j, _ in self.calls if j.get("customHttpRequestHeaders")]


def pdf_of(size):
    body = b"%PDF-1.5\n" + bytes(i % 251 for i in range(size - 16)) + b"\n%%EOF\n"
    assert len(body) == size
    return body


def budget_released(seconds=2.0):
    """The byte budget is freed by a thread that waits for the range workers to exit."""
    end = time.time() + seconds
    while http_cache._range_bytes_in_flight and time.time() < end:
        time.sleep(0.01)
    return http_cache._range_bytes_in_flight == 0


@patch.object(http_cache, "RANGE_CHUNK_BYTES", CHUNK)
@patch.object(http_cache, "RANGE_MIN_PDF_BYTES", CHUNK)
@patch.object(http_cache, "RANGE_PROBE_BYTES", PROBE)
@patch.object(http_cache, "RANGE_MAX_PDF_BYTES", 10 * CHUNK)
@patch.object(http_cache, "RANGE_INFLIGHT_BYTES", 10 * CHUNK)
class BigPdfRangeTests(unittest.TestCase):

    def get(self, fake, url=URL):
        with patch.object(http_cache.requests, "post", side_effect=fake):
            return http_get(url)

    def test_big_pdf_is_fetched_in_ranges_and_joined(self):
        body = pdf_of(2500)
        fake = FakeZyte(body)
        r = self.get(fake)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, body)
        self.assertEqual(r.url, URL + "?final")
        self.assertEqual(r.headers["Content-Type"], "application/pdf")
        asked = [c["customHttpRequestHeaders"][0]["value"] for c in fake.range_calls()]
        self.assertEqual(asked[0], "bytes=0-99")  # a small first range alone, before the others
        self.assertEqual(sorted(asked[1:]), ["bytes=100-1099", "bytes=1100-2099", "bytes=2100-2499"])
        self.assertTrue(budget_released())

    def test_zyte_calls_verify_tls(self):
        fake = FakeZyte(pdf_of(2500))
        self.get(fake)
        new_calls = [kw for _, j, kw in fake.calls if j.get("httpRequestMethod") or j.get("customHttpRequestHeaders")]
        self.assertTrue(new_calls)
        self.assertTrue(all(kw.get("verify", True) for kw in new_calls))

    def test_head_without_a_size_lets_the_first_range_decide(self):
        body = pdf_of(3 * CHUNK)
        fake = FakeZyte(body, send_length=False, content_type="application/octet-stream")
        r = self.get(fake)
        self.assertEqual(r.content, body)
        self.assertEqual(len(fake.range_calls()), 4)

    def test_a_sizeless_html_head_is_checked_by_its_first_range(self):
        # era.ed.ac.uk answers HEAD with text/html and no size for a PDF it serves to GET
        body = pdf_of(2500)
        fake = FakeZyte(body, send_length=False, content_type="text/html; charset=utf-8")
        self.assertEqual(self.get(fake).content, body)

    def test_a_first_range_that_is_not_a_pdf_stops_after_one_request(self):
        fake = FakeZyte(b"PK\x03\x04" + b"z" * 4996, content_type="application/octet-stream")
        r = self.get(fake)
        self.assertEqual(r.status_code, 520)
        self.assertEqual(len(fake.range_calls()), 1)
        self.assertTrue(budget_released())

    def test_html_with_a_size_never_asks_for_a_range(self):
        fake = FakeZyte(pdf_of(2500), content_type="text/html; name=x.pdf")
        r = self.get(fake)
        self.assertEqual(r.status_code, 520)
        self.assertEqual(r.content, "")
        self.assertEqual(fake.range_calls(), [])

    def test_a_small_file_means_the_520_was_a_ban(self):
        fake = FakeZyte(pdf_of(CHUNK))
        self.assertEqual(self.get(fake).status_code, 520)
        self.assertEqual(fake.range_calls(), [])

    def test_a_sizeless_file_that_turns_out_small_is_left_alone(self):
        fake = FakeZyte(pdf_of(CHUNK), send_length=False)
        self.assertEqual(self.get(fake).status_code, 520)
        self.assertEqual(len(fake.range_calls()), 1)

    def test_a_file_over_the_cap_is_not_fetched(self):
        fake = FakeZyte(pdf_of(10 * CHUNK + 1))
        self.assertEqual(self.get(fake).status_code, 520)
        self.assertEqual(fake.range_calls(), [])

    def test_a_sizeless_file_over_the_cap_stops_after_the_first_range(self):
        fake = FakeZyte(pdf_of(10 * CHUNK + 1), send_length=False)
        self.assertEqual(self.get(fake).status_code, 520)
        self.assertEqual(len(fake.range_calls()), 1)

    def test_a_failed_head_stops_it(self):
        fake = FakeZyte(pdf_of(2500), head_status=405)
        self.assertEqual(self.get(fake).status_code, 520)
        self.assertEqual(fake.range_calls(), [])

    def test_accept_ranges_none_stops_it(self):
        fake = FakeZyte(pdf_of(2500), accept_ranges="none")
        self.assertEqual(self.get(fake).status_code, 520)
        self.assertEqual(fake.range_calls(), [])

    def test_null_header_values_dont_break_the_head(self):
        fake = FakeZyte(pdf_of(2500), head_headers=[{"name": "X-Odd", "value": None}, {"name": None, "value": "x"}])
        self.assertEqual(self.get(fake).status_code, 200)

    def test_a_site_that_ignores_range_stops_after_one_request(self):
        fake = FakeZyte(pdf_of(2500), range_status=200)
        r = self.get(fake)
        self.assertEqual(r.status_code, 520)
        self.assertEqual(r.content, "")
        self.assertEqual(len(fake.range_calls()), 1)

    def test_a_range_with_the_wrong_bytes_keeps_the_520(self):
        fake = FakeZyte(pdf_of(2500), bad_range_start=1100)
        self.assertEqual(self.get(fake).status_code, 520)
        self.assertTrue(budget_released())

    def test_a_range_from_another_version_of_the_file_keeps_the_520(self):
        fake = FakeZyte(pdf_of(2500), etag=lambda start: '"v2"' if start == 2100 else '"v1"')
        self.assertEqual(self.get(fake).status_code, 520)

    def test_a_range_that_drops_the_etag_keeps_the_520(self):
        fake = FakeZyte(pdf_of(2500), etag=lambda start: None if start else '"v1"')
        self.assertEqual(self.get(fake).status_code, 520)

    def test_files_without_validators_still_join(self):
        body = pdf_of(2500)
        fake = FakeZyte(body, etag=lambda start: None)
        self.assertEqual(self.get(fake).content, body)

    def test_a_server_that_repeats_the_first_bytes_keeps_the_520(self):
        fake = FakeZyte(pdf_of(2500), echo_first_bytes_at=1100)
        self.assertEqual(self.get(fake).status_code, 520)

    def test_a_range_that_times_out_keeps_the_520_and_frees_the_budget(self):
        fake = FakeZyte(pdf_of(2500), raise_at=1100)
        self.assertEqual(self.get(fake).status_code, 520)
        self.assertTrue(budget_released())

    def test_a_bad_range_stops_the_ranges_not_yet_started(self):
        with patch.object(http_cache, "RANGE_PARALLEL", 1):
            fake = FakeZyte(pdf_of(6 * CHUNK), bad_range_start=1100, range_delay=0.05)
            self.assertEqual(self.get(fake).status_code, 520)
            self.assertTrue(budget_released())
        self.assertLessEqual(len(fake.range_calls()), 4)  # of 7: the probe, two ranges, at most one already started

    def test_a_host_of_big_files_asks_for_the_size_before_any_plain_get(self):
        body = pdf_of(2500)
        fake = FakeZyte(body)
        r = self.get(fake, url="https://teses.usp.br/teses/disponiveis/1/tese.pdf")
        self.assertEqual(r.content, body)
        plain_gets = [j for _, j, _ in fake.calls if not j.get("httpRequestMethod") and not j.get("customHttpRequestHeaders")]
        self.assertEqual(plain_gets, [])

    def test_a_small_file_on_a_host_of_big_files_gets_one_head_then_the_plain_get(self):
        fake = FakeZyte(pdf_of(CHUNK))
        r = self.get(fake, url="https://teses.usp.br/teses/disponiveis/1/tese.pdf")
        self.assertEqual(r.status_code, 520)
        self.assertEqual(len(fake.head_calls()), 1)
        self.assertEqual(len(fake.calls), 2)

    def test_other_zyte_answers_never_ask_for_the_size(self):
        fake = FakeZyte(pdf_of(2500), get_status=422)
        self.get(fake)
        self.assertEqual(fake.head_calls(), [])

    def test_a_browser_render_that_fails_is_not_a_big_pdf(self):
        fake = FakeZyte(pdf_of(2500))
        self.assertEqual(self.get(fake, url="https://www.mdpi.com/2073-4425/1/1/1").status_code, 520)
        self.assertEqual(fake.head_calls(), [])

    def test_a_page_url_never_asks_for_the_size(self):
        fake = FakeZyte(pdf_of(2500))
        self.assertEqual(self.get(fake, url="https://journal.example.org/article/123").status_code, 520)
        self.assertEqual(fake.head_calls(), [])

    def test_ranges_bill_the_campaign_key_from_worker_threads(self):
        fake = FakeZyte(pdf_of(2500))
        with patch.dict("os.environ", {"ZYTE_CAMPAIGN_KEYS": '{"campaign-x": "campaign-key"}', "ZYTE_API_KEY": "main"}):
            zyte_key.use("campaign-x")
            try:
                r = self.get(fake)
            finally:
                zyte_key.clear()
        self.assertEqual(r.status_code, 200)
        self.assertEqual({key for key, _, _ in fake.calls}, {"campaign-key"})

    def test_little_time_left_keeps_the_520(self):
        fake = FakeZyte(pdf_of(2500))
        deadline.start(budget=http_cache.RANGE_MIN_SECONDS - 1)
        try:
            r = self.get(fake)
        finally:
            deadline.clear()
        self.assertEqual(r.status_code, 520)
        self.assertEqual(fake.head_calls(), [])

    def test_worker_timeouts_come_from_the_time_passed_in(self):
        self.assertEqual(deadline.bounded_timeout((10, 60), 30), (10, 30))
        with self.assertRaises(deadline.DeadlineExceeded):
            deadline.bounded_timeout((10, 60), 1)
        self.assertEqual(deadline.bounded_timeout((10, 60), None), (10, 60))  # no budget on this thread

    def test_big_pdfs_in_flight_share_a_byte_budget(self):
        http_cache._reserve_range_bytes(9500, URL)
        try:
            fake = FakeZyte(pdf_of(2500))
            r = self.get(fake)
        finally:
            http_cache._release_range_bytes(9500)
        self.assertEqual(r.status_code, 520)
        self.assertEqual(len(fake.range_calls()), 1)  # the small first range only
        self.assertEqual(self.get(FakeZyte(pdf_of(2500))).status_code, 200)


class HarvestOfABigPdfTests(unittest.TestCase):

    def test_a_pdf_is_never_decoded_as_text_to_look_for_a_challenge(self):
        from openalex_taxicab import harvest
        body = pdf_of(2500)
        fetched = http_cache.ResponseObject(content=body, headers=[], status_code=200, url=URL)
        h = harvest.Harvester.__new__(harvest.Harvester)
        with patch.object(harvest, "http_get", return_value=fetched), \
                patch.object(harvest.page_class, "is_fastly_challenge") as challenge, \
                patch.object(harvest.Harvester, "_held_pdf", return_value="held-id"):
            result = h.harvest(URL, "oai:x:1", "pmh")
        challenge.assert_not_called()
        self.assertEqual((result["content_type"], result["id"], result["reused"]), ("pdf", "held-id", True))


if __name__ == "__main__":
    unittest.main()


def test_zenodo_is_not_a_size_first_host():
    """oxjob #2784: Zyte's HEAD on zenodo.org often takes over 20 s, and most Zenodo files are small (1 Dec 2026)."""
    from openalex_taxicab.http_cache import RANGE_FIRST_HOSTS, _host_matches
    assert not _host_matches("https://zenodo.org/records/24008021/files/paper.pdf", RANGE_FIRST_HOSTS)
    assert _host_matches("https://teses.usp.br/teses/disponiveis/1/tese.pdf", RANGE_FIRST_HOSTS)
