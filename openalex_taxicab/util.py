import re
import time
import zlib
from urllib.parse import urljoin

from unidecode import unidecode
from requests.adapters import HTTPAdapter

import magic

PDF_MAGIC_SCAN_PREFIX_BYTES = 1024
PDF_MAGIC_LEADING_BYTES = b"\xef\xbb\xbf\x00\t\r\n\f "


class NoDoiException(Exception):
    pass

def to_unicode_or_bust(obj, encoding='utf-8'):
    if isinstance(obj, bytes):
        obj = str(obj, encoding)
    return obj


def normalize_doi(doi, return_none_if_error=False):
    if not doi:
        if return_none_if_error:
            return None
        else:
            raise NoDoiException("There's no DOI at all.")

    doi = doi.strip().lower()

    # test cases for this regex are at https://regex101.com/r/zS4hA0/4
    p = re.compile(r'(10\.\d+/[^\s]+)')
    matches = re.findall(p, doi)

    if len(matches) == 0:
        if return_none_if_error:
            return None
        else:
            raise NoDoiException("There's no valid DOI.")

    doi = matches[0]

    # clean_doi has error handling for non-utf-8
    # but it's preceded by a call to remove_nonprinting_characters
    # which calls to_unicode_or_bust with no error handling
    # clean/normalize_doi takes a unicode object or utf-8 basestring or dies
    doi = to_unicode_or_bust(doi)

    return doi.replace('\0', '')


def has_pdf_magic(content):
    if not content:
        return False
    if isinstance(content, str):
        content = content.encode('utf-8', errors='replace')
    return content[:PDF_MAGIC_SCAN_PREFIX_BYTES].lstrip(PDF_MAGIC_LEADING_BYTES).startswith(b'%PDF-')



# Wiley stamps every page of a PDF with who it served the file to: "Downloaded from <url> by <account>, Wiley Online
# Library on [date]" under an institution's licence, the same without "by <account>" for an anonymous visitor.
_WILEY_NAMED_STAMP_RE = re.compile(rb"Downloaded from \S+? by (.{1,120}?), Wiley Online Library on")
_WILEY_ANON_STAMP_RE = re.compile(rb"Downloaded from \S+?, Wiley Online Library on")
_PDF_STREAM_RE = re.compile(rb"stream\r?\n")


# The accounts Wiley serves some Zyte exits as (oxjob #1291): a file stamped with one is that subscriber's, not a reader's.
ZYTE_WILEY_ACCOUNTS = {"Mount Vernon Nazarene University", "Readcube (Labtiva Inc.)", "University of Washington"}


def is_zyte_wiley_account_pdf(content):
    return wiley_pdf_account(content) in ZYTE_WILEY_ACCOUNTS


def wiley_pdf_account(content, max_streams=40, max_stream_bytes=64_000):
    """The account a Wiley PDF says it was downloaded by (e.g. "Mount Vernon Nazarene University"), else None.

    The stamp sits in one of the first page streams; small streams are inflated until it is found.
    """
    if not has_pdf_magic(content):
        return None
    i = 0
    for _ in range(max_streams):
        m = _PDF_STREAM_RE.search(content, i)
        if not m:
            return None
        end = content.find(b"endstream", m.end())
        if end < 0:
            return None
        raw = content[m.end():end]
        if len(raw) <= max_stream_bytes:
            try:
                text = zlib.decompressobj().decompress(raw)
            except zlib.error:
                text = raw
            named = _WILEY_NAMED_STAMP_RE.search(text)
            if named:
                return named.group(1).replace(b"\\(", b"(").replace(b"\\)", b")").decode("latin-1")
            if _WILEY_ANON_STAMP_RE.search(text):
                return None
        i = end + 9
    return None

def guess_mime_type(content):
    if has_pdf_magic(content):
        return 'pdf'
    mime = magic.Magic(mime=True)
    mime_type = mime.from_buffer(content)
    if 'html' in mime_type or 'javascript' in mime_type:
        return 'html'
    elif 'pdf' in mime_type:
        return 'pdf'
    elif 'vnd.openxmlformats-officedocument.wordprocessingml.document' in mime_type:
        return 'docx'
    elif 'msword' in mime_type:
        return 'doc'
    else:
        return 'other'


class DelayedAdapter(HTTPAdapter):
    def send(self, request, stream=False, timeout=None, verify=True, cert=None,
             proxies=None):
        # logger.info(u"in DelayedAdapter getting {}, sleeping for 2 seconds".format(request.url))
        # sleep(2)
        start_time = time.time()
        response = super(DelayedAdapter, self).send(request, stream, timeout,
                                                    verify, cert, proxies)
        # logger.info(u"   HTTPAdapter.send for {} took {} seconds".format(request.url, elapsed(start_time, 2)))
        return response


def elapsed(since, round_places=2):
    return round(time.time() - since, round_places)


def clean_html(raw_html):
    cleanr = re.compile('<\w+.*?>')
    cleantext = re.sub(cleanr, '', raw_html)
    return cleantext


def remove_punctuation(input_string):
    # from http://stackoverflow.com/questions/265960/best-way-to-strip-punctuation-from-a-string-in-python
    no_punc = input_string
    if input_string:
        no_punc = "".join(
            e for e in input_string if (e.isalnum() or e.isspace()))
    return no_punc

# good for deduping strings.  warning: output removes spaces so isn't readable.
def normalize(text):
    if isinstance(text, bytes):
        text = str(text, 'ascii')
    response = text.lower()
    response = unidecode(response)
    response = clean_html(response)  # has to be before remove_punctuation
    response = remove_punctuation(response)
    response = re.sub(r"\b(a|an|the)\b", "", response)
    response = re.sub(r"\b(and)\b", "", response)
    response = re.sub(r"\s+", "", response)
    return response

def is_same_publisher(publisher1, publisher2):
    if publisher1 and publisher2:
        return normalize(publisher1) == normalize(publisher2)
    return False

def strip_jsessionid_from_url(url):
    url = re.sub(r";jsessionid=\w+", "", url)
    return url


def get_link_target(url, base_url, strip_jsessionid=True):
    if strip_jsessionid:
        url = strip_jsessionid_from_url(url)
    if base_url:
        url = urljoin(base_url, url)
    return url
