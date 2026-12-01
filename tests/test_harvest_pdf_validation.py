import unittest
import zlib

from openalex_taxicab.harvest import has_pdf_magic
from openalex_taxicab.util import guess_mime_type, is_zyte_wiley_account_pdf, wiley_pdf_account


def wiley_pdf(stamp):
    page = b"BT (" + stamp + b". See the Terms and Conditions) Tj ET" if stamp else b"BT (Article text) Tj ET"
    body = zlib.compress(page)
    return (b"%PDF-1.7\n1 0 obj\n<< /Length " + str(len(body)).encode() + b" /Filter /FlateDecode >>\nstream\n"
            + body + b"\nendstream\nendobj\n" + b"%" + b"x" * 30_000 + b"\n%%EOF")


class HarvestPdfValidationTests(unittest.TestCase):
    def test_pdf_magic_allows_leading_whitespace(self):
        self.assertTrue(has_pdf_magic(b"\n\n%PDF-1.4\nbody\n%%EOF"))
        self.assertEqual(guess_mime_type(b"\n\n%PDF-1.4\nbody\n%%EOF"), "pdf")

    def test_pdf_magic_rejects_html_and_zip(self):
        self.assertFalse(has_pdf_magic(b"<h1>404 Not Found</h1>"))
        self.assertFalse(has_pdf_magic(b"PK\x03\x04not a pdf"))


class WileyPdfAccountTests(unittest.TestCase):
    """Wiley names the subscriber it served a PDF to; such a file is not evidence a reader gets it (oxjob #1291)."""

    def test_named_account(self):
        pdf = wiley_pdf(b"Downloaded from https://onlinelibrary.wiley.com/doi/10.1111/ssqu.70219 by Mount Vernon "
                        b"Nazarene University, Wiley Online Library on [25/11/2026]")
        self.assertEqual(wiley_pdf_account(pdf), "Mount Vernon Nazarene University")
        self.assertTrue(is_zyte_wiley_account_pdf(pdf))

    def test_only_the_zyte_accounts_are_refused(self):
        readcube = wiley_pdf(b"Downloaded from https://onlinelibrary.wiley.com/doi/10.1111/x by Readcube \\(Labtiva "
                             b"Inc.\\), Wiley Online Library on [01/12/2026]")
        washington = wiley_pdf(b"Downloaded from https://onlinelibrary.wiley.com/doi/10.1111/x by University of "
                               b"Washington, Wiley Online Library on [01/12/2026]")
        other = wiley_pdf(b"Downloaded from https://onlinelibrary.wiley.com/doi/10.1111/x by Universiteit Leiden, "
                          b"Wiley Online Library on [01/12/2026]")
        self.assertTrue(is_zyte_wiley_account_pdf(readcube))
        self.assertTrue(is_zyte_wiley_account_pdf(washington))
        self.assertEqual(wiley_pdf_account(other), "Universiteit Leiden")
        self.assertFalse(is_zyte_wiley_account_pdf(other))

    def test_anonymous_download_and_unstamped_files_pass(self):
        anon = wiley_pdf(b"Downloaded from https://febs.onlinelibrary.wiley.com/doi/10.1002/1873-3468.13522, "
                         b"Wiley Online Library on [01/12/2026]")
        self.assertIsNone(wiley_pdf_account(anon))
        self.assertIsNone(wiley_pdf_account(wiley_pdf(None)))
        self.assertIsNone(wiley_pdf_account(b"<html>Downloaded from x by Someone, Wiley Online Library on</html>"))


if __name__ == "__main__":
    unittest.main()
