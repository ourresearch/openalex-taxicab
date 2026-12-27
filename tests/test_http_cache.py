import base64
import http.server
import os
import sys
import threading
import time
import types
import unittest
from unittest.mock import Mock, patch

import requests
import tenacity

sys.modules.setdefault("unidecode", types.SimpleNamespace(unidecode=lambda value: value))
sys.modules.setdefault("magic", types.SimpleNamespace(Magic=lambda mime=True: types.SimpleNamespace(from_buffer=lambda content: "text/html")))

from openalex_taxicab import deadline, http_cache, page_class
from openalex_taxicab.http_cache import (
    ResponseObject,
    _is_nva_file_url,
    _should_use_landing_page_rewrite,
    _is_sciencedirect_pdf_url,
    _sciencedirect_am_pii,
    _ssrn_abstract_id,
    elsevier_journal_fulltext_url_from_pdf_viewer,
    http_get,
    is_browser_html_url,
    jbc_fulltext_url_from_url,
    linkinghub_redirect,
    meta_refresh_redirect,
    sciencedirect_article_url_from_pdf_asset,
)


_EXFIL_BLOCKED_HTML = (
    '<html><body><div id="__pdfout" data-status="403" '
    'data-ct="text/html;charset=UTF-8"></div></body></html>'
)


class ScienceDirectUrlTests(unittest.TestCase):
    PDF_BYTES = b"%PDF-1.7\n" + b"x" * 30_000 + b"\n%%EOF"

    @staticmethod
    def _exfil_html(b64="", attrs=""):
        return f'<html><body><div id="__pdfout"{attrs}>{b64}</div></body></html>'

    def test_http_get_uses_browser_exfil_for_wiley_pdf(self):
        """Wiley PDF URLs go through the in-page browser exfil, not a body fetch."""
        pdf_url = "https://onlinelibrary.wiley.com/doi/pdfdirect/10.1111/ijsw.12017"
        captured = []
        encoded = base64.b64encode(self.PDF_BYTES).decode()

        class FakeResponse:
            status_code = 200

            def json(self):
                return {"browserHtml": ScienceDirectUrlTests._exfil_html(
                    encoded, ' data-status="200" data-ct="application/pdf"')}

        def fake_post(*args, **kwargs):
            captured.append(kwargs["json"])
            return FakeResponse()

        with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post):
            response = http_get(pdf_url, doi="10.1111/ijsw.12017")

        self.assertEqual(len(captured), 1)
        self.assertTrue(captured[0]["browserHtml"])
        self.assertNotIn("httpResponseBody", captured[0])
        # the article page is rendered, and the PDF is fetched RELATIVE to it so
        # the request stays same-origin on the journal subdomain
        self.assertEqual(captured[0]["url"],
                         "https://onlinelibrary.wiley.com/doi/10.1111/ijsw.12017")
        self.assertIn('"/doi/pdfdirect/10.1111/ijsw.12017"',
                      captured[0]["actions"][0]["source"])
        self.assertEqual(response.content, self.PDF_BYTES)

    def test_wiley_browser_exfil_retries_403_then_falls_back_to_body_strategies(self):
        """403 is Wiley rate limiting, not entitlement: retry, then try body fetches."""
        pdf_url = "https://onlinelibrary.wiley.com/doi/pdfdirect/10.1111/jols.12117"
        captured = []
        blocked = {"browserHtml": _EXFIL_BLOCKED_HTML}
        body_responses = [
            {"status": 520, "detail": "ban-free response unavailable"},
            {
                "statusCode": 200,
                "url": pdf_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "httpResponseBody": base64.b64encode(b"<html>not pdf</html>").decode(),
            },
            {
                "statusCode": 200,
                "url": pdf_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "application/pdf"}],
                "httpResponseBody": base64.b64encode(self.PDF_BYTES).decode(),
            },
        ]

        class FakeResponse:
            status_code = 200

            def __init__(self, data):
                self._data = data

            def json(self):
                return self._data

        def fake_post(*args, **kwargs):
            captured.append(kwargs["json"])
            # first three calls are browser-exfil attempts, then the body strategies
            if len(captured) <= 3:
                return FakeResponse(blocked)
            return FakeResponse(body_responses[len(captured) - 4])

        with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post), \
                patch("openalex_taxicab.http_cache.sleep"):
            response = http_get(pdf_url, doi="10.1111/jols.12117")

        self.assertEqual(len(captured), 6)
        # 403 was retried rather than reported as a paywall
        for payload in captured[:3]:
            self.assertTrue(payload["browserHtml"])
        # then the three body strategies, in order
        self.assertNotIn("customHttpRequestHeaders", captured[3])
        self.assertEqual(
            captured[4]["customHttpRequestHeaders"],
            [{"name": "Accept", "value": "application/pdf,*/*"}],
        )
        self.assertEqual(
            captured[5]["customHttpRequestHeaders"],
            [
                {"name": "Accept", "value": "application/pdf,*/*"},
                {"name": "Referer", "value": "https://www.google.com/"},
            ],
        )
        self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_wiley_browser_exfil_404_is_terminal(self):
        """A 404 means no PDF at this DOI: one attempt, and no body-strategy fallback."""
        pdf_url = "https://nph.onlinelibrary.wiley.com/doi/pdfdirect/10.1111/nph.99999"
        captured = []

        class FakeResponse:
            status_code = 200

            def json(self):
                return {"browserHtml": ScienceDirectUrlTests._exfil_html(
                    "", ' data-status="404" data-ct="text/html"')}

        def fake_post(*args, **kwargs):
            captured.append(kwargs["json"])
            return FakeResponse()

        with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post), \
                patch("openalex_taxicab.http_cache.sleep"):
            response = http_get(pdf_url, doi="10.1111/nph.99999")

        self.assertEqual(len(captured), 1)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.content, b"")

    def test_wiley_subscriber_copy_dropped_only_when_the_article_page_shows_no_free_label(self):
        """A PDF Wiley stamped 'by <one of the Zyte accounts>' is dropped only when the article page TaxiCab rendered
        has no Free/Open Access label; free articles, unstamped files and fetches with no page seen are kept (#1291)."""
        import zlib
        from openalex_taxicab import http_cache

        url = "https://onlinelibrary.wiley.com/doi/pdfdirect/10.1111/ssqu.70219"

        def pdf(stamp):
            body = zlib.compress(b"BT (" + stamp + b") Tj ET")
            return b"%PDF-1.7\nstream\n" + body + b"\nendstream\n" + b"x" * 30_000 + b"\n%%EOF"

        licensed = pdf(b"Downloaded from https://onlinelibrary.wiley.com/doi/10.1111/ssqu.70219 by Mount Vernon "
                       b"Nazarene University, Wiley Online Library on [25/11/2026]")
        anonymous = pdf(b"Downloaded from https://onlinelibrary.wiley.com/doi/10.1111/ssqu.70219, Wiley Online "
                        b"Library on [01/12/2026]")

        def run(access, body):
            headers = [] if access is None else [{"name": http_cache.WILEY_ACCESS_HEADER, "value": access}]
            browser = ResponseObject(content=b"", headers=headers, status_code=403, url=url)
            fallback = ResponseObject(content=body, headers=[], status_code=200, url=url)
            with patch.object(http_cache, "_fetch_wiley_browser_pdf", return_value=browser), \
                    patch.object(http_cache, "_fetch_wiley_pdfdirect", return_value=fallback):
                return http_cache._fetch_wiley_pdf(url).content

        self.assertEqual(run("", licensed), b"")                     # closed article, subscriber's copy: dropped
        self.assertEqual(run("Full Access", licensed), b"")          # a subscriber's view of a closed article
        self.assertEqual(run("Free Access", licensed), licensed)     # free article: kept as before
        self.assertEqual(run("Open access", licensed), licensed)
        self.assertEqual(run(None, licensed), licensed)              # no article page seen: kept as before
        self.assertEqual(run("", anonymous), anonymous)              # not stamped: kept

    def test_wiley_browser_route_reports_the_article_pages_access_label(self):
        """The label comes from the page the exfil already renders; a page that isn't the article reports nothing."""
        from openalex_taxicab import http_cache
        pdf_url = "https://onlinelibrary.wiley.com/doi/pdfdirect/10.1111/ssqu.70219"
        page = ('<html><head><meta name="citation_doi" content="10.1111/ssqu.70219"></head><body>'
                '<div class="doi-access">Free Access</div>'
                '<div id="__pdfout" data-status="403" data-ct="text/html"></div></body></html>')

        class FakeResponse:
            status_code = 200

            def json(self):
                return {"browserHtml": page}

        with patch("openalex_taxicab.http_cache.requests.post", return_value=FakeResponse()), \
                patch("openalex_taxicab.http_cache.sleep"):
            response = http_cache._fetch_wiley_browser_pdf(pdf_url)
        self.assertEqual(response.headers.get(http_cache.WILEY_ACCESS_HEADER), "Free Access")
        self.assertIsNone(http_cache._wiley_page_access("<html>Just a moment...</html>"))
        self.assertEqual(http_cache._wiley_page_access('<meta name="citation_doi" content="x">'), "")

    def test_wiley_browser_exfil_rejects_truncated_pdf(self):
        """PDF-looking but incomplete bytes must never be stored as a PDF."""
        pdf_url = "https://onlinelibrary.wiley.com/doi/pdfdirect/10.1111/ijsw.12018"
        # header present, no %%EOF, far under the size floor: the 174-byte
        # viewer shell / corrupt-xref shape from the Wiley public-TRUE probe
        encoded = base64.b64encode(b"%PDF-1.7\nviewer shell").decode()

        class FakeResponse:
            status_code = 200

            def json(self):
                return {"browserHtml": ScienceDirectUrlTests._exfil_html(
                    encoded, ' data-status="200" data-ct="application/pdf"')}

        with patch("openalex_taxicab.http_cache.requests.post", return_value=FakeResponse()), \
                patch("openalex_taxicab.http_cache.sleep"):
            response = http_get(pdf_url, doi="10.1111/ijsw.12018")

        self.assertFalse(response.content.startswith(b"%PDF-"))

    def test_is_sciencedirect_pdf_url_matching(self):
        self.assertTrue(_is_sciencedirect_pdf_url(
            "https://www.sciencedirect.com/science/article/pii/S0022247X18302294/pdf"))
        self.assertTrue(_is_sciencedirect_pdf_url(
            "https://www.sciencedirect.com/science/article/pii/055032139290256B/pdf/"))
        self.assertTrue(_is_sciencedirect_pdf_url(
            "https://sciencedirect.com/science/article/abs/pii/S0022247X18302294/pdf"))
        # landing/abstract (no /pdf suffix), non-SD hosts, and signed asset URLs must NOT match
        self.assertFalse(_is_sciencedirect_pdf_url(
            "https://www.sciencedirect.com/science/article/pii/S0022247X18302294"))
        self.assertFalse(_is_sciencedirect_pdf_url(
            "https://www.sciencedirect.com/science/article/pii/S0022247X18302294/abstract"))
        self.assertFalse(_is_sciencedirect_pdf_url(
            "https://pdf.sciencedirectassets.com/271610/1-s2.0-S0022247X18302294/main.pdf"))
        self.assertFalse(_is_sciencedirect_pdf_url("https://doi.org/10.1016/j.jmaa.2018.03.023"))

    def _run_sciencedirect(self, url, doi, responses):
        """http_get with Zyte's answers replayed in order; returns (response, each Zyte call: its JSON, or for a file
        download, whose answer is a (status, body) pair, its url, headers and session)."""
        captured = []

        class FakeResponse:
            def __init__(self, data):
                self._data = data

            def json(self):
                return self._data

        def fake_post(*args, **kwargs):
            captured.append(kwargs["json"])
            return FakeResponse(responses[len(captured) - 1])

        def fake_get(url, headers=None, **kwargs):
            captured.append({"url": url, "headers": headers, "session": {"id": headers["Zyte-Session-ID"]}})
            status, body = responses[len(captured) - 1]
            if status is None:
                raise requests.exceptions.ConnectionError("gone")
            return Mock(status_code=status, headers={"content-type": "application/pdf"}, url=url,
                        iter_content=lambda n: iter([body]))

        with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post), \
                patch("openalex_taxicab.http_cache.requests.get", side_effect=fake_get):
            response = http_get(url, doi=doi)
        self.assertEqual(len(captured), len(responses))
        return response, captured

    SD_PDF_URL = "https://www.sciencedirect.com/science/article/pii/S0022247X18302294/pdf"
    SD_SIGNED_URL = ("https://pdf.sciencedirectassets.com/271610/1-s2.0-S0022247X18302294/main.pdf"
                     "?tk=fake-test-token")
    SD_DOI = "10.1016/j.jmaa.2018.03.023"
    SD_LANDING = {"statusCode": 200, "url": "https://www.sciencedirect.com/science/article/pii/S0022247X18302294",
                  "browserHtml": "<html>article</html>"}

    def _sd_viewer(self, *signed_urls):
        return {
            "url": self.SD_PDF_URL,
            "browserHtml": "<html>viewer</html>",
            "networkCapture": [{
                "url": signed,
                "httpResponseBody": base64.b64encode(b"<!doctype html>stub").decode(),
                "request": {"headers": {"referer": self.SD_PDF_URL, "user-agent": "Zyte", ":authority": "x", "Host": "x",
                                        "range": "bytes=0-1", "Accept-Encoding": "gzip, br;q=0.9, zstd"}},
            } for signed in signed_urls or (self.SD_SIGNED_URL,)],
        }

    def _sd_replay(self, body=b"%PDF-1.7\nbody\n%%EOF"):
        return 200, body

    def test_sciencedirect_enters_by_doi_then_viewer_then_replay(self):
        response, calls = self._run_sciencedirect(
            self.SD_PDF_URL, self.SD_DOI, [self.SD_LANDING, self._sd_viewer(), self._sd_replay()])
        self.assertEqual([c["url"] for c in calls],
                         ["https://doi.org/" + self.SD_DOI, self.SD_PDF_URL, self.SD_SIGNED_URL])
        self.assertTrue(calls[0]["browserHtml"] and calls[1]["browserHtml"])
        # every call of an attempt shares one session
        self.assertEqual(len({c["session"]["id"] for c in calls}), 1)
        # the file is a download (no 10 MB limit) with the captured headers: without them it is the security page
        self.assertEqual(calls[2]["headers"], {
            "referer": self.SD_PDF_URL, "user-agent": "Zyte", "Accept-Encoding": "gzip",
            "Zyte-File-Download": "True", "Zyte-Session-ID": calls[0]["session"]["id"]})
        self.assertTrue(response.content.startswith(b"%PDF-"))
        self.assertEqual(response.status_code, 200)

    def test_sciencedirect_without_elsevier_doi_starts_at_the_viewer(self):
        for doi in (None, "10.1053/j.gastro.2020.01.001"):
            response, calls = self._run_sciencedirect(self.SD_PDF_URL, doi, [self._sd_viewer(), self._sd_replay()])
            self.assertEqual([c["url"] for c in calls], [self.SD_PDF_URL, self.SD_SIGNED_URL])
            self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_sciencedirect_retry_on_520_uses_fresh_session(self):
        banned = {"status": 520, "detail": "ban-free response unavailable"}
        for first_attempt in ([banned], [self.SD_LANDING, banned], [self.SD_LANDING, self._sd_viewer(), (520, b"{}")],
                              [self.SD_LANDING, self._sd_viewer(), (None, b"")]):
            n = len(first_attempt)
            response, calls = self._run_sciencedirect(
                self.SD_PDF_URL, self.SD_DOI,
                first_attempt + [self.SD_LANDING, self._sd_viewer(), self._sd_replay()])
            self.assertEqual(calls[n]["url"], "https://doi.org/" + self.SD_DOI)
            self.assertNotEqual(calls[0]["session"]["id"], calls[n]["session"]["id"])
            self.assertEqual(len({c["session"]["id"] for c in calls[n:]}), 1)
            self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_sciencedirect_security_page_asks_the_viewer_again_in_the_same_session(self):
        check_url = "https://pdf.sciencedirectassets.com/271610/1-s2.0-S0022247X18302294/main.pdf?tk=redirects"
        response, calls = self._run_sciencedirect(self.SD_PDF_URL, self.SD_DOI, [
            self.SD_LANDING,
            self._sd_viewer(check_url, self.SD_SIGNED_URL),
            self._sd_replay(b"<!doctype html><title>Security verification</title>"),
            self._sd_viewer(),
            self._sd_replay(),
        ])
        self.assertEqual(calls[2]["url"], self.SD_SIGNED_URL)  # the last capture is replayed, not the redirect
        self.assertEqual(calls[3]["url"], self.SD_PDF_URL)
        self.assertEqual(len({c["session"]["id"] for c in calls}), 1)
        self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_sciencedirect_security_page_is_never_stored(self):
        check = self._sd_replay(b"<!doctype html><title>Security verification</title>")
        response, _ = self._run_sciencedirect(
            self.SD_PDF_URL, self.SD_DOI, [self.SD_LANDING, self._sd_viewer(), check, self._sd_viewer(), check] * 3)
        self.assertEqual((response.status_code, response.content), (520, b""))

    def test_sciencedirect_download_that_keeps_failing_is_a_520(self):
        # a 503 would make http_get's own retry skip this recipe and store the viewer's stub
        for answer in ((503, b""), (None, b""), (520, b"{}")):
            response, _ = self._run_sciencedirect(
                self.SD_PDF_URL, self.SD_DOI, [self.SD_LANDING, self._sd_viewer(), answer] * 3)
            self.assertEqual((response.status_code, response.content), (520, b""))

    def test_sciencedirect_file_refused_for_size_does_not_start_over(self):
        with patch("openalex_taxicab.http_cache.RANGE_MAX_PDF_BYTES", 10):
            response, _ = self._run_sciencedirect(
                self.SD_PDF_URL, self.SD_DOI, [self.SD_LANDING, self._sd_viewer(), self._sd_replay()])
        self.assertEqual((response.status_code, response.content), (520, b""))

    def test_sciencedirect_signed_query_stays_out_of_the_logs(self):
        with self.assertLogs(http_cache.logger, "INFO") as logs:
            self._run_sciencedirect(self.SD_PDF_URL, self.SD_DOI,
                                    [self.SD_LANDING, self._sd_viewer(), (520, b"{}")] * 2
                                    + [self.SD_LANDING, self._sd_viewer(), self._sd_replay()])
        self.assertNotIn("fake-test-token", "".join(logs.output))

    def test_sciencedirect_paywall_html_passes_through(self):
        response, calls = self._run_sciencedirect(self.SD_PDF_URL, self.SD_DOI, [
            self.SD_LANDING,
            {"url": self.SD_PDF_URL, "browserHtml": "<html><body>Purchase PDF or Sign in</body></html>",
             "networkCapture": []},
        ])
        # no replay; returns HTML, not a PDF, at status 200
        self.assertEqual(response.status_code, 200)
        self.assertNotIsInstance(response.content, bytes)
        self.assertIn("Purchase PDF", response.content)

    def test_only_sciencedirect_pdf_recipes_get_the_longer_budget(self):
        from openalex_taxicab import deadline
        from openalex_taxicab.http_cache import is_sciencedirect_pdf_recipe_url
        self.assertGreater(deadline.SCIENCEDIRECT_PDF_BUDGET_SECONDS, deadline.REQUEST_BUDGET_SECONDS)
        self.assertLess(deadline.SCIENCEDIRECT_PDF_BUDGET_SECONDS, 120)  # the caller's own timeout
        self.assertTrue(is_sciencedirect_pdf_recipe_url(self.SD_PDF_URL))
        self.assertTrue(is_sciencedirect_pdf_recipe_url(
            "https://www.sciencedirect.com/science/article/am/pii/S0242649820300316?via%3Dihub"))
        for other in ("https://doi.org/10.1016/j.jmaa.2018.03.023", "https://link.springer.com/content/pdf/a.pdf",
                      "https://www.sciencedirect.com/science/article/pii/S0022247X18302294"):
            self.assertFalse(is_sciencedirect_pdf_recipe_url(other))

    def test_sciencedirect_am_pii_matching(self):
        # accepted-manuscript URLs (with/without /pdf, with query) yield the PII
        self.assertEqual(
            _sciencedirect_am_pii("https://www.sciencedirect.com/science/article/am/pii/S0242649820300316"),
            "S0242649820300316")
        self.assertEqual(
            _sciencedirect_am_pii("https://www.sciencedirect.com/science/article/am/pii/S0242649820300316?via%3Dihub"),
            "S0242649820300316")
        self.assertEqual(
            _sciencedirect_am_pii("https://www.sciencedirect.com/science/article/am/pii/S0242649820300316/pdf"),
            "S0242649820300316")
        # published viewer, abstract, and non-SD hosts are NOT accepted-manuscript URLs
        self.assertIsNone(
            _sciencedirect_am_pii("https://www.sciencedirect.com/science/article/pii/S0242649820300316/pdf"))
        self.assertIsNone(
            _sciencedirect_am_pii("https://www.sciencedirect.com/science/article/abs/pii/S0242649820300316"))
        self.assertIsNone(
            _sciencedirect_am_pii("https://example.com/science/article/am/pii/S0242649820300316"))

    def test_sciencedirect_am_three_step_session_returns_pdf(self):
        am_url = "https://www.sciencedirect.com/science/article/am/pii/S0242649820300316?via%3Dihub"
        signed_url = "https://pdf.sciencedirectassets.com/276851/1-s2.0-S0242649820300316/am.pdf?tk=fake-test-token"
        captured = []
        responses = [
            {  # step 1: landing page render exposes the AM manuscript link
                "url": "https://www.sciencedirect.com/science/article/abs/pii/S0242649820300316",
                "browserHtml": '<html><a href="/science/article/am/pii/S0242649820300316">View open manuscript</a></html>',
            },
            {  # step 2: AM viewer render captures the signed am.pdf request (body is the stub)
                "url": "https://www.sciencedirect.com/science/article/am/pii/S0242649820300316",
                "browserHtml": "<html>viewer</html>",
                "networkCapture": [{
                    "url": signed_url,
                    "httpResponseBody": base64.b64encode(b"<!doctype html>stub").decode(),
                    "request": {"headers": {"referer": am_url, "user-agent": "Zyte"}},
                }],
            },
            {  # step 3: replay yields real PDF bytes
                "statusCode": 200,
                "url": signed_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "application/pdf"}],
                "httpResponseBody": base64.b64encode(b"%PDF-1.7\nbody\n%%EOF").decode(),
            },
        ]

        class FakeResponse:
            def __init__(self, data):
                self._data = data

            def json(self):
                return self._data

        def fake_post(*args, **kwargs):
            captured.append(kwargs["json"])
            return FakeResponse(responses[len(captured) - 1])

        with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post):
            response = http_get(am_url, doi="10.1016/j.annpat.2020.01.006")

        self.assertEqual(len(captured), 3)
        self.assertEqual(captured[0]["url"], "https://doi.org/10.1016/j.annpat.2020.01.006")
        # all three calls share one session id so the signed asset stays valid
        self.assertEqual(captured[0]["session"]["id"], captured[1]["session"]["id"])
        self.assertEqual(captured[1]["session"]["id"], captured[2]["session"]["id"])
        # step 2 captures am.pdf (not main.pdf); step 3 replays the signed url + headers
        self.assertEqual(captured[1]["networkCapture"][0]["value"], "am.pdf")
        self.assertEqual(captured[2]["url"], signed_url)
        self.assertEqual(
            captured[2]["customHttpRequestHeaders"],
            [{"name": "referer", "value": am_url}, {"name": "user-agent", "value": "Zyte"}],
        )
        self.assertTrue(response.content.startswith(b"%PDF-"))
        self.assertEqual(response.status_code, 200)

    def test_sciencedirect_am_no_manuscript_link_returns_landing_html(self):
        am_url = "https://www.sciencedirect.com/science/article/am/pii/S0242649820300316?via%3Dihub"
        captured = []

        class FakeResponse:
            def json(self):
                # landing render with no /am/pii/ link => no open manuscript
                return {
                    "url": "https://www.sciencedirect.com/science/article/abs/pii/S0242649820300316",
                    "browserHtml": "<html><body>Purchase PDF or Sign in</body></html>",
                }

        def fake_post(*args, **kwargs):
            captured.append(kwargs["json"])
            return FakeResponse()

        with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post):
            response = http_get(am_url, doi="10.1016/j.annpat.2020.01.006")

        # only landing renders (one per attempt), never a viewer/replay; HTML at 200
        self.assertEqual(len(captured), 3)
        self.assertTrue(all("networkCapture" not in call for call in captured))
        self.assertEqual(response.status_code, 200)
        self.assertNotIsInstance(response.content, bytes)
        self.assertIn("Purchase PDF", response.content)

    def test_ssrn_abstract_id_matching(self):
        self.assertEqual(_ssrn_abstract_id("https://doi.org/10.2139/ssrn.6239931",
                                           "10.2139/ssrn.6239931"), "6239931")
        self.assertEqual(_ssrn_abstract_id(
            "https://papers.ssrn.com/sol3/Delivery.cfm?abstractid=6239931&mirid=1", None), "6239931")
        self.assertEqual(_ssrn_abstract_id(
            "https://papers.ssrn.com/sol3/papers.cfm?abstract_id=6239931", None), "6239931")
        self.assertIsNone(_ssrn_abstract_id("https://www.sciencedirect.com/x", "10.1016/j.x"))
        self.assertIsNone(_ssrn_abstract_id("https://example.com/a", None))

    def test_ssrn_two_step_session_returns_pdf(self):
        signed_url = "https://papers.ssrn.com/sol3/Delivery.cfm/abc-MECA.pdf?abstractid=6239931&mirid=1"
        captured = []
        responses = [
            {  # step 1: browser render, click, capture a .pdf request (0-byte body)
                "url": "https://papers.ssrn.com/sol3/papers.cfm?abstract_id=6239931",
                "browserHtml": "<html>abstract</html>",
                "networkCapture": [{
                    "url": signed_url,
                    "httpResponseBody": base64.b64encode(b"").decode(),
                    "request": {"headers": {"referer": "https://papers.ssrn.com/", "user-agent": "Zyte"}},
                }],
            },
            {  # step 2: replay yields real PDF bytes
                "statusCode": 200,
                "url": signed_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "application/pdf"}],
                "httpResponseBody": base64.b64encode(b"%PDF-1.7\nbody\n%%EOF").decode(),
            },
        ]

        class FakeResponse:
            def __init__(self, data):
                self._data = data

            def json(self):
                return self._data

        def fake_post(*args, **kwargs):
            captured.append(kwargs["json"])
            return FakeResponse(responses[len(captured) - 1])

        with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post):
            response = http_get("https://doi.org/10.2139/ssrn.6239931", doi="10.2139/ssrn.6239931")

        self.assertEqual(len(captured), 2)
        self.assertTrue(captured[0]["browserHtml"])
        self.assertEqual(captured[0]["session"]["id"], captured[1]["session"]["id"])
        self.assertEqual(captured[1]["url"], signed_url)
        self.assertEqual(
            captured[1]["customHttpRequestHeaders"],
            [{"name": "referer", "value": "https://papers.ssrn.com/"}, {"name": "user-agent", "value": "Zyte"}],
        )
        self.assertTrue(response.content.startswith(b"%PDF-"))
        self.assertEqual(response.status_code, 200)

    def test_ssrn_no_capture_returns_html(self):
        captured = []

        class FakeResponse:
            def json(self):
                return {
                    "url": "https://papers.ssrn.com/sol3/papers.cfm?abstract_id=6239931",
                    "browserHtml": "<html><body>This paper has been removed from SSRN</body></html>",
                    "networkCapture": [],
                }

        def fake_post(*args, **kwargs):
            captured.append(kwargs["json"])
            return FakeResponse()

        with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post):
            response = http_get("https://doi.org/10.2139/ssrn.6239931", doi="10.2139/ssrn.6239931")

        self.assertEqual(len(captured), 1)
        self.assertEqual(response.status_code, 200)
        self.assertNotIsInstance(response.content, bytes)
        self.assertIn("removed", response.content)

    def test_http_get_uses_pdf_body_strategy_for_scholarhub_viewcontent(self):
        pdf_url = "https://scholarhub.ui.ac.id/cgi/viewcontent.cgi?article=1201&context=journal"
        captured = []

        class FakeResponse:
            def json(self):
                return {
                    "statusCode": 200,
                    "url": pdf_url,
                    "httpResponseHeaders": [{"name": "Content-Type", "value": "application/pdf"}],
                    "httpResponseBody": base64.b64encode(b"%PDF-1.7\nbody\n%%EOF").decode(),
                }

        def fake_post(*args, **kwargs):
            captured.append(kwargs["json"])
            return FakeResponse()

        with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post):
            response = http_get(pdf_url)

        self.assertEqual(len(captured), 1)
        self.assertTrue(captured[0]["httpResponseBody"])
        self.assertTrue(captured[0]["httpResponseHeaders"])
        self.assertNotIn("browserHtml", captured[0])
        self.assertEqual(response.url, pdf_url)
        self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_http_get_falls_back_for_scholarhub_viewcontent_strategies(self):
        pdf_url = "https://scholarhub.ui.ac.id/cgi/viewcontent.cgi?article=1201&context=journal"
        captured = []
        responses = [
            {
                "statusCode": 202,
                "url": pdf_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "httpResponseBody": base64.b64encode(b"<script>window.location='download'</script>").decode(),
            },
            {
                "statusCode": 200,
                "url": pdf_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "httpResponseBody": "",
            },
            {
                "statusCode": 200,
                "url": pdf_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "application/pdf"}],
                "httpResponseBody": base64.b64encode(b"%PDF-1.7\nbody\n%%EOF").decode(),
            },
        ]

        class FakeResponse:
            def __init__(self, data):
                self._data = data

            def json(self):
                return self._data

        def fake_post(*args, **kwargs):
            captured.append(kwargs["json"])
            return FakeResponse(responses[len(captured) - 1])

        with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post):
            response = http_get(pdf_url)

        self.assertEqual(len(captured), 3)
        self.assertNotIn("customHttpRequestHeaders", captured[0])
        self.assertEqual(
            captured[1]["customHttpRequestHeaders"],
            [{"name": "Accept", "value": "application/pdf,*/*"}],
        )
        self.assertEqual(
            captured[2]["customHttpRequestHeaders"],
            [
                {"name": "Accept", "value": "application/pdf,*/*"},
                {"name": "Referer", "value": "https://www.google.com/"},
            ],
        )
        self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_http_get_does_not_scholarhub_route_non_viewcontent(self):
        article_url = "https://scholarhub.ui.ac.id/article/view/1201"
        captured = {}

        def fake_call_with_zyte_api(url, params=None):
            captured["url"] = url
            captured["params"] = params
            return {
                "statusCode": 200,
                "url": article_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "httpResponseBody": base64.b64encode(b"<html>Scholarhub article shell</html>").decode(),
            }

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=fake_call_with_zyte_api):
            response = http_get(article_url)

        self.assertEqual(captured["url"], article_url)
        self.assertEqual(captured["params"]["url"], article_url)
        self.assertNotIn("customHttpRequestHeaders", captured["params"])
        self.assertIsInstance(response.content, str)
        self.assertIn("Scholarhub article shell", response.content)

    def test_http_get_fetches_sba_ojs_pdf_directly(self):
        pdf_url = "https://www.sba.org.br/open_journal_systems/index.php/cba/article/download/4194/3678"
        captured = {}

        class FakeResponse:
            content = b"%PDF-1.5\nbody\n%%EOF"
            headers = {"Content-Type": "application/pdf"}
            status_code = 200
            url = pdf_url

        def fake_get(url, **kwargs):
            captured["url"] = url
            captured["headers"] = kwargs.get("headers")
            return FakeResponse()

        with patch("openalex_taxicab.http_cache.requests.get", side_effect=fake_get):
            with patch("openalex_taxicab.http_cache.call_with_zyte_api") as fake_zyte:
                response = http_get(pdf_url)

        self.assertEqual(captured["url"], pdf_url)
        self.assertEqual(captured["headers"], {"Accept": "application/pdf,*/*"})
        fake_zyte.assert_not_called()
        self.assertEqual(response.url, pdf_url)
        self.assertEqual(response.headers["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_http_get_does_not_sba_route_article_html(self):
        article_url = "https://www.sba.org.br/open_journal_systems/index.php/cba/article/view/4194"
        captured = {}

        def fake_call_with_zyte_api(url, params=None):
            captured["url"] = url
            captured["params"] = params
            return {
                "statusCode": 200,
                "url": article_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "httpResponseBody": base64.b64encode(b"<html>SBA article page</html>").decode(),
            }

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=fake_call_with_zyte_api):
            response = http_get(article_url)

        self.assertEqual(captured["url"], article_url)
        self.assertEqual(captured["params"]["url"], article_url)
        self.assertNotIn("customHttpRequestHeaders", captured["params"])
        self.assertIsInstance(response.content, str)
        self.assertIn("SBA article page", response.content)

    def test_http_get_uses_pdf_body_strategy_for_iop_article_pdf(self):
        pdf_url = "https://iopscience.iop.org/article/10.1088/0951-7715/7/1/008/pdf"
        captured = []

        class FakeResponse:
            def json(self):
                return {
                    "statusCode": 200,
                    "url": pdf_url,
                    "httpResponseHeaders": [{"name": "Content-Type", "value": "application/pdf"}],
                    "httpResponseBody": base64.b64encode(b"%PDF-1.7\nbody\n%%EOF").decode(),
                }

        def fake_post(*args, **kwargs):
            captured.append(kwargs["json"])
            return FakeResponse()

        with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post):
            response = http_get(pdf_url, doi="10.1088/0951-7715/7/1/008")

        self.assertEqual(len(captured), 1)
        self.assertTrue(captured[0]["httpResponseBody"])
        self.assertTrue(captured[0]["httpResponseHeaders"])
        self.assertNotIn("browserHtml", captured[0])
        self.assertEqual(response.url, pdf_url)
        self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_http_get_falls_back_for_iop_article_pdf_strategies(self):
        pdf_url = "https://iopscience.iop.org/article/10.1088/0953-4075/42/12/125102/pdf"
        captured = []
        responses = [
            {
                "statusCode": 200,
                "url": pdf_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "httpResponseBody": base64.b64encode(b"<html>not pdf</html>").decode(),
            },
            {
                "statusCode": 200,
                "url": pdf_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "application/pdf"}],
                "httpResponseBody": base64.b64encode(b"%PDF-1.7\nbody\n%%EOF").decode(),
            },
        ]

        class FakeResponse:
            def __init__(self, data):
                self._data = data

            def json(self):
                return self._data

        def fake_post(*args, **kwargs):
            captured.append(kwargs["json"])
            return FakeResponse(responses[len(captured) - 1])

        with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post):
            response = http_get(pdf_url, doi="10.1088/0953-4075/42/12/125102")

        self.assertEqual(len(captured), 2)
        self.assertNotIn("customHttpRequestHeaders", captured[0])
        self.assertEqual(
            captured[1]["customHttpRequestHeaders"],
            [{"name": "Accept", "value": "application/pdf,*/*"}],
        )
        self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_http_get_asks_iop_for_pdfs_from_datacenter_addresses_only(self):
        # oxjob #1290: IOP takes some default Zyte addresses for a subscriber's and serves PDFs it sells
        for pdf_url in ("https://iopscience.iop.org/article/10.1088/1361-6439/aecf8c/pdf",
                        "http://iopscience.iop.org/0305-4470/16/11/007/pdf/0305-4470_16_11_007.pdf"):
            captured = []

            class FakeResponse:
                def json(self):
                    # a server error first, so http_get tries again: the second attempt must keep to the same addresses
                    if len(captured) <= 3:
                        return {"statusCode": 503, "url": pdf_url}
                    return {"statusCode": 200, "url": pdf_url,
                            "httpResponseBody": base64.b64encode(b"<html>Access this article</html>").decode()}

            def fake_post(*args, **kwargs):
                captured.append(kwargs["json"])
                return FakeResponse()

            with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post), \
                    patch.object(http_get.retry, "sleep"):
                response = http_get(pdf_url)

            self.assertEqual(len(captured), 6)
            self.assertEqual({c.get("ipType") for c in captured}, {"datacenter"})
            self.assertEqual({c["url"] for c in captured}, {pdf_url})
            self.assertIn(b"Access this article", response.content)

    def test_http_get_does_not_iop_route_book_chapter_pdf(self):
        pdf_url = "https://iopscience.iop.org/book/978-1-6817-4465-0/chapter/bk978-1-6817-4465-0ch14/pdf"
        captured = {}

        def fake_call_with_zyte_api(url, params=None):
            captured["url"] = url
            captured["params"] = params
            return {
                "statusCode": 200,
                "url": pdf_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "httpResponseBody": base64.b64encode(b"<html>Paywall</html>").decode(),
            }

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=fake_call_with_zyte_api):
            response = http_get(pdf_url, doi="10.1088/978-1-6817-4465-0ch14")

        self.assertEqual(captured["url"], pdf_url)
        self.assertEqual(captured["params"]["url"], pdf_url)
        self.assertNotIn("customHttpRequestHeaders", captured["params"])
        self.assertIsInstance(response.content, str)
        self.assertIn("Paywall", response.content)

    def test_http_get_uses_pdf_body_strategy_for_acm_pdf(self):
        pdf_url = "https://dl.acm.org/doi/pdf/10.1145/2462197.2462198"
        captured = []

        class FakeResponse:
            def json(self):
                return {
                    "statusCode": 200,
                    "url": pdf_url,
                    "httpResponseHeaders": [{"name": "Content-Type", "value": "application/pdf"}],
                    "httpResponseBody": base64.b64encode(b"%PDF-1.7\nbody\n%%EOF").decode(),
                }

        def fake_post(*args, **kwargs):
            captured.append(kwargs["json"])
            return FakeResponse()

        with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post):
            response = http_get(pdf_url, doi="10.1145/2462197.2462198")

        self.assertEqual(len(captured), 1)
        self.assertTrue(captured[0]["httpResponseBody"])
        self.assertTrue(captured[0]["httpResponseHeaders"])
        self.assertNotIn("browserHtml", captured[0])
        self.assertEqual(response.url, pdf_url)
        self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_http_get_falls_back_for_acm_pdf_strategies(self):
        pdf_url = "https://dl.acm.org/doi/pdf/10.1145/3373477.3373494"
        captured = []
        responses = [
            {
                "statusCode": 200,
                "url": pdf_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "application/pdf"}],
                "httpResponseBody": base64.b64encode(b"<html>not pdf</html>").decode(),
            },
            {"status": 520, "detail": "ban-free response unavailable"},
            {
                "statusCode": 200,
                "url": pdf_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "application/pdf"}],
                "httpResponseBody": base64.b64encode(b"%PDF-1.7\nbody\n%%EOF").decode(),
            },
        ]

        class FakeResponse:
            def __init__(self, data):
                self._data = data

            def json(self):
                return self._data

        def fake_post(*args, **kwargs):
            captured.append(kwargs["json"])
            return FakeResponse(responses[len(captured) - 1])

        with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post):
            response = http_get(pdf_url, doi="10.1145/3373477.3373494")

        self.assertEqual(len(captured), 3)
        self.assertNotIn("customHttpRequestHeaders", captured[0])
        self.assertEqual(
            captured[1]["customHttpRequestHeaders"],
            [{"name": "Accept", "value": "application/pdf,*/*"}],
        )
        self.assertEqual(
            captured[2]["customHttpRequestHeaders"],
            [
                {"name": "Accept", "value": "application/pdf,*/*"},
                {"name": "Referer", "value": "https://www.google.com/"},
            ],
        )
        self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_http_get_does_not_acm_route_epdf_or_showfmpdf(self):
        urls = [
            "https://dl.acm.org/doi/epdf/10.1145/2462197.2462198",
            "https://dl.acm.org/action/showFmPdf?doi=10.1145%2F2462197.2462198",
        ]

        for acm_url in urls:
            with self.subTest(url=acm_url):
                captured = {}

                def fake_call_with_zyte_api(url, params=None):
                    captured["url"] = url
                    captured["params"] = params
                    return {
                        "statusCode": 200,
                        "url": acm_url,
                        "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                        "httpResponseBody": base64.b64encode(b"<html>ACM shell</html>").decode(),
                    }

                with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=fake_call_with_zyte_api):
                    response = http_get(acm_url, doi="10.1145/2462197.2462198")

                self.assertEqual(captured["url"], acm_url)
                self.assertEqual(captured["params"]["url"], acm_url)
                self.assertNotIn("customHttpRequestHeaders", captured["params"])
                self.assertIsInstance(response.content, str)
                self.assertIn("ACM shell", response.content)

    def test_http_get_uses_pdf_body_strategy_for_acs_pdf(self):
        pdf_url = "https://pubs.acs.org/doi/pdf/10.1021/example"
        captured = []

        class FakeResponse:
            def json(self):
                return {
                    "statusCode": 200,
                    "url": pdf_url,
                    "httpResponseHeaders": [{"name": "Content-Type", "value": "application/pdf"}],
                    "httpResponseBody": base64.b64encode(b"%PDF-1.7\nbody\n%%EOF").decode(),
                }

        def fake_post(*args, **kwargs):
            captured.append(kwargs["json"])
            return FakeResponse()

        with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post):
            response = http_get(pdf_url)

        self.assertEqual(len(captured), 1)
        self.assertTrue(captured[0]["httpResponseBody"])
        self.assertTrue(captured[0]["httpResponseHeaders"])
        self.assertNotIn("browserHtml", captured[0])
        self.assertEqual(response.url, pdf_url)
        self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_http_get_falls_back_for_acs_pdf_strategies(self):
        pdf_url = "https://pubs.acs.org/doi/pdf/10.1021/example"
        captured = []
        responses = [
            {
                "statusCode": 200,
                "url": pdf_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "application/pdf"}],
                "httpResponseBody": base64.b64encode(b"<html>not pdf</html>").decode(),
            },
            {
                "statusCode": 200,
                "url": pdf_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "application/pdf"}],
                "httpResponseBody": base64.b64encode(b"%PDF-1.7\nbody\n%%EOF").decode(),
            },
        ]

        class FakeResponse:
            def __init__(self, data):
                self._data = data

            def json(self):
                return self._data

        def fake_post(*args, **kwargs):
            captured.append(kwargs["json"])
            return FakeResponse(responses[len(captured) - 1])

        with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post):
            response = http_get(pdf_url)

        self.assertEqual(len(captured), 2)
        self.assertNotIn("customHttpRequestHeaders", captured[0])
        self.assertEqual(
            captured[1]["customHttpRequestHeaders"],
            [{"name": "Accept", "value": "application/pdf,*/*"}],
        )
        self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_http_get_does_not_acs_route_epdf(self):
        epdf_url = "https://pubs.acs.org/doi/epdf/10.1021/example"
        captured = {}

        def fake_call_with_zyte_api(url, params=None):
            captured["url"] = url
            captured["params"] = params
            return {
                "statusCode": 200,
                "url": epdf_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "httpResponseBody": base64.b64encode(b"<html>ACS shell</html>").decode(),
            }

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=fake_call_with_zyte_api):
            response = http_get(epdf_url, doi="10.1021/example")

        self.assertEqual(captured["url"], epdf_url)
        self.assertEqual(captured["params"]["url"], epdf_url)
        self.assertNotIn("customHttpRequestHeaders", captured["params"])
        self.assertIsInstance(response.content, str)
        self.assertIn("ACS shell", response.content)

    def test_http_get_falls_back_for_peerj_pdf_strategies(self):
        pdf_url = "https://peerj.com/articles/7168.pdf"
        captured = []
        responses = [
            {
                "statusCode": 400,
                "url": pdf_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "httpResponseBody": base64.b64encode(b"<html>not pdf</html>").decode(),
            },
            {
                "statusCode": 400,
                "url": pdf_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "httpResponseBody": base64.b64encode(b"<html>still not pdf</html>").decode(),
            },
            {
                "statusCode": 200,
                "url": pdf_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "application/pdf"}],
                "httpResponseBody": base64.b64encode(b"%PDF-1.7\nbody\n%%EOF").decode(),
            },
        ]

        class FakeResponse:
            def __init__(self, data):
                self._data = data

            def json(self):
                return self._data

        def fake_post(*args, **kwargs):
            captured.append(kwargs["json"])
            return FakeResponse(responses[len(captured) - 1])

        with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post):
            response = http_get(pdf_url, doi="10.7717/peerj.7168")

        self.assertEqual(len(captured), 3)
        self.assertNotIn("customHttpRequestHeaders", captured[0])
        self.assertEqual(
            captured[1]["customHttpRequestHeaders"],
            [{"name": "Accept", "value": "application/pdf,*/*"}],
        )
        self.assertEqual(
            captured[2]["customHttpRequestHeaders"],
            [
                {"name": "Accept", "value": "application/pdf,*/*"},
                {"name": "Referer", "value": "https://www.google.com/"},
            ],
        )
        self.assertEqual(response.url, pdf_url)
        self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_rewrites_jbc_pdf_url_to_fulltext(self):
        self.assertEqual(
            jbc_fulltext_url_from_url("https://www.jbc.org/article/S0021-9258(17)43626-X/pdf"),
            "https://www.jbc.org/article/S0021-9258(17)43626-X/fulltext",
        )

    def test_rewrites_jbc_linkinghub_url_to_fulltext(self):
        self.assertEqual(
            jbc_fulltext_url_from_url("https://linkinghub.elsevier.com/retrieve/pii/S002192581743626X"),
            "https://www.jbc.org/article/S0021-9258(17)43626-X/fulltext",
        )

    def test_rewrites_jbc_doi_url_to_fulltext(self):
        self.assertEqual(
            jbc_fulltext_url_from_url("https://doi.org/10.1016/s0021-9258(17)43626-x"),
            "https://www.jbc.org/article/S0021-9258(17)43626-X/fulltext",
        )

    def test_does_not_rewrite_non_jbc_linkinghub_url(self):
        self.assertIsNone(
            jbc_fulltext_url_from_url("https://linkinghub.elsevier.com/retrieve/pii/S0140673624000012")
        )

    def test_rewrites_elsevier_journal_pdf_viewer_to_fulltext(self):
        self.assertEqual(
            elsevier_journal_fulltext_url_from_pdf_viewer(
                "https://www.gastrojournal.org/article/0016-5085(95)22767-9/pdf"
            ),
            "https://www.gastrojournal.org/article/0016-5085(95)22767-9/fulltext",
        )

    def test_rewrites_cell_press_pdf_viewer_to_fulltext(self):
        # oxjob #1790: 34.7K cell.com DOIs stored the viewer instead of the article (Nov 2026)
        self.assertEqual(
            elsevier_journal_fulltext_url_from_pdf_viewer(
                "https://www.cell.com/cell-reports/pdf/S2211-1247(18)31646-2.pdf"
            ),
            "https://www.cell.com/cell-reports/fulltext/S2211-1247(18)31646-2",
        )

    def test_ignores_non_elsevier_journal_pdf_viewer_url(self):
        for url in (
            "https://example.org/journal/pdf/S2211-1247(18)31646-2.pdf",   # same shape, not cell.com
            "https://www.cell.com/cell-reports/issue/S2211-1247(18)31646-2.pdf",
            "https://www.cell.com/action/showPdf?pii=S2211-1247(18)31646-2",
        ):
            with self.subTest(url):
                self.assertIsNone(elsevier_journal_fulltext_url_from_pdf_viewer(url))

    def test_extracts_sciencedirect_article_url_from_query_pii(self):
        url = (
            "https://pdf.sciencedirectassets.com/286905/1-s2.0-S2238785424X00034/"
            "1-s2.0-S2238785424010007/main.pdf?hash=abc&pii=S2238785424010007"
        )

        self.assertEqual(
            sciencedirect_article_url_from_pdf_asset(url),
            "https://www.sciencedirect.com/science/article/pii/S2238785424010007",
        )

    def test_extracts_sciencedirect_article_url_from_pdf_path(self):
        url = (
            "https://pdf.sciencedirectassets.com/784962/3-s2.0-C20210009482/"
            "3-s2.0-B9780323999717050013/main.pdf?hash=abc"
        )

        self.assertEqual(
            sciencedirect_article_url_from_pdf_asset(url),
            "https://www.sciencedirect.com/science/article/pii/B9780323999717050013",
        )

    def test_ignores_non_sciencedirect_pdf_url(self):
        self.assertIsNone(sciencedirect_article_url_from_pdf_asset("https://example.org/article.pdf?pii=S123"))

    def test_http_get_rewrites_sciencedirect_pdf_asset_before_zyte(self):
        pdf_asset_url = (
            "https://pdf.sciencedirectassets.com/271370/1-s2.0-S0011916424X00132/"
            "1-s2.0-S0011916424005289/main.pdf?hash=abc&pii=S0011916424005289"
        )
        article_url = "https://www.sciencedirect.com/science/article/pii/S0011916424005289"
        captured = {}

        def fake_call_with_zyte_api(url, params=None):
            captured["url"] = url
            captured["params"] = params
            return {
                "statusCode": 200,
                "url": url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "browserHtml": (
                    "<html><head><title>ScienceDirect article</title>"
                    "<meta name=\"citation_title\" content=\"ScienceDirect article\"></head>"
                    "<body><article>Article landing page HTML.</article></body></html>"
                ),
            }

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=fake_call_with_zyte_api):
            response = http_get(pdf_asset_url)

        self.assertEqual(captured["url"], article_url)
        self.assertEqual(captured["params"]["url"], article_url)
        self.assertTrue(captured["params"]["browserHtml"])
        self.assertEqual(response.url, article_url)
        self.assertIn("ScienceDirect article", response.content)

    def test_http_get_renders_sophia_records_and_waits_for_their_meta(self):
        # oxjob #2741: SophiA's validation page passes in a browser that waits for the record's citation meta
        record_url = "https://repositorio.unicamp.br/Acervo/Detalhe/1179590"
        captured = {}

        def fake_call_with_zyte_api(url, params=None):
            captured["params"] = params
            return {
                "statusCode": 200,
                "url": record_url,
                "browserHtml": "<html><head><meta name=\"citation_title\" content=\"Tese\"></head><body></body></html>",
            }

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=fake_call_with_zyte_api):
            http_get(record_url)

        self.assertTrue(captured["params"]["browserHtml"])
        self.assertEqual(captured["params"]["actions"][0]["selector"]["value"], "meta[name='citation_title']")
        for other in ("https://periodicos.sbu.unicamp.br/ojs/index.php/rua/article/view/1", "https://notunicamp.br/x"):
            with self.subTest(other):
                self.assertFalse(is_browser_html_url(other))

    def test_http_get_renders_sciengine_and_waits_for_its_address_list(self):
        # oxjob #3447: SciEngine's byline and author addresses appear only after the Vue app renders
        captured = {}

        def fake_call_with_zyte_api(url, params=None):
            captured["params"] = params
            return {"statusCode": 200, "url": "https://www.sciengine.com/SSV/doi/10.1360/SSV-2026-0307",
                    "browserHtml": "<html><body><div class=\"address-content\"><ul><li>1. A</li></ul></div></body></html>"}

        for url in ("https://doi.org/10.1360/ssv-2026-0307", "https://doi.org/10.3724/j.slxb.20250358",
                    "https://www.sciengine.com/SSV/doi/10.1360/SSV-2026-0307"):
            with self.subTest(url), patch("openalex_taxicab.http_cache.call_with_zyte_api",
                                          side_effect=fake_call_with_zyte_api):
                http_get(url)
                self.assertTrue(captured["params"]["browserHtml"])
                self.assertEqual(captured["params"]["actions"][0]["selector"]["value"], ".address-content li")
        self.assertFalse(is_browser_html_url("https://doi.org/10.13600/x"))

    def test_http_get_waits_on_psycnet_for_its_full_text_redirect(self):
        # oxjob #3447: PsycNET sends a free or open article on to its full text a few seconds after the render
        captured = {}

        def fake_call_with_zyte_api(url, params=None):
            captured["params"] = params
            return {"statusCode": 200, "url": "https://psycnet.apa.org/fulltext/2024-46712-001.html",
                    "browserHtml": "<html><body><table class=\"articleAuthorAffs\"></table></body></html>"}

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=fake_call_with_zyte_api):
            http_get("https://doi.org/10.1037/pro0000552")

        self.assertTrue(captured["params"]["browserHtml"])
        self.assertEqual(captured["params"]["actions"], [{"action": "waitForTimeout", "timeout": 8}])

    def test_http_get_uses_browser_html_for_asme(self):
        article_url = "https://asmedigitalcollection.asme.org/PVP/proceedings/PVP2007/42878/379/324449"
        captured = {}

        def fake_call_with_zyte_api(url, params=None):
            captured["url"] = url
            captured["params"] = params
            return {
                "statusCode": 200,
                "url": "https://asmedigitalcollection.asme.org/PVP/proceedings-abstract/PVP2007/42878/379/324449",
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "browserHtml": (
                    "<html><head><title>ASME article</title>"
                    "<meta name=\"citation_title\" content=\"ASME article\"></head>"
                    "<body><article>Article landing page HTML.</article></body></html>"
                ),
            }

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=fake_call_with_zyte_api):
            response = http_get(article_url)

        self.assertEqual(captured["url"], article_url)
        self.assertTrue(captured["params"]["browserHtml"])
        self.assertTrue(captured["params"]["javascript"])
        self.assertFalse(captured["params"]["httpResponseBody"])
        self.assertEqual(
            response.url,
            "https://asmedigitalcollection.asme.org/PVP/proceedings-abstract/PVP2007/42878/379/324449",
        )
        self.assertIn("ASME article", response.content)

    def test_http_get_uses_browser_html_for_uq_espace(self):
        article_url = "https://espace.library.uq.edu.au/view/UQ:352154"
        captured = {}

        def fake_call_with_zyte_api(url, params=None):
            captured["url"] = url
            captured["params"] = params
            return {
                "statusCode": 200,
                "url": article_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "browserHtml": (
                    "<html><head><title>UQ eSpace article</title>"
                    "<meta name=\"citation_title\" content=\"UQ eSpace article\"></head>"
                    "<body><article>Rendered repository item.</article></body></html>"
                ),
            }

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=fake_call_with_zyte_api):
            response = http_get(article_url)

        self.assertEqual(captured["url"], article_url)
        self.assertTrue(captured["params"]["browserHtml"])
        self.assertTrue(captured["params"]["javascript"])
        self.assertFalse(captured["params"]["httpResponseBody"])
        self.assertEqual(response.url, article_url)
        self.assertIn("UQ eSpace article", response.content)

    def test_http_get_uses_browser_html_for_preprints(self):
        article_url = "https://www.preprints.org/manuscript/202005.0515/v1"
        captured = {}

        def fake_call_with_zyte_api(url, params=None):
            captured["url"] = url
            captured["params"] = params
            return {
                "statusCode": 200,
                "url": article_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "browserHtml": (
                    "<html><head><title>Preprints article</title>"
                    "<meta name=\"citation_title\" content=\"Preprints article\"></head>"
                    "<body><article>Rendered preprint landing page.</article></body></html>"
                ),
            }

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=fake_call_with_zyte_api):
            response = http_get(article_url)

        self.assertEqual(captured["url"], article_url)
        self.assertTrue(captured["params"]["browserHtml"])
        self.assertTrue(captured["params"]["javascript"])
        self.assertFalse(captured["params"]["httpResponseBody"])
        self.assertEqual(response.url, article_url)
        self.assertIn("Preprints article", response.content)

    def test_http_get_rewrites_jbc_linkinghub_to_fulltext_before_zyte(self):
        linkinghub_url = "https://linkinghub.elsevier.com/retrieve/pii/S002192581743626X"
        article_url = "https://www.jbc.org/article/S0021-9258(17)43626-X/fulltext"
        captured = {}

        def fake_call_with_zyte_api(url, params=None):
            captured["url"] = url
            captured["params"] = params
            return {
                "statusCode": 200,
                "url": article_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "httpResponseBody": (
                    "PGh0bWw+PGhlYWQ+PHRpdGxlPkpCQyBhcnRpY2xlPC90aXRsZT48L2hlYWQ+"
                    "PGJvZHk+PGFydGljbGU+Sm91cm5hbCBvZiBCaW9sb2dpY2FsIENoZW1pc3RyeTwvYXJ0aWNsZT48L2JvZHk+PC9odG1sPg=="
                ),
            }

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=fake_call_with_zyte_api):
            response = http_get(linkinghub_url)

        self.assertEqual(captured["url"], article_url)
        self.assertEqual(captured["params"]["url"], article_url)
        self.assertNotIn("browserHtml", captured["params"])
        self.assertEqual(response.url, article_url)
        self.assertIn("JBC article", str(response.content))

    def test_http_get_rewrites_elsevier_pdf_viewer_shell_to_fulltext(self):
        pdf_url = "https://www.gastrojournal.org/article/0016-5085(95)22767-9/pdf"
        fulltext_url = "https://www.gastrojournal.org/article/0016-5085(95)22767-9/fulltext"
        captured = []
        responses = [
            {
                "statusCode": 200,
                "url": pdf_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "browserHtml": (
                    '<!DOCTYPE html><html><head><link rel="stylesheet" '
                    'href="chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/pdf_embedder.css">'
                    "</head><body></body></html>"
                ),
            },
            {
                "statusCode": 200,
                "url": fulltext_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "httpResponseBody": base64.b64encode(
                    b"<html><head><title>Gastroenterology article</title></head>"
                    b"<body><article>Full article landing page text.</article></body></html>"
                ).decode(),
            },
        ]

        def fake_call_with_zyte_api(url, params=None):
            captured.append((url, params))
            return responses[len(captured) - 1]

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=fake_call_with_zyte_api):
            response = http_get(pdf_url, doi="10.1016/0016-5085(95)22767-9")

        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[0][0], pdf_url)
        self.assertEqual(captured[1][0], fulltext_url)
        self.assertEqual(response.url, fulltext_url)
        self.assertIn("Gastroenterology article", str(response.content))


    def _fetch_viewer_then_fulltext(self, pdf_url, fulltext_url, viewer_html, landed_url=None):
        # without a DOI: with one, these links go through the landing-page session (LandingPageSessionViewerTests)
        captured = []
        responses = [
            {
                "statusCode": 200,
                "url": pdf_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "browserHtml": viewer_html,
            },
            {
                "statusCode": 200,
                "url": landed_url or fulltext_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "httpResponseBody": base64.b64encode(
                    b"<html><head><title>The article</title></head><body><article>Full text.</article></body></html>"
                ).decode(),
            },
        ]

        def fake_call_with_zyte_api(url, params=None):
            captured.append((url, params))
            return responses[len(captured) - 1]

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=fake_call_with_zyte_api):
            response = http_get(pdf_url)

        self.assertEqual([c[0] for c in captured], [pdf_url, fulltext_url])
        return response

    def test_http_get_keeps_pdf_viewer_when_fulltext_lands_on_home_page(self):
        response = self._fetch_viewer_then_fulltext(
            "https://www.gastrojournal.org/article/S0016-5085(17)32098-X/pdf",
            "https://www.gastrojournal.org/article/S0016-5085(17)32098-X/fulltext",
            '<!DOCTYPE html><html><!-- the placeholder in the body style is for an optional background-color -->'
            '<head></head><body> </body></html>',
            landed_url="https://www.gastrojournal.org/",
        )
        self.assertEqual(response.url, "https://www.gastrojournal.org/article/S0016-5085(17)32098-X/pdf")
        self.assertTrue(page_class.is_pdf_viewer(response.content))

    def test_http_get_swaps_271_byte_pdf_viewer_for_fulltext(self):
        # oxjob #1790: the empty 271-byte viewer society journals return since ~Oct 2026 (117K DOIs stored it in Oct)
        response = self._fetch_viewer_then_fulltext(
            "https://www.cysticfibrosisjournal.com/article/S1569-1993(24)00001-0/pdf",
            "https://www.cysticfibrosisjournal.com/article/S1569-1993(24)00001-0/fulltext",
            '<!DOCTYPE html><html style="height:100%;width:100%"><!-- the placeholder in the body style is for an '
            'optional background-color --><head></head><body style="height:100%;width:100%;overflow:hidden;margin:0;'
            'padding:0;background-color:rgb(40,40,40);"> </body></html>',
        )
        self.assertEqual(response.url, "https://www.cysticfibrosisjournal.com/article/S1569-1993(24)00001-0/fulltext")
        self.assertIn("The article", str(response.content))

    def test_http_get_swaps_cell_press_pdf_viewer_for_fulltext(self):
        response = self._fetch_viewer_then_fulltext(
            "https://www.cell.com/current-biology/pdf/S0960-9822(95)00080-7.pdf",
            "https://www.cell.com/current-biology/fulltext/S0960-9822(95)00080-7",
            '<!doctype html> <html> <head> <link rel="stylesheet" '
            'href="chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/pdf_embedder.css"> </head> <body></body></html>',
        )
        self.assertEqual(response.url, "https://www.cell.com/current-biology/fulltext/S0960-9822(95)00080-7")
        self.assertIn("The article", str(response.content))
    def test_http_get_uses_browser_html_after_preprints_doi_redirect_even_when_head_403(self):
        doi_url = "https://doi.org/10.20944/preprints202005.0515.v1"
        article_url = "https://www.preprints.org/manuscript/202005.0515/v1"
        captured = {}

        def fake_call_with_zyte_api(url, params=None):
            captured["url"] = url
            captured["params"] = params
            return {
                "statusCode": 200,
                "url": article_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "browserHtml": (
                    "<html><head><title>Preprints article</title>"
                    "<meta name=\"citation_title\" content=\"Preprints article\"></head>"
                    "<body><article>Rendered preprint landing page.</article></body></html>"
                ),
            }

        with patch(
            "openalex_taxicab.http_cache.resolve_doi_redirects",
            return_value={
                "final_url": article_url,
                "redirect_chain": [doi_url, article_url],
                "status_code": 403,
            },
        ), patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=fake_call_with_zyte_api):
            response = http_get(doi_url)

        self.assertEqual(captured["url"], article_url)
        self.assertEqual(captured["params"]["url"], article_url)
        self.assertTrue(captured["params"]["browserHtml"])
        self.assertTrue(captured["params"]["javascript"])
        self.assertFalse(captured["params"]["httpResponseBody"])
        self.assertEqual(response.url, article_url)
        self.assertIn("Preprints article", response.content)

    def test_http_get_uses_browser_html_after_mdpi_doi_redirect_even_when_head_403(self):
        doi_url = "https://doi.org/10.3390/app8030428"
        article_url = "https://www.mdpi.com/2076-3417/8/3/428"
        captured = {}

        def fake_call_with_zyte_api(url, params=None):
            captured["url"] = url
            captured["params"] = params
            return {
                "statusCode": 200,
                "url": article_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "browserHtml": (
                    "<html><head><title>MDPI article</title>"
                    "<meta name=\"citation_title\" content=\"MDPI article\"></head>"
                    "<body><article>Rendered MDPI article with abstract.</article></body></html>"
                ),
            }

        with patch(
            "openalex_taxicab.http_cache.resolve_doi_redirects",
            return_value={
                "final_url": article_url,
                "redirect_chain": [doi_url, article_url],
                "status_code": 403,
            },
        ), patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=fake_call_with_zyte_api):
            response = http_get(doi_url)

        self.assertEqual(captured["url"], article_url)
        self.assertEqual(captured["params"]["url"], article_url)
        self.assertTrue(captured["params"]["browserHtml"])
        self.assertTrue(captured["params"]["javascript"])
        self.assertFalse(captured["params"]["httpResponseBody"])
        self.assertEqual(response.url, article_url)
        self.assertIn("MDPI article", response.content)

    def test_http_get_uses_browser_html_for_ieee_doi_even_when_head_lands_on_202(self):
        # oxjob #1790: Akamai answers plain IEEE Xplore fetches with 202 since mid-June 2026; a browser render passes
        doi_url = "https://doi.org/10.1109/incect72370.2026.11742697"
        article_url = "https://ieeexplore.ieee.org/document/11742697/"
        captured = {}

        def fake_call_with_zyte_api(url, params=None):
            captured["url"] = url
            captured["params"] = params
            return {
                "statusCode": 200,
                "url": article_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                "browserHtml": (
                    "<html><head><title>Deepfake Detection | IEEE Xplore</title></head>"
                    "<body><script>xplGlobal.document.metadata={\"abstract\":\"With the widespread\"};</script>"
                    "</body></html>"
                ),
            }

        with patch(
            "openalex_taxicab.http_cache.resolve_doi_redirects",
            return_value={"final_url": article_url, "redirect_chain": [doi_url, article_url], "status_code": 202},
        ), patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=fake_call_with_zyte_api):
            response = http_get(doi_url)

        self.assertEqual(captured["url"], article_url)
        self.assertTrue(captured["params"]["browserHtml"])
        self.assertTrue(captured["params"]["javascript"])
        self.assertFalse(captured["params"]["httpResponseBody"])
        self.assertIn("Deepfake Detection", response.content)

    def test_ieee_doi_urls_render_in_a_browser_before_resolution(self):
        from openalex_taxicab.http_cache import is_browser_html_url
        self.assertTrue(is_browser_html_url("https://doi.org/10.1109/tac.2021.3105318"))
        self.assertTrue(is_browser_html_url("https://ieeexplore.ieee.org/document/9516913/"))
        self.assertFalse(is_browser_html_url("https://doi.org/10.11091/x"))
        self.assertFalse(is_browser_html_url("https://standards.ieee.org/ieee/802.11/7028/"))

    def test_http_get_uses_landing_page_session_for_journalajess_pdf_download(self):
        pdf_url = "https://journalajess.com/index.php/AJESS/article/download/1023/1998/1621"
        citation_pdf_url = "https://journalajess.com/index.php/AJESS/article/download/1023/1998"
        doi = "10.9734/ajess/2023/v47i31023"
        captured = []

        class FakeResponse:
            def __init__(self, data):
                self._data = data

            def json(self):
                return self._data

        responses = [
            {
                "url": "https://journalajess.com/index.php/AJESS/article/view/1023",
                "browserHtml": (
                    "<html><head>"
                    f"<meta name=\"citation_pdf_url\" content=\"{citation_pdf_url}\">"
                    "</head><body>AJESS article</body></html>"
                ),
            },
            {
                "statusCode": 200,
                "url": citation_pdf_url,
                "httpResponseHeaders": [{"name": "Content-Type", "value": "application/pdf"}],
                "httpResponseBody": base64.b64encode(b"%PDF-1.7\nbody\n%%EOF").decode(),
            },
        ]

        def fake_post(*args, **kwargs):
            captured.append(kwargs["json"])
            return FakeResponse(responses[len(captured) - 1])

        with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post):
            response = http_get(pdf_url, doi=doi)

        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[0]["url"], f"https://doi.org/{doi}")
        self.assertTrue(captured[0]["browserHtml"])
        self.assertTrue(captured[0]["javascript"])
        self.assertIn("session", captured[0])
        self.assertEqual(captured[1]["url"], citation_pdf_url)
        self.assertTrue(captured[1]["httpResponseBody"])
        self.assertEqual(captured[0]["session"], captured[1]["session"])
        self.assertEqual(response.url, citation_pdf_url)
        self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_http_get_fetches_erudit_pdf_directly(self):
        pdf_url = "https://www.erudit.org/en/journals/alterstice/2022-v11-n1-alterstice07243/1091893ar.pdf"
        captured = {}

        class FakeResponse:
            status_code = 200
            url = pdf_url
            content = b"%PDF-1.4\nbody\n%%EOF"
            headers = {"Content-Type": "application/pdf"}

        def fake_get(*args, **kwargs):
            captured["url"] = args[0]
            captured["headers"] = kwargs.get("headers")
            return FakeResponse()

        with patch("openalex_taxicab.http_cache.requests.get", side_effect=fake_get), patch(
            "openalex_taxicab.http_cache.requests.post",
            side_effect=AssertionError("Erudit PDF route should not call Zyte"),
        ):
            response = http_get(pdf_url, doi="10.7202/1091893ar")

        self.assertEqual(captured["url"], pdf_url)
        self.assertEqual(captured["headers"], {"Accept": "application/pdf,*/*"})
        self.assertEqual(response.url, pdf_url)
        self.assertEqual(response.headers["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF-"))


class NvaFileLinkTests(unittest.TestCase):
    """NVA (Norway's national research archive) answers a file link with JSON naming a short-lived presigned S3 URL
    (oxjob #2380)."""

    FILE_LINK = "https://api.nva.unit.no/publication/017c310cab3a-5f71edea/filelink/a42a1026-60e5"
    SIGNED = "https://nva-resource-storage.s3.eu-west-1.amazonaws.com/a42a1026-60e5?presigned=1"

    def _fake_get(self, calls, link_status=200, link_json=None):
        signed = self.SIGNED

        class LinkResponse:
            status_code = link_status
            content = b'{"type":"PresignedUriResponse"}'
            headers = {"Content-Type": "application/json"}

            def json(self):
                return {"type": "PresignedUriResponse", "id": signed} if link_json is None else link_json

        class FileResponse:
            status_code = 200
            url = signed
            content = b"%PDF-1.7\nbody\n%%EOF"
            headers = {"Content-Type": "application/pdf"}

        def fake_get(*args, **kwargs):
            calls.append((args[0], kwargs.get("headers")))
            return LinkResponse() if "/filelink/" in args[0] else FileResponse()

        return fake_get

    def test_url_match(self):
        self.assertTrue(_is_nva_file_url(self.FILE_LINK))
        self.assertFalse(_is_nva_file_url("https://api.nva.unit.no/publication/017c310cab3a-5f71edea"))
        self.assertFalse(_is_nva_file_url("https://nva.sikt.no/registration/017c310cab3a-5f71edea"))
        self.assertFalse(_is_nva_file_url("https://example.org/publication/x/filelink/y"))

    def test_follows_presigned_url_and_keeps_file_link(self):
        calls = []
        with patch("openalex_taxicab.http_cache.requests.get", side_effect=self._fake_get(calls)), patch(
            "openalex_taxicab.http_cache.requests.post",
            side_effect=AssertionError("NVA file route should not call Zyte"),
        ):
            response = http_get(self.FILE_LINK)

        self.assertEqual([c[0] for c in calls], [self.FILE_LINK, self.SIGNED])
        self.assertEqual(calls[0][1], {"Accept": "application/json"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.url, self.FILE_LINK)
        self.assertEqual(response.headers["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_runs_on_retry_attempts_too(self):
        calls = []
        with patch("openalex_taxicab.http_cache.requests.get", side_effect=self._fake_get(calls)):
            response = http_get(self.FILE_LINK, attempt_n=1, force_direct=True)
        self.assertEqual(len(calls), 2)
        self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_removed_file_passes_status_on(self):
        calls = []
        with patch("openalex_taxicab.http_cache.requests.get", side_effect=self._fake_get(calls, link_status=404)):
            response = http_get(self.FILE_LINK)
        self.assertEqual(len(calls), 1)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.url, self.FILE_LINK)

    def test_no_presigned_url_is_a_failure(self):
        calls = []
        with patch("openalex_taxicab.http_cache.requests.get",
                   side_effect=self._fake_get(calls, link_json={"type": "Problem"})):
            response = http_get(self.FILE_LINK)
        self.assertEqual(len(calls), 1)
        self.assertEqual(response.status_code, 520)
        self.assertEqual(response.content, b"")


class NeurologyLandingPageRouteTests(unittest.TestCase):
    def test_neurology_pdf_urls_route_through_landing_page(self):
        for url in (
            "https://www.neurology.org/doi/pdfdirect/10.1212/WN9.0000000000000152",
            "https://www.neurology.org/doi/pdf/10.1212/WN9.0000000000000152",
            "https://n.neurology.org/content/94/15/e1620.full.pdf",
        ):
            with self.subTest(url=url):
                self.assertTrue(_should_use_landing_page_rewrite(url))

    def test_neurology_landing_pages_do_not_route(self):
        self.assertFalse(
            _should_use_landing_page_rewrite(
                "https://www.neurology.org/doi/10.1212/WN9.0000000000000152"
            )
        )

    def test_citation_pdf_url_upgraded_to_pdfdirect(self):
        # n.neurology.org/content/*.full.pdf -> landing page advertises /doi/pdf/,
        # which serves HTML; the session fetch must ask for /doi/pdfdirect/ instead.
        caller_url = "https://n.neurology.org/content/neurology/99/12/531.full.pdf"
        doi = "10.1212/wnl.0000000000201015"
        meta = f'<meta name="citation_pdf_url" content="https://www.neurology.org/doi/pdf/{doi}">'
        requested = []

        class FakeResponse:
            def __init__(self, payload):
                self._payload = payload

            def json(self):
                return self._payload

        def fake_post(*args, **kwargs):
            body = kwargs["json"]
            requested.append(body["url"])
            if body.get("browserHtml"):
                return FakeResponse({"url": caller_url, "browserHtml": meta})
            return FakeResponse({
                "url": body["url"],
                "httpResponseHeaders": [{"name": "Content-Type", "value": "application/pdf"}],
                "httpResponseBody": base64.b64encode(b"%PDF-1.7\nbody\n%%EOF").decode(),
            })

        with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post), \
                patch("openalex_taxicab.http_cache._download_pdf", return_value=(200, None)):
            response = http_get(caller_url, doi=doi)

        self.assertEqual(requested[0], f"https://doi.org/{doi}")
        self.assertEqual(requested[1], f"https://www.neurology.org/doi/pdfdirect/{doi}")
        self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_hosts_that_ban_the_plain_fetch_route_through_landing_page(self):
        from openalex_taxicab.http_cache import needs_longer_budget
        for url in (
            "https://pubs.rsc.org/an/article-pdf/doi/10.1039/D6AN00664G/15329236/d6an00664g.pdf",
            "https://pubs.aip.org/aip/acp/article-pdf/doi/10.1063/12.0047819/21232723/010002_1_12.0047819.pdf",
            "https://pubs.acs.org/aabmcb/article-pdf/doi/10.1021/acsabm.6c00930/69581190/mt-2026-00930a.pdf",
            "https://www.jacc.org/doi/pdf/10.1016/j.jacadv.2024.100966?download=true",
            "https://www.cell.com/iscience/pdf/S2589-0042(26)03584-4.pdf",
            "https://www.thelancet.com/pdfs/journals/ebiom/PIIS2352-3964(14)00015-2.pdf",
            "https://www.ajconline.org/article/S0002-9149(00)01098-5/pdf",
            "http://www.jacionline.org/article/S0091-6749%2808%2901354-7/pdf",
            "http://www.techvir.com/article/S1089251623000094/pdf",
        ):
            with self.subTest(url=url):
                self.assertTrue(_should_use_landing_page_rewrite(url))
                self.assertTrue(needs_longer_budget(url, "10.1/x"))
                self.assertFalse(needs_longer_budget(url))  # without a DOI there is no landing page to start from
        for url in (
            "https://pubs.rsc.org/en/content/articlelanding/2026/an/d6an00664g",
            "https://www.ajconline.org/article/S0002-9149(00)01098-5/fulltext",
            "https://www.jbc.org/article/S0021-9258(26)02685-2/pdf",  # goes to the full-text page
        ):
            with self.subTest(url=url):
                self.assertFalse(_should_use_landing_page_rewrite(url))
        # hosts that were in the session route before keep the usual budget
        self.assertFalse(needs_longer_budget("https://www.mdpi.com/2673-4095/8/1/2/pdf", "10.3390/x"))

    def test_unlisted_host_pdf_url_does_not_route(self):
        self.assertFalse(
            _should_use_landing_page_rewrite(
                "https://www.frontiersin.org/articles/10.3389/fviro.2022.994843/pdf"
            )
        )


class LandingPageSessionViewerTests(unittest.TestCase):
    """A closed article on an Elsevier journal site: the session's PDF request may get an empty PDF viewer."""
    PDF_URL = "https://www.cysticfibrosisjournal.com/article/S1569-1993(24)00001-0/pdf"
    DOI = "10.1016/s1569-1993(24)00001-0"
    VIEWER = ('<!DOCTYPE html><html style="height:100%;width:100%"><!-- the placeholder in the body style is for an '
              'optional background-color --><head></head><body> </body></html>')

    def _get(self, landing_url, body):
        payloads = [
            {"url": landing_url, "browserHtml": "<html><title>The article</title><p>Text.</p></html>"},
            {"url": self.PDF_URL, "statusCode": 200, "httpResponseHeaders": [],
             "httpResponseBody": base64.b64encode(body).decode()},
        ]
        requested = []

        def fake_post(*args, **kwargs):
            requested.append(kwargs["json"])
            return Mock(json=lambda payload=payloads[len(requested) - 1]: payload)

        with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post), \
                patch("openalex_taxicab.http_cache._download_pdf", return_value=(200, None)):
            response = http_get(self.PDF_URL, doi=self.DOI)
        self.assertEqual([r["url"] for r in requested], [f"https://doi.org/{self.DOI}", self.PDF_URL])
        self.assertEqual(len({r["session"]["id"] for r in requested}), 1)
        return response

    def test_pdf_is_returned(self):
        response = self._get("https://www.cysticfibrosisjournal.com/article/x/fulltext", b"%PDF-1.7\nbody\n%%EOF")
        self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_viewer_gives_the_article_page_already_rendered(self):
        landing_url = "https://www.cysticfibrosisjournal.com/article/S1569-1993(24)00001-0/fulltext"
        response = self._get(landing_url, self.VIEWER.encode())
        self.assertEqual((response.url, response.status_code), (landing_url, 200))
        self.assertIn("The article", response.content)

    def test_viewer_is_kept_when_the_landing_page_is_the_home_page(self):
        response = self._get("https://www.cysticfibrosisjournal.com/", self.VIEWER.encode())
        self.assertEqual(response.url, self.PDF_URL)
        self.assertTrue(page_class.is_pdf_viewer(response.content))


class SessionFileDownloadTests(unittest.TestCase):
    """oxjob #1712: in a session, the PDF is asked for as a file download, which has no 10 MB limit."""
    URL = "https://academic.oup.com/nar/advance-article-pdf/doi/10.1093/nar/gkag1174/73939553/gkag1174.pdf"
    DOI = "10.1093/nar/gkag1174"

    def _get(self, status=200, body=b"", error=None, api_body=b"<html>The article</html>"):
        """http_get with the download answering (status, body) or raising; returns (response, API requests, get kwargs)."""
        posts, gets = [], []

        def fake_post(*args, **kwargs):
            posts.append(kwargs["json"])
            if "browserHtml" in kwargs["json"]:
                return Mock(json=lambda: {"url": "https://academic.oup.com/nar/article/x", "browserHtml": "<html></html>"})
            return Mock(json=lambda: {"url": self.URL + "?final", "statusCode": 200, "httpResponseHeaders": [],
                                      "httpResponseBody": base64.b64encode(api_body).decode()})

        def fake_get(url, **kwargs):
            gets.append((url, kwargs))
            if error:
                raise error
            chunks = [body[i:i + 65536] for i in range(0, len(body), 65536)]
            return Mock(status_code=status, headers={"content-type": "application/pdf"}, content=body, raw=None,
                        iter_content=lambda n: iter(chunks))

        deadline.start(budget=90)
        try:
            with patch("openalex_taxicab.http_cache.requests.post", side_effect=fake_post), \
                    patch("openalex_taxicab.http_cache.requests.get", side_effect=fake_get), \
                    patch.dict("os.environ", {"ZYTE_API_KEY": "k3y"}):
                response = http_cache._fetch_via_landing_page(self.URL, self.DOI)
        finally:
            deadline.clear()
        self.assertEqual(http_cache._range_bytes_in_flight, 0)
        return response, posts, gets

    def test_big_pdf_comes_whole_in_the_session_of_the_landing_page(self):
        body = b"%PDF-1.7\n" + b"x" * 25_000_000 + b"\n%%EOF"
        response, posts, gets = self._get(body=body)
        self.assertEqual((response.status_code, response.url, response.content == body), (200, self.URL, True))
        self.assertEqual(len(posts), 1)  # the landing page only
        url, kwargs = gets[0]
        self.assertEqual(url, self.URL)
        self.assertEqual(kwargs["headers"], {"Zyte-File-Download": "True", "Zyte-Session-ID": posts[0]["session"]["id"]})
        self.assertEqual(kwargs["proxies"]["https"], "https://k3y:@api.zyte.com:8014")
        self.assertEqual(kwargs["verify"], http_cache.ZYTE_PROXY_CA_BUNDLE)

    def test_a_page_instead_of_a_pdf_is_asked_for_through_the_api(self):
        for status in (200, 403, 500):
            with self.subTest(status=status):
                response, posts, _ = self._get(status=status, body=b"<html>Get access</html>")
                self.assertEqual(response.url, self.URL + "?final")
                self.assertIn("The article", response.content)
                self.assertEqual(posts[0]["session"], posts[1]["session"])

    def test_a_ban_ends_the_session_so_nothing_more_is_asked(self):
        response, posts, _ = self._get(status=520, body=b"{}")
        self.assertEqual((response.status_code, len(posts)), (520, 1))

    def test_a_file_over_the_cap_or_without_room_is_dropped(self):
        body = b"%PDF-1.7\n" + b"x" * 12_000_000
        with patch("openalex_taxicab.http_cache.RANGE_MAX_PDF_BYTES", 11_000_000):
            response, posts, _ = self._get(body=body)
        self.assertEqual((response.status_code, len(posts)), (520, 1))
        with patch("openalex_taxicab.http_cache.RANGE_INFLIGHT_BYTES", 5_000_000):
            response, posts, _ = self._get(body=body)
        self.assertEqual((response.status_code, len(posts)), (520, 1))

    def _download(self, size, content_length=False, budget=None):
        """_download_pdf of a fake `size`-byte file: (status, bytes read, closed)."""
        read, chunk = [], b"%PDF-" + b"x" * (1_000_000 - 5)

        def chunks(n):
            for start in range(0, size, len(chunk)):
                read.append(min(len(chunk), size - start))
                yield chunk[:read[-1]]

        resp = Mock(status_code=200, headers={"Content-Length": str(size)} if content_length else {}, raw=None,
                    iter_content=chunks)
        deadline.start(budget=budget) if budget else deadline.clear()
        try:
            with patch("openalex_taxicab.http_cache.requests.get", return_value=resp):
                status, _ = http_cache._download_pdf(self.URL)
        finally:
            deadline.clear()
        self.assertEqual(http_cache._range_bytes_in_flight, 0)
        return status, sum(read), resp.close.called

    def test_the_size_limit_holds_with_and_without_a_budget(self):
        for budget in (None, 60):
            for size in (92_000_000, 92_500_000, 100_000_000):  # 11 whole 8 MiB reservations end at 92.3 MB
                with self.subTest(budget=budget, size=size):
                    self.assertEqual(self._download(size, budget=budget)[:2], (200, size))
            with self.subTest(budget=budget, size="over"):
                status, read, closed = self._download(150_000_000, budget=budget)
                self.assertEqual((status, closed), (http_cache.FILE_REFUSED, True))
                self.assertLessEqual(read, 101_000_000)
                # a size the site names is refused before the body
                self.assertEqual(self._download(100_000_001, content_length=True, budget=budget),
                                 (http_cache.FILE_REFUSED, 0, True))

    def test_a_broken_connection_falls_back_to_the_api_and_never_logs_the_key(self):
        error = requests.exceptions.ProxyError("Cannot connect to https://k3y:@api.zyte.com:8014")
        with self.assertLogs(http_cache.logger, "WARNING") as logs:
            response, posts, _ = self._get(error=error, api_body=b"%PDF-1.7\nsmall\n%%EOF")
        self.assertTrue(response.content.startswith(b"%PDF-"))
        self.assertNotIn("k3y", "".join(logs.output))

    def test_out_of_time_carries_nothing_of_the_failed_call(self):
        with self.assertRaises(deadline.DeadlineExceeded) as caught:
            self._get(error=deadline.DeadlineExceeded("k3y"))
        error = caught.exception
        self.assertIsNone(error.__cause__ or error.__context__)
        self.assertNotIn("k3y", str(error))

    def test_a_blocked_read_through_a_tls_proxy_is_woken(self):
        real = Mock(spec=["shutdown"])
        transport = types.SimpleNamespace(socket=real)  # urllib3's SSLTransport: a socket inside, no shutdown()
        http_cache._wake_blocked_read(Mock(raw=Mock(connection=Mock(sock=transport))))
        real.shutdown.assert_called_once()

    def test_the_ca_bundle_holds_the_usual_roots_and_zytes(self):
        with open(http_cache.ZYTE_PROXY_CA_BUNDLE) as f:
            bundle = f.read()
        self.assertGreater(bundle.count("BEGIN CERTIFICATE"), 50)
        with open(os.path.join(os.path.dirname(http_cache.__file__), "zyte-ca.crt")) as f:
            self.assertIn(f.read(), bundle)

    def test_oxford_gets_the_longer_budget(self):
        self.assertTrue(http_cache.needs_longer_budget(self.URL, self.DOI))
        self.assertFalse(http_cache.needs_longer_budget("https://academic.oup.com/nar/article/54/1/1/1", self.DOI))


class ZenodoFileDownloadTests(unittest.TestCase):
    """oxjob #1712: a Zenodo PDF is asked for as a file download, without a session; anything else as before."""
    URL = "https://zenodo.org/records/24384352/files/sato2026city2graph.pdf"

    def _get(self, url, download):
        with patch("openalex_taxicab.http_cache._download_pdf", return_value=download) as downloads, \
                patch("openalex_taxicab.http_cache.call_with_zyte_api", return_value={
                    "statusCode": 200, "url": url, "httpResponseHeaders": [],
                    "httpResponseBody": base64.b64encode(b"<html>Restricted</html>").decode()}) as api:
            return http_get(url), downloads, api

    def test_a_pdf_needs_no_plain_fetch(self):
        pdf = ResponseObject(content=b"%PDF-1.7\nbody\n%%EOF", headers=[], status_code=200, url=self.URL)
        response, downloads, api = self._get(self.URL, (200, pdf))
        self.assertIs(response, pdf)
        downloads.assert_called_once_with(self.URL, first_byte_timeout=http_cache.ZENODO_FIRST_BYTE_SECONDS)
        api.assert_not_called()

    def test_no_pdf_goes_on_to_the_plain_fetch(self):
        for status in (200, 403, 520, None):
            with self.subTest(status=status):
                response, _, api = self._get(self.URL, (status, None))
                api.assert_called_once()
                self.assertIn("Restricted", response.content)

    def test_a_file_refused_for_size_ends_there(self):
        response, _, api = self._get(self.URL, (http_cache.FILE_REFUSED, None))
        self.assertEqual(response.status_code, 520)
        api.assert_not_called()

    def test_a_render_keeps_its_route(self):
        with patch("openalex_taxicab.http_cache._may_be_big_file", return_value=False):
            _, downloads, api = self._get(self.URL, (200, None))
        downloads.assert_not_called()
        api.assert_called_once()

    def _slow_server(self, first_byte, between):
        """A local site that waits before its answer, and again between the two halves of its body."""
        body = b"%PDF-1.7\n" + b"x" * 200_000 + b"\n%%EOF"

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                try:
                    time.sleep(first_byte)
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body[:100_000])
                    self.wfile.flush()
                    time.sleep(between)
                    self.wfile.write(body[100_000:])
                except OSError:
                    pass  # the client gave up

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/a.pdf", body

    def test_a_late_first_byte_leaves_time_for_the_plain_fetch(self):
        real_get = requests.get
        slow, _ = self._slow_server(first_byte=2, between=0)
        deadline.start(budget=20)
        self.addCleanup(deadline.clear)
        with patch("openalex_taxicab.http_cache.requests.get",
                   side_effect=lambda url, **k: real_get(slow, timeout=k["timeout"], stream=k["stream"])), \
                patch("openalex_taxicab.http_cache.ZENODO_FIRST_BYTE_SECONDS", 0.5), \
                patch("openalex_taxicab.http_cache.call_with_zyte_api", return_value={
                    "statusCode": 200, "url": self.URL, "httpResponseHeaders": [],
                    "httpResponseBody": base64.b64encode(b"%PDF-1.7\nplain\n%%EOF").decode()}) as api:
            response = http_get(self.URL)
        api.assert_called_once()
        self.assertIn(b"plain", response.content)

    def test_once_bytes_flow_a_pause_longer_than_the_first_byte_cap_is_fine(self):
        url, body = self._slow_server(first_byte=0, between=1.5)
        for budget in (None, 20):
            with self.subTest(budget=budget):
                deadline.start(budget=budget) if budget else deadline.clear()
                self.addCleanup(deadline.clear)
                _, got = http_cache.get_within_budget(url, on_size=lambda n: None, first_byte_timeout=0.5)
                self.assertEqual(got, body)

    def test_only_pdf_links_of_records(self):
        for url in (self.URL, self.URL + "?download=1", "https://zenodo.org/records/1/files/a%20b.PDF"):
            self.assertTrue(http_cache._is_zenodo_pdf_url(url), url)
        for url in ("https://zenodo.org/records/24384352", "https://zenodo.org/records/1/files/data.zip",
                    "https://example.org/?u=https://zenodo.org/records/1/files/a.pdf",
                    "https://zenodo.org/records/1/files/data.zip?name=a.pdf"):
            self.assertFalse(http_cache._is_zenodo_pdf_url(url), url)

    def test_no_session_header_without_a_session(self):
        with patch("openalex_taxicab.http_cache.requests.get", return_value=Mock(
                status_code=200, headers={}, iter_content=lambda n: iter([b"%PDF-1.7\nbody\n%%EOF"]))) as get:
            status, pdf = http_cache._download_pdf(self.URL)
        self.assertEqual((status, pdf.url), (200, self.URL))
        self.assertEqual(get.call_args.kwargs["headers"], {"Zyte-File-Download": "True"})


# Elsevier linkinghub's "Redirecting" stub as stored (taxicab_id 3a22c679-f8f3-4f13-8569-390abe45ff86), trimmed
_LINKINGHUB_STUB = (
    '<html><head><meta charset="utf-8"><meta HTTP-EQUIV="REFRESH" content="2; url=\'/retrieve/articleSelectPrefsTemp?'
    'Redirect=https%3A%2F%2Fredjournal.org%2Fretrieve%2Fpii%2FS0360301626016445&amp;key=f309\'"/><title>Redirecting</title>'
    '</head><body onload="autoRedirectToURL();"><tr style="display:none;"><td colspan="2"><input type="hidden" '
    'name="redirectURL" value="https%3A%2F%2Fredjournal.org%2Fretrieve%2Fpii%2FS0360301626016445" id="redirectURL"/>'
    '</td></tr><input type="hidden" name="key" value="f309" id="key"/></body></html>'
)
_LINKINGHUB_URL = "https://linkinghub.elsevier.com/retrieve/pii/S0360301626016445"


class LinkinghubStubTests(unittest.TestCase):
    """oxjob #1790: the stub is followed to its target instead of stored as the article page."""

    def test_stub_target_is_returned(self):
        r = ResponseObject(content=_LINKINGHUB_STUB, headers=[], status_code=200, url=_LINKINGHUB_URL)
        self.assertEqual(linkinghub_redirect(r), "https://redjournal.org/retrieve/pii/S0360301626016445")

    def test_sciencedirect_target(self):
        stub = _LINKINGHUB_STUB.replace(
            "https%3A%2F%2Fredjournal.org%2Fretrieve%2Fpii%2FS0360301626016445",
            "https%3A%2F%2Fwww.sciencedirect.com%2Fscience%2Farticle%2Fpii%2FS0016236126029170%3Fvia%253Dihub")
        r = ResponseObject(content=stub.encode(), headers=[], status_code=200, url=_LINKINGHUB_URL)
        self.assertEqual(linkinghub_redirect(r),
                         "https://www.sciencedirect.com/science/article/pii/S0016236126029170?via%3Dihub")

    def test_only_on_linkinghub_and_never_back_to_it(self):
        elsewhere = ResponseObject(content=_LINKINGHUB_STUB, headers=[], status_code=200, url="https://example.org/a")
        self.assertIsNone(linkinghub_redirect(elsewhere))
        loop = _LINKINGHUB_STUB.replace("https%3A%2F%2Fredjournal.org", "https%3A%2F%2Flinkinghub.elsevier.com")
        self.assertIsNone(linkinghub_redirect(ResponseObject(content=loop, headers=[], status_code=200, url=_LINKINGHUB_URL)))
        article = ResponseObject(content="<html><title>An article</title></html>", headers=[], status_code=200,
                                 url=_LINKINGHUB_URL)
        self.assertIsNone(linkinghub_redirect(article))

    def test_http_get_follows_the_stub(self):
        def zyte(url, params):
            body = _LINKINGHUB_STUB if "linkinghub" in url else "<html><title>The article</title></html>"
            final = _LINKINGHUB_URL if "linkinghub" in url else "https://redjournal.org/article/S0360301626016445/fulltext"
            return {"statusCode": 200, "url": final, "httpResponseHeaders": [],
                    "httpResponseBody": base64.b64encode(body.encode()).decode()}

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=zyte) as calls:
            r = http_get(_LINKINGHUB_URL)
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(calls.call_args_list[1].args[0], "https://redjournal.org/retrieve/pii/S0360301626016445")
        self.assertIn("The article", r.content)


# USP's theses site's "Redirecionando..." stub as stored (taxicab_id 88241ea0-7a5a-490d-bc8f-5bcd71d0ee71, 1,195 bytes)
_USP_STUB = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <!-- Google Tag Manager -->
  <script>
  (function(w,d,s,l,i){
      w[l]=w[l]||[];w[l].push({'gtm.start': new Date().getTime(),event:'gtm.js'});
      var f=d.getElementsByTagName(s)[0],
          j=d.createElement(s),
          dl=l!='dataLayer'?'&l='+l:'';
      j.async=true;
      j.src='https://www.googletagmanager.com/gtm.js?id='+i+dl;f.parentNode.insertBefore(j,f);
  })(window,document,'script','dataLayer','GTM-TK26HK5H');
  </script>
  <!-- End Google Tag Manager -->
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Redirecionando...</title>
  <meta http-equiv="refresh" content="0;url=./pt-br.html">
  <script>
    (function () {
      var lang = new URLSearchParams(window.location.search).get('lang') || 'pt-br';
      window.location.replace('./' + lang + '.html');
    })();
  </script>
</head>
<body>
  <!-- Google Tag Manager (noscript) -->
  <noscript>
  <iframe src='https://www.googletagmanager.com/ns.html?id=GTM-TK26HK5H'
  height='0' width='0' style='display:none;visibility:hidden'></iframe>
  </noscript>
  <!-- End Google Tag Manager (noscript) -->
</body>
</html>
"""
_USP_URL = "https://teses.usp.br/teses/disponiveis/11/11140/tde-16082012-105301/"
_USP_TARGET = "https://teses.usp.br/teses/disponiveis/11/11140/tde-16082012-105301/pt-br.html"
_USP_THESIS = ('<html><head><title>Tese</title><meta name="citation_author" content="Silva, A.">'
               '<meta name="citation_pdf_url" content="https://teses.usp.br/x.pdf"></head><body>Resumo</body></html>')


def _stub(refresh_tag, title="Redirecting"):
    return f'<html><head><title>{title}</title>{refresh_tag}</head><body></body></html>'


def _page(content, url, status_code=200):
    return ResponseObject(content=content, headers=[], status_code=status_code, url=url)


class MetaRefreshStubTests(unittest.TestCase):
    """oxjob #2739: a same-site, zero-delay meta-refresh stub is followed once instead of stored as the page."""

    def test_usp_stub_target(self):
        self.assertEqual(meta_refresh_redirect(_page(_USP_STUB, _USP_URL)), _USP_TARGET)
        self.assertEqual(meta_refresh_redirect(_page(_USP_STUB.encode(), _USP_URL)), _USP_TARGET)

    def test_tag_and_value_spellings(self):
        url = "https://www.example.org/record/1"
        for tag in ('<META HTTP-EQUIV="Refresh" CONTENT="0; URL=/record/1/full">',
                    "<meta http-equiv='refresh' content='0;url=/record/1/full'>",
                    '<meta content="0; url=\'/record/1/full\'" http-equiv="refresh">',
                    '<meta http-equiv="refresh" content="0;URL=https://example.org/record/1/full">'):
            self.assertIn(meta_refresh_redirect(_page(_stub(tag), url)),
                          ("https://www.example.org/record/1/full", "https://example.org/record/1/full"), tag)

    def test_www_aside_the_host_must_match(self):
        tag = '<meta http-equiv="refresh" content="0; url=https://www.ec.europa.eu/research/doc?id=1&amp;x=2">'
        self.assertEqual(meta_refresh_redirect(_page(_stub(tag), "https://ec.europa.eu/info/doc")),
                         "https://www.ec.europa.eu/research/doc?id=1&x=2")

    def test_never_another_host(self):
        for tag, url in (
                ('<meta http-equiv="Refresh" content="0; URL=https://login.microsoftonline.com/jsdisabled" />',
                 "https://repo.example.edu/item/1"),
                ("<meta http-equiv='refresh' content='0;url=https://www.bibliomed.org/x'>",
                 "https://www.ejmanager.com/mnstemps/1/1.pdf"),
                ('<meta http-equiv="refresh" content="0; url=http://escholarship.mcgill.ca/x">',
                 "http://digitool.library.mcgill.ca/R/?func=1"),
                ('<meta http-equiv="refresh" content="0; url=https://uwm.edu/libraries/retired/">',
                 "https://dc.uwm.edu/etd/1"),
                ('<meta http-equiv="refresh" content="0; url=https://www.gov.br/jbrj/pt-br/x">',
                 "https://rodriguesia.jbrj.gov.br/x"),
                ('<meta http-equiv="refresh" content="0; url=&#39;https://web.belga.press/share/1&#39;">',
                 "https://share.belga.press/news/1"),
                ('<meta http-equiv="refresh" content="0; url=https://cow.example-spam.casa/index.php">',
                 "https://doisrpska.nub.rs/index.php/x")):
            self.assertIsNone(meta_refresh_redirect(_page(_stub(tag), url)), tag)

    def test_only_zero_delay(self):
        for content in ("1; url=/x", "2;url=/x", "30", "1200; URL=https://bvbr.bib-bvb.de:443/F"):
            tag = f'<meta http-equiv="refresh" content="{content}">'
            self.assertIsNone(meta_refresh_redirect(_page(_stub(tag), "https://bvbr.bib-bvb.de/F/1")), content)

    def test_not_inside_noscript_not_big_not_self_not_walled(self):
        url = "https://site.example.org/a/"
        noscript = _stub('<noscript><meta http-equiv="refresh" content="0;url=/a/?nojs=1"></noscript>')
        self.assertIsNone(meta_refresh_redirect(_page(noscript, url)))
        big = _stub('<meta http-equiv="refresh" content="0;url=/a/full">').replace(
            '<body>', '<body>' + 'x' * 5000)
        self.assertIsNone(meta_refresh_redirect(_page(big, url)))
        self.assertIsNone(meta_refresh_redirect(_page(_stub('<meta http-equiv="refresh" content="0;url=./">'), url)))
        home = _stub('<meta http-equiv="refresh" content="0;url=https://site.example.org/">')
        self.assertIsNone(meta_refresh_redirect(_page(home, url)))
        login = _stub('<meta http-equiv="refresh" content="0;url=/login-hol">', title="Sign in")
        self.assertIsNone(meta_refresh_redirect(_page(login, url)))
        self.assertIsNone(meta_refresh_redirect(_page(_USP_STUB, _USP_URL, status_code=404)))
        self.assertIsNone(meta_refresh_redirect(_page(b"%PDF-1.7 0;url=./pt-br.html", _USP_URL)))
        bad_scheme = _stub('<meta http-equiv="refresh" content="0;url=javascript:void(0)">')
        self.assertIsNone(meta_refresh_redirect(_page(bad_scheme, url)))

    def test_inert_markup_is_not_a_refresh(self):
        url = "https://site.example.org/a/"
        for head in ('<!-- <meta http-equiv="refresh" content="0;url=/a/full"> -->',
                     '<script>var s = \'<meta http-equiv="refresh" content="0;url=/a/full">\';</script>',
                     '<meta data-http-equiv="refresh" content="0;url=/a/full">',
                     '<meta http-equiv="refresh-disabled" content="0;url=/a/full">',
                     '<meta http-equiv="refresh" data-content="0;url=/a/full">'):
            self.assertIsNone(meta_refresh_redirect(_page(_stub(head), url)), head)
        quoted_gt = _stub('<meta name="x" content="a > b"><meta http-equiv="refresh" content="0;url=/a/full">')
        self.assertEqual(meta_refresh_redirect(_page(quoted_gt, url)), "https://site.example.org/a/full")

    def test_whole_delay_must_be_zero_and_fragments_dont_count(self):
        url = "https://site.example.org/a/#top"
        for delay in ("0.5", ".5", "05"):
            tag = f'<meta http-equiv="refresh" content="{delay};url=/a/full">'
            self.assertIsNone(meta_refresh_redirect(_page(_stub(tag), url)), delay)
        zero = _stub('<meta http-equiv="refresh" content="0.0;url=/a/full#main">')
        self.assertEqual(meta_refresh_redirect(_page(zero, url)), "https://site.example.org/a/full")
        self.assertIsNone(meta_refresh_redirect(_page(_stub('<meta http-equiv="refresh" content="0;url=#new">'), url)))

    def test_target_that_redirects_to_another_site_keeps_the_stub(self):
        def zyte(url, params):
            final = "https://login.example-sso.com/auth" if url.endswith("pt-br.html") else url
            body = "<html><title>Entrar</title></html>" if url.endswith("pt-br.html") else _USP_STUB
            return {"statusCode": 200, "url": final, "httpResponseHeaders": [],
                    "httpResponseBody": base64.b64encode(body.encode()).decode()}

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=zyte) as calls:
            r = http_get(_USP_URL)
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(r.url, _USP_URL)
        self.assertIn("Redirecionando", r.content)

    def test_failing_target_is_asked_twice_and_the_stub_once(self):
        def zyte(url, params):
            if url.endswith("pt-br.html"):
                return {"status": 503}
            return {"statusCode": 200, "url": url, "httpResponseHeaders": [],
                    "httpResponseBody": base64.b64encode(_USP_STUB.encode()).decode()}

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=zyte) as calls, \
                patch.object(http_get.retry, "sleep", lambda seconds: None):
            with self.assertRaises(tenacity.RetryError) as raised:
                http_get(_USP_URL)
        self.assertEqual([c.args[0] for c in calls.call_args_list], [_USP_URL, _USP_TARGET, _USP_TARGET])
        self.assertEqual(raised.exception.last_attempt.result().status_code, 503)

    def test_http_get_follows_the_stub_once_through_zyte(self):
        def zyte(url, params):
            body = _USP_THESIS if url.endswith("pt-br.html") else _USP_STUB
            return {"statusCode": 200, "url": url, "httpResponseHeaders": [],
                    "httpResponseBody": base64.b64encode(body.encode()).decode()}

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=zyte) as calls:
            r = http_get(_USP_URL)
        self.assertEqual([c.args[0] for c in calls.call_args_list], [_USP_URL, _USP_TARGET])
        self.assertEqual(r.url, _USP_TARGET)
        self.assertIn("citation_pdf_url", r.content)

    def test_http_get_follows_one_hop_only(self):
        def zyte(url, params):  # every page is a stub pointing one level deeper
            return {"statusCode": 200, "url": url, "httpResponseHeaders": [],
                    "httpResponseBody": base64.b64encode(_stub(
                        '<meta http-equiv="refresh" content="0;url=./next/">').encode()).decode()}

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=zyte) as calls:
            r = http_get("https://site.example.org/a/")
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(r.url, "https://site.example.org/a/next/")

    def test_http_get_direct_route_follows_directly(self):
        class Resp:
            def __init__(self, url):
                self.url, self.status_code, self.headers = url, 200, {}

        def direct(url, **kwargs):
            body = _USP_THESIS if url.endswith("pt-br.html") else _USP_STUB
            return Resp(url), body.encode()

        with patch("openalex_taxicab.http_cache.get_within_budget", side_effect=direct) as fetches, \
                patch("openalex_taxicab.http_cache.call_with_zyte_api") as zyte:
            r = http_get(_USP_URL, force_direct=True)
        self.assertEqual([c.args[0] for c in fetches.call_args_list], [_USP_URL, _USP_TARGET])
        zyte.assert_not_called()
        self.assertIn("citation_pdf_url", r.content)

    def test_http_get_fixed_address_route_follows(self):
        def fixed(url, verify):
            return _page(_USP_THESIS if url.endswith("pt-br.html") else _USP_STUB, url)

        with patch("openalex_taxicab.http_cache._fetch_from_fixed_address", side_effect=fixed) as fetches, \
                patch("openalex_taxicab.http_cache.call_with_zyte_api") as zyte:
            r = http_get(_USP_URL)
        self.assertEqual([c.args[0] for c in fetches.call_args_list], [_USP_URL, _USP_TARGET])
        zyte.assert_not_called()
        self.assertEqual(r.url, _USP_TARGET)


if __name__ == "__main__":
    unittest.main()


class DSpace7FileLinkTests(unittest.TestCase):
    """A DSpace 7 file link (/bitstreams/<uuid>/download) is an app route; the file is the REST address (oxjob #3217)."""

    UUID = "96776e7d-e6d0-4d6f-8a2a-c52065c71c58"
    LINK = f"https://repository.arizona.edu/bitstreams/{UUID}/download"
    REST = f"https://repository.arizona.edu/server/api/core/bitstreams/{UUID}/content"
    PDF = b"%PDF-1.4\n" + b"x" * 2000 + b"\n%%EOF"

    @staticmethod
    def _zyte(status, body, url, ctype):
        return {"statusCode": status, "url": url, "httpResponseBody": base64.b64encode(body).decode(),
                "httpResponseHeaders": [{"name": "Content-Type", "value": ctype}]}

    def test_content_url(self):
        from openalex_taxicab.http_cache import dspace7_content_url
        self.assertEqual(dspace7_content_url(self.LINK), self.REST)
        self.assertEqual(dspace7_content_url(self.LINK + "?isAllowed=y"), self.REST)
        self.assertEqual(dspace7_content_url(f"https://host.edu/entities/publication/x/bitstreams/{self.UUID}/download"),
                         f"https://host.edu/server/api/core/bitstreams/{self.UUID}/content")
        self.assertIsNone(dspace7_content_url(f"http://localhost:4000/bitstreams/{self.UUID}/download"))
        self.assertIsNone(dspace7_content_url(self.REST))
        self.assertIsNone(dspace7_content_url("https://host.edu/bitstream/handle/10150/643195/x.pdf"))
        self.assertIsNone(dspace7_content_url(None))

    def test_link_takes_the_pdf_from_the_rest_address(self):
        calls = []

        def fake_zyte(url, params=None):
            calls.append(url)
            if url == self.REST:
                return self._zyte(200, self.PDF, self.REST, "application/pdf")
            return self._zyte(500, b"<html><ds-app>app page</ds-app></html>", url, "text/html")

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=fake_zyte):
            response = http_get(self.LINK)

        self.assertEqual(calls, [self.REST])
        self.assertEqual(response.url, self.REST)
        self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_no_pdf_at_the_rest_address_falls_back_to_the_link(self):
        calls = []

        def fake_zyte(url, params=None):
            calls.append(url)
            if url == self.REST:
                return self._zyte(401, b'{"status":401}', self.REST, "application/json")
            return self._zyte(200, self.PDF, url, "application/pdf")

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=fake_zyte):
            response = http_get(self.LINK)

        self.assertEqual(calls, [self.REST, self.LINK])
        self.assertEqual(response.url, self.LINK)
        self.assertTrue(response.content.startswith(b"%PDF-"))

    def test_a_failing_rest_address_falls_back_to_the_link(self):
        import requests
        calls = []

        def fake_zyte(url, params=None):
            calls.append(url)
            if url == self.REST:
                raise requests.exceptions.ConnectionError("refused")
            return self._zyte(200, b"<html>record</html>", url, "text/html")

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=fake_zyte):
            response = http_get(self.LINK)

        self.assertEqual((calls[0], calls[-1]), (self.REST, self.LINK))
        self.assertIn("record", response.content)

    def test_other_urls_never_ask_the_rest_api(self):
        calls = []

        def fake_zyte(url, params=None):
            calls.append(url)
            return self._zyte(200, b"<html>page</html>", url, "text/html")

        with patch("openalex_taxicab.http_cache.call_with_zyte_api", side_effect=fake_zyte):
            http_get("https://repository.arizona.edu/items/02e0f211-48f8-44a5-90a9-3ea0fcaaeeb4")

        self.assertEqual(calls, ["https://repository.arizona.edu/items/02e0f211-48f8-44a5-90a9-3ea0fcaaeeb4"])
