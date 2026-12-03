"""oxjob #2531: a PDF that starts with a byte-order mark, served as octet-stream (Zenodo record 20512075), stays bytes."""
import base64
import sys
import types
import unittest
from unittest.mock import patch

sys.modules.setdefault("unidecode", types.SimpleNamespace(unidecode=lambda value: value))
sys.modules.setdefault("magic", types.SimpleNamespace(Magic=lambda mime=True: types.SimpleNamespace(from_buffer=lambda content: "text/html")))

from openalex_taxicab.http_cache import http_get  # noqa: E402

BOM_PDF = b"\xef\xbb\xbf%PDF-1.7\n%\xe2\xe3\xcf\xd3\nbody\n%%EOF\n"


class FakeResponse:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


class PdfLeadingBytesTest(unittest.TestCase):
    def test_bom_pdf_from_zyte_stays_bytes(self):
        url = "https://example.org/records/20512075/files/paper.pdf"
        answer = {
            "statusCode": 200,
            "url": url,
            "httpResponseHeaders": [{"name": "Content-Type", "value": "application/octet-stream"}],
            "httpResponseBody": base64.b64encode(BOM_PDF).decode(),
        }
        with patch("openalex_taxicab.http_cache.requests.post", return_value=FakeResponse(answer)):
            response = http_get(url)
        self.assertIsInstance(response.content, bytes)
        self.assertEqual(response.content, BOM_PDF)


if __name__ == "__main__":
    unittest.main()
