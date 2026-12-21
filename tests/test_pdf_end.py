"""oxjob #981: junk after a PDF's valid end is cut off, and a PDF that came cut short is fetched once more or not stored."""
import sys
import time
import types
import unittest
from unittest.mock import MagicMock, patch

sys.modules.setdefault("unidecode", types.SimpleNamespace(unidecode=lambda value: value))
sys.modules.setdefault("magic", types.SimpleNamespace(Magic=lambda mime=True: types.SimpleNamespace(from_buffer=lambda content: "text/html")))

from openalex_taxicab import deadline  # noqa: E402
from openalex_taxicab.harvest import Harvester  # noqa: E402
from openalex_taxicab.pdf_end import pdf_end  # noqa: E402

BODY = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n" + b"%" + b"x" * 200 + b"\n"
END = b"xref\n0 1\ntrailer<<>>\nstartxref\n%d\n%%%%EOF" % len(BODY)
PDF = BODY + END
PAGE = b"\n<!DOCTYPE html><html><p>a PDF ends with %%EOF</p></html>"


class PdfEndTests(unittest.TestCase):
    def test_whole_pdf_keeps_its_bytes(self):
        for tail in (b"", b"\n", b"\r\n\r\n", b"\x00" * 100):
            self.assertEqual(pdf_end(PDF + tail)[0], "whole")

    def test_junk_after_the_end_is_found(self):
        for junk in (PAGE, b"\r\n<a href='x'>slot</a>", b"\x00" * 5000):
            kind, end = pdf_end(PDF + junk)
            self.assertEqual(kind, "junk")
            self.assertEqual((PDF + junk)[:end].rstrip(), PDF)

    def test_cut_short(self):
        self.assertEqual(pdf_end(BODY)[0], "cut")
        self.assertEqual(pdf_end(BODY + b"startxref\n999999\n%%EOF")[0], "cut")  # the marker points past the end
        self.assertEqual(pdf_end(PDF + b"\n5 0 obj\n<< /Length 9 >>\nstream\nab")[0], "cut")  # an update, cut off

    def test_offset_a_little_wrong_is_kept(self):
        near = BODY + b"startxref\n3\n%%EOF"
        self.assertEqual(pdf_end(near), ("loose", None))
        self.assertEqual(pdf_end(near + PAGE), ("junk", len(near) + 1))

    def test_only_the_end_marker_was_cut(self):
        for lost in range(1, 6):
            self.assertEqual(pdf_end(PDF[:-lost]), ("loose", None))
        self.assertEqual(pdf_end(PDF[:-len(b"trailer<<>>\nstartxref\n999\n%%EOF")])[0], "cut")

    def test_later_revision_is_never_cut_off(self):
        update = b"\n7 0\x00obj\n<< /Type /XRef >>\nendobj\nstartxref\n%d\n%%%%EOF"
        self.assertEqual(pdf_end(PDF + update % (len(PDF) + 1)), ("whole", len(PDF + update % (len(PDF) + 1))))
        self.assertEqual(pdf_end(PDF + update % 3), ("loose", None))  # its offset is wrong: keep the whole file
        self.assertEqual(pdf_end(PDF + update % 3 + PAGE), ("loose", None))

    def test_long_junk_is_scanned_fast(self):
        for junk in (b"0" * 3_000_000, b"0 0 " * 700_000, b"%%EOF" * 200_000):
            started = time.perf_counter()
            self.assertEqual(pdf_end(PDF + b"\n" + junk)[0], "junk")
            self.assertLess(time.perf_counter() - started, 5)

    def test_offsets_count_from_the_header(self):
        self.assertEqual(pdf_end(b"\xef\xbb\xbf" + PDF)[0], "whole")
        self.assertEqual(pdf_end(b"\xef\xbb\xbf" + PDF + PAGE)[0], "junk")


class HarvestPdfEndTests(unittest.TestCase):
    def setUp(self):
        self.s3 = MagicMock()
        self.h = Harvester(s3=self.s3)
        self.h._md5_table = MagicMock()
        self.h._pdf_table = MagicMock()

    def tearDown(self):
        deadline.clear()

    def harvest(self, *answers):
        got = []
        for content in answers:
            r = MagicMock()
            r.content, r.status_code, r.url, r.headers = content, 200, "https://example.org/a.pdf", {}
            got.append(r)
        with patch("openalex_taxicab.harvest.http_get", side_effect=got) as get, \
                patch.object(self.h, "_held_pdf", return_value=None):
            try:
                return self.h.harvest("https://example.org/a.pdf", "10.1234/abc", "doi"), get.call_count
            except ValueError as e:
                return e, get.call_count

    def stored(self):
        return [c.kwargs["Body"] for c in self.s3.put_object.call_args_list]

    def test_web_page_after_the_pdf_is_cut_off(self):
        result, calls = self.harvest(PDF + PAGE)
        self.assertTrue(result["id"])
        self.assertEqual(calls, 1)
        self.assertEqual([b.rstrip() for b in self.stored()], [PDF])

    def test_cut_pdf_is_fetched_once_more(self):
        result, calls = self.harvest(PDF[:-40], PDF)
        self.assertTrue(result["id"])
        self.assertEqual(calls, 2)
        self.assertEqual(self.stored(), [PDF])

    def test_still_cut_is_not_stored(self):
        error, calls = self.harvest(PDF[:-40], PDF[:-50])
        self.assertIsInstance(error, ValueError)
        self.assertTrue(str(error).startswith("Invalid PDF content"))  # TaxiCab reads this prefix as "not a block"
        self.assertEqual(calls, 2)
        self.assertEqual(self.stored(), [])


if __name__ == "__main__":
    unittest.main()
