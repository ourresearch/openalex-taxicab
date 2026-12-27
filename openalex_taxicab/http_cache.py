from base64 import b64decode
from binascii import a2b_base64
from html.parser import HTMLParser
import os
import re
import socket
import tempfile
import uuid
from dataclasses import dataclass
from time import sleep, time
from typing import Optional
import json
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

import certifi
import requests
import tenacity
from requests.utils import requote_uri

from tenacity import retry, stop_after_attempt, stop_any, wait_exponential, \
    retry_if_result
import requests.exceptions

import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout, as_completed

from openalex_taxicab.deadline import MIN_CALL_SECONDS, ZYTE_TIMEOUT, DeadlineExceeded, bounded_timeout, time_left
from openalex_taxicab import fixed_address, page_class, zyte_key
from openalex_taxicab.log import _make_logger
from .util import elapsed, has_pdf_magic, is_zyte_wiley_account_pdf

logger = _make_logger()

requests.packages.urllib3.disable_warnings()

DIRECT_FETCH_URLS = [
    "doaj.org",
    "handle.uba.uva.nl",
    "kerwa.ucr.ac.cr",
    "nbn-resolving.de",
    "nusl.cz",
    "publications.rwth-aachen.de",
    "pure.amsterdamumc.nl",
    "pure.au.dk",
    "pure.qub.ac.uk",
    "pure.uva.nl",
    "repository.kulib.kyoto-u.ac.jp",
    "research.wu.ac.at",
    "researchprofiles.ku.dk",
]

# oxjob #2741: SophiA Biblioteca Web answers every client with a JS validation page (page_class.SOPHIA_VALIDATION)
# from Nov 2026; a browser render that waits for the record's citation meta gets the record (6 of 6 on 30 Nov 2026, four
# hosts). These hosts get a browser render with SOPHIA_ACTIONS.
SOPHIA_HOSTS = (
    "repositorio.unicamp.br",
    "acervus.unicamp.br",
    "biblioteca.sophia.com.br",
    "biblioteca.slmandic.edu.br",
)

# oxjob #3447: SciEngine (Science China Press 10.1360, China Science Publishing 10.3724) is a Vue app: the plain render
# is a 120 KB shell; its byline and numbered author addresses appear a few seconds later (11 of 11 rendered pages with
# a wait, 14 Dec 2026). These get a browser render that waits for the address list.
SCIENGINE_URLS = ("sciengine.com", "doi.org/10.1360", "doi.org/10.3724")
SCIENGINE_ACTIONS = [
    {"action": "waitForSelector", "timeout": 15,
     "selector": {"type": "css", "state": "attached", "value": ".address-content li"}},
]
# oxjob #3447: PsycNET's record page sends a free or open article on to its full text (an author table with each
# author's affiliations) a few seconds after the render: 5 of 11 with an 8 s wait, 3 of 11 without (14 Dec 2026)
PSYCNET_URLS = ("psycnet.apa.org", "doi.org/10.1037")
PSYCNET_ACTIONS = [{"action": "waitForTimeout", "timeout": 8}]

BROWSER_HTML_URLS = [
    "asmedigitalcollection.asme.org",
    "cghjournal.org",
    "doi.org/10.1016",
    "doi.org/10.1037",
    # IEEE Xplore: since mid-June 2026 Akamai answers plain fetches (direct and Zyte httpResponseBody) with 202;
    # a browser render gets the page (31/33 on 2 Nov 2026). oxjob #1790 EXPLORE § 23.
    "doi.org/10.1109",
    "dsp.tecnalia.com",
    "elsevier.com",
    "espace.library.uq.edu.au",
    "ieeexplore.ieee.org",
    "iop.org",
    "mdpi.com",
    "psycnet.apa.org",
    "sciencedirect.com",
    "scholarship.libraries.rutgers.edu",
    "science.org",
    "wiley.com",
    "ncbi.nlm.nih.gov",
    "pmc.ncbi.nlm.nih.gov",
    "preprints.org",
    *SOPHIA_HOSTS,
    *SCIENGINE_URLS,
]
# Wait for SophiA's record meta (attached once validation passes, up to 15 s), then 3 s more for the body and its file
# links (14 KB of head at the meta, 50 KB of page 3 s later).
SOPHIA_ACTIONS = [
    {"action": "waitForSelector", "timeout": 15,
     "selector": {"type": "css", "state": "attached", "value": "meta[name='citation_title']"}},
    {"action": "waitForTimeout", "timeout": 3},
]

CRAWLERA_KEY = os.environ.get("CRAWLERA_KEY")
HTTP_PROXY = os.environ.get("HTTP_PROXY", "")
HTTPS_PROXY = os.environ.get("HTTPS_PROXY", "")


MAX_PAYLOAD_SIZE_BYTES = 1000 * 1000 * 10  # 10mb

os.environ['NO_PROXY'] = 'impactstory.crawlera.com'


@dataclass
class ResponseObject:
    content: bytes
    headers: dict
    status_code: int
    url: str
    cookies: Optional[str] = None

    def __post_init__(self):
        self.headers = {header['name']: header['value'] for header in
                        self.headers}

    def text_small(self):
        return self.content

    def text_big(self):
        return self.content

    def content_big(self):
        return self.content

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        pass

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(
                f'Bad status code for URL {self.url}: {self.status_code}')


def _socket_of(resp):
    """The open socket a streamed response is read from, or None."""
    raw = getattr(resp, "raw", None)
    conn = getattr(raw, "connection", None) or getattr(raw, "_connection", None)
    sock = getattr(conn, "sock", None)
    if sock is None:
        # The connection hands its socket to the response when it won't be reused (HTTP/1.0,
        # Connection: close): http.client response -> buffered reader -> SocketIO -> socket.
        fp = getattr(getattr(raw, "_fp", None), "fp", None)
        sock = getattr(getattr(fp, "raw", None), "_sock", None)
    # Through a TLS proxy the socket is urllib3's SSLTransport, which has no shutdown(); the real one is inside it
    while sock is not None and not hasattr(sock, "shutdown"):
        sock = getattr(sock, "socket", None)
    return sock


def _wake_blocked_read(resp):
    """Shut down the response's socket so a thread blocked reading it returns at once. close() from
    another thread does not wake that read: it waits out its own read timeout, up to ~40 s past the
    budget (direct downloads ran to 93 s on 18 Oct, oxjob #1712)."""
    sock = _socket_of(resp)
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass  # already closed


class FileRefused(ValueError):
    """The site answered with a file we don't take: too big, or video or audio. Not a RequestException, so it never
    falls back to Zyte; the harvest answers 400 (oxjob #1712)."""


def _body_chunks(resp, url, max_bytes):
    """The body as it streams in. With max_bytes, raises FileRefused for video, audio and anything over it, before the
    body when the headers say so; the caller closes the response."""
    if max_bytes is not None:
        kind = resp.headers.get("Content-Type") or ""
        if kind.strip().lower().startswith(("video/", "audio/")):
            raise FileRefused(f"Not a page or PDF from {url}: {kind}")
        length = resp.headers.get("Content-Length") or ""
        if length.isdecimal() and int(length) > max_bytes:
            raise FileRefused(f"File too big from {url}: over {max_bytes} bytes")
    size = 0
    for chunk in resp.iter_content(64 * 1024):
        size += len(chunk)
        if max_bytes is not None and size > max_bytes:  # Content-Length can be missing, or count compressed bytes
            raise FileRefused(f"File too big from {url}: over {max_bytes} bytes")
        yield chunk


def get_within_budget(url, headers=None, connect_timeout=60, read_timeout=60, verify=False, session=None, proxies=None,
                      on_size=None, max_bytes=None, first_byte_timeout=None):
    """Direct GET that returns within the request budget: (response, body bytes).

    A requests timeout bounds the connect and each read, not the whole call: with both set to the
    time left, connect plus first byte could take twice the budget, and a big PDF downloads for as
    long as bytes keep coming (direct retries ran to 135 s on 17 Oct, oxjob #1712). So connect and
    first byte share the time left, and the body streams under a timer that closes the connection
    when the budget runs out; that raises DeadlineExceeded (the harvest answers 504).

    on_size: called with the bytes read so far as a body streams in; what it raises stops the download.
    max_bytes: raise FileRefused instead of reading a video, audio or a bigger body. Direct fetches read 363 MB to
    1.5 GB files into memory, and the killed gunicorn worker lost its other fetches (oxjob #1712).
    first_byte_timeout: a shorter wait for the answer to start; once the body comes, read_timeout and the budget apply.
    """
    get = (session or requests).get
    left = time_left()
    if left is None:
        connect, read = connect_timeout, read_timeout
    elif left < MIN_CALL_SECONDS:
        raise DeadlineExceeded(f"request budget spent ({left:.1f} s left)")
    else:
        connect = min(connect_timeout, 10.0, left / 4)
        read = max(min(read_timeout, left - connect), 0.5)
    first_byte = read if first_byte_timeout is None else min(read, first_byte_timeout)
    stream = left is not None or on_size is not None or max_bytes is not None
    resp = get(url, headers=headers, timeout=(connect, first_byte), verify=verify, stream=stream, proxies=proxies)
    if not stream:
        return resp, resp.content

    out_of_time = threading.Event()

    def stop_download():
        out_of_time.set()  # the loop below stops at its next chunk; a read that waits for bytes has to be woken
        _wake_blocked_read(resp)

    timer = None
    if left is not None:
        timer = threading.Timer(max((time_left() or 0) - 0.5, 0.1), stop_download)
        timer.start()
    try:
        chunks, size = [], 0
        for chunk in _body_chunks(resp, url, max_bytes):
            if out_of_time.is_set():
                break
            if not chunks and first_byte < read:
                sock = _socket_of(resp)
                if sock is not None:
                    sock.settimeout(read)
            chunks.append(chunk)
            size += len(chunk)
            if on_size is not None:
                on_size(size)
        body = b"".join(chunks)
    except Exception as e:
        resp.close()
        if out_of_time.is_set():
            raise DeadlineExceeded(f"direct download of {url} ran out of time") from e
        raise
    finally:
        if timer is not None:
            timer.cancel()
    if out_of_time.is_set():
        resp.close()
        raise DeadlineExceeded(f"direct download of {url} ran out of time")
    return resp, body


def is_direct_fetch_url(url):
    if re.search(r'(^|[./])dspace\.[a-z]', url):
        return True
    # DSpace 7 repos hosted on NII's JAIRO Cloud
    if re.search(r'\.repo\.nii\.ac\.jp(/|$)', url):
        return True
    return any(re.search(f"(^|[./])({re.escape(pattern)})(/|$)", url)
              for pattern in DIRECT_FETCH_URLS)


def is_browser_html_url(url):
    return any(re.search(f"(^|[./])({re.escape(pattern)})(/|$)", url)
              for pattern in BROWSER_HTML_URLS)


def sciencedirect_article_url_from_pdf_asset(url):
    """Map ScienceDirect signed PDF asset URLs back to article landing pages."""
    if not url:
        return None

    parsed = urlsplit(url)
    if parsed.netloc.lower() != "pdf.sciencedirectassets.com":
        return None

    query_pii = parse_qs(parsed.query).get("pii", [""])[0]
    path_match = re.search(r"/[0-9]+-s2\.0-([A-Za-z0-9]+)/[^/]+\.pdf$", parsed.path, re.IGNORECASE)
    pii = query_pii or (path_match.group(1) if path_match else "")
    if not pii or not re.fullmatch(r"[A-Za-z0-9]+", pii):
        return None

    return f"https://www.sciencedirect.com/science/article/pii/{pii}"


def _format_jbc_pii(pii: str) -> str | None:
    compact = re.sub(r"[^A-Za-z0-9]", "", pii or "").upper()
    if len(compact) != 17 or not compact.startswith("S00219258"):
        return None
    return f"S{compact[1:5]}-{compact[5:9]}({compact[9:11]}){compact[11:16]}-{compact[16]}"


def jbc_fulltext_url_from_url(url):
    """Map legacy JBC DOI/LinkingHub/PDF URLs to the HTML landing page."""
    if not url:
        return None

    parsed = urlsplit(url)
    host = parsed.netloc.lower()
    path = parsed.path

    if host.endswith("jbc.org"):
        match = re.search(r"/article/([^/]+)/pdf/?$", path, re.IGNORECASE)
        if match:
            pii = match.group(1)
            return f"{parsed.scheme or 'https'}://{parsed.netloc}/article/{pii}/fulltext"
        return None

    match = None
    if host == "linkinghub.elsevier.com":
        match = re.search(r"/retrieve/pii/([A-Za-z0-9]+)", path, re.IGNORECASE)
    elif host == "doi.org":
        match = re.search(r"/10\.1016/(s0021-9258\(\d{2}\)\d{5}-[A-Za-z0-9])", path, re.IGNORECASE)

    if not match:
        return None

    formatted_pii = _format_jbc_pii(match.group(1))
    if not formatted_pii:
        return None

    return f"https://www.jbc.org/article/{formatted_pii}/fulltext"


# Cell Press PDFs: www.cell.com/<journal>/pdf/<PII>.pdf; the article page is www.cell.com/<journal>/fulltext/<PII>
_CELL_PDF_PATH = re.compile(r"^/([^/]+)/pdf/([^/?#]+?)\.pdf$", re.IGNORECASE)


def elsevier_journal_fulltext_url_from_pdf_viewer(url):
    """Map Elsevier-family journal PDF viewer URLs to article fulltext pages: society journals'
    /article/<PII>/pdf, and Cell Press's /<journal>/pdf/<PII>.pdf on cell.com (oxjob #1790: 34.7K cell.com DOIs
    stored the viewer instead of the article by Nov 2026, because only the first shape was known)."""
    if not url:
        return None

    parsed = urlsplit(url)
    path = parsed.path
    scheme = parsed.scheme or 'https'
    match = re.match(r"^(/article/[^?#]+?)/pdf/?$", path, re.IGNORECASE)
    if match:
        return f"{scheme}://{parsed.netloc}{match.group(1)}/fulltext"

    match = _CELL_PDF_PATH.match(path)
    host = parsed.netloc.lower()
    if match and (host == 'cell.com' or host.endswith('.cell.com')):
        return f"{scheme}://{parsed.netloc}/{match.group(1)}/fulltext/{match.group(2)}"
    return None


BOT_PROTECTION_DOMAINS = [
    'perfdrive.com',
    'distilnetworks.com',
    'datadome.co',
    'imperva.com',
    'kasada.io',
]


class _ListedHop(Exception):
    """The redirect chain reached a repository listed for our fixed address (raised from a response hook)."""

    def __init__(self, url, status_code):
        super().__init__(url)
        self.url = url
        self.status_code = status_code


def _listed_redirect_target(session, r):
    """The hop's redirect target, as requests would build it, when it is an http(s) URL on a listed repository."""
    target = session.get_redirect_target(r)
    if not target:
        return None
    try:
        next_url = urljoin(r.url, requote_uri(target))
        if urlsplit(next_url).scheme in ('http', 'https') and fixed_address.usable(next_url):
            return next_url
    except ValueError:  # a malformed Location: left to requests, as before
        pass
    return None


def resolve_doi_redirects(doi_url, max_redirects=10):
    """
    Follow all redirects for a DOI URL using regular requests
    and return the final destination URL. If the final URL lands on a
    known bot protection domain, walk back to the last real publisher URL.

    oxjob #2381: the chain stops, unrequested, at the first hop on a repository listed for our fixed address. Those
    repositories let through our fixed address, not the address this lookup runs from: some refuse it (handle
    lookups into FCCN-hosted repositories got "connection refused" 10-24% of the time on 26-27 Nov, which sent those
    pages to the walled usual route), and each lookup counts against their per-address rate limits. The
    fixed-address fetch follows the rest of the chain itself.
    """
    hops = []

    def stop_at_listed_hop(r, *args, **kwargs):
        hops.append(r.url)
        next_url = _listed_redirect_target(session, r)
        if next_url:
            r.close()
            raise _ListedHop(next_url, r.status_code)
        return r

    try:
        with requests.Session() as session:
            # Use a HEAD request first to efficiently follow redirects; the hook runs on every hop's response
            response = session.head(
                doi_url,
                allow_redirects=True,
                timeout=bounded_timeout(15),
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                hooks={"response": stop_at_listed_hop},
            )

        redirect_chain = [r.url for r in response.history] + [response.url]
        logger.info(f"DOI redirect chain: {' -> '.join(redirect_chain)}")

        final_url = response.url

        # If final URL is a bot protection page, walk back to the last real URL
        if any(domain in final_url for domain in BOT_PROTECTION_DOMAINS):
            for url in reversed(redirect_chain[:-1]):
                if not any(domain in url for domain in BOT_PROTECTION_DOMAINS):
                    logger.info(f"Bot protection detected at {final_url}, using {url} instead")
                    final_url = url
                    break

        return {
            "final_url": final_url,
            "redirect_chain": redirect_chain,
            "status_code": response.status_code
        }
    except _ListedHop as stop:
        redirect_chain = hops + [stop.url]
        logger.info(f"DOI redirect chain (stopped at a listed repository): {' -> '.join(redirect_chain)}")
        return {"final_url": stop.url, "redirect_chain": redirect_chain, "status_code": stop.status_code}
    except requests.exceptions.RequestException as e:
        logger.error(f"Error resolving DOI redirects: {e}")
        return None


def chooser_redirect(r):
    """
    Handle Crossref record pages and extract the first redirect link.

    This function works with ResponseObject instances returned by Zyte API.
    Identifies Crossref pages by their meta description and returns the first link
    in the resource container.
    """
    # Get the content as text
    try:
        content = r.text_small() if hasattr(r, 'text_small') else r.content

        # if content is bytes, decode it
        if isinstance(content, bytes):
            content = content.decode('utf-8', 'ignore')

        # check if it's a Crossref page using the meta description
        crossref_identifier = 'choose from multiple link options via crossref'

        if crossref_identifier in content.lower():
            # extract the first resource link
            pattern = r'<div class="resource-line">.*?<a\s+href="([^"]+)"[^>]*>'
            match = re.search(pattern, content, re.DOTALL)

            if match:
                url = match.group(1)
                logger.info(f'Found Crossref redirect: {url}')
                return url

    except Exception as e:
        logger.error(f"Error in chooser_redirect: {str(e)}")

    return None


_LINKINGHUB_TARGET = re.compile(r'name="redirectURL"\s+value="(https?%3A%2F%2F[^"]+)"', re.IGNORECASE)


def linkinghub_redirect(r):
    """Elsevier's linkinghub sometimes answers with a "Redirecting" stub (title "Redirecting", meta refresh after
    2 s, target in a hidden redirectURL input) instead of redirecting, and Taxicab stored the stub: ~500-1,000 a
    day since 17 Oct 2026, 4-7% of stored ScienceDirect-attributed pages (oxjob #1790 EXPLORE § 9). Returns the
    target (a ScienceDirect article or a society journal's /retrieve/pii/ page), never another linkinghub URL."""
    if 'linkinghub.elsevier.com' not in (r.url or ''):
        return None
    content = r.content.decode('utf-8', 'ignore') if isinstance(r.content, bytes) else (r.content or '')
    match = _LINKINGHUB_TARGET.search(content[:20000])
    if not match:
        return None
    target = unquote(match.group(1))
    if 'linkinghub.elsevier.com' in target:
        return None
    logger.info(f'Found linkinghub redirect stub at {r.url}: {target}')
    return target


# A page this small whose meta refresh fires at once is a stub that only points to the real page.
META_REFRESH_MAX_BYTES = 4096
# The delay, then the target: "0;url=./pt-br.html", "0; URL='/x'", "0, /x"
_REFRESH_VALUE = re.compile(r'^\s*(\d*(?:\.\d*)?)\s*(?:[;,]\s*(?:url\s*=\s*)?(.*))?$', re.IGNORECASE | re.DOTALL)


class _RefreshTags(HTMLParser):
    """The content of every <meta http-equiv="refresh"> outside <noscript>. The parser skips comments and the
    insides of <script> and <style>, matches attribute names exactly and unescapes their values."""

    def __init__(self):
        super().__init__()
        self.noscript = 0
        self.contents = []

    def handle_starttag(self, tag, attrs):
        if tag == 'noscript':
            self.noscript += 1
        elif tag == 'meta' and not self.noscript:
            attrs = {name: value or '' for name, value in attrs}
            if attrs.get('http-equiv', '').strip().lower() == 'refresh':
                self.contents.append(attrs.get('content', ''))

    def handle_endtag(self, tag):
        if tag == 'noscript' and self.noscript:
            self.noscript -= 1


def _refresh_contents(content):
    parser = _RefreshTags()
    try:
        parser.feed(content)
        parser.close()
    except Exception:  # an unparseable stub is left as it is
        return []
    return parser.contents


def _site(url):
    host = (urlsplit(url).hostname or '').lower()
    return host[4:] if host.startswith('www.') else host


def _same_site(url, other):
    """The same host, www. aside. Parent and sibling hosts don't count: in stored stubs they led only to home pages
    and notices (dc.uwm.edu to uwm.edu's "Digital Commons has been retired"), and a parent can be a public suffix
    that serves another site (a journal on rodriguesia.jbrj.gov.br pointing to www.gov.br)."""
    a = _site(url)
    return bool(a) and a == _site(other)


def meta_refresh_redirect(r):
    """oxjob #2739: some sites answer a record URL with a tiny page whose only job is a zero-delay meta refresh to
    the real page. USP's theses site (teses.usp.br) has done so for every record since July 2026: a 1.2 KB
    "Redirecionando..." page, `<meta http-equiv="refresh" content="0;url=./pt-br.html">`, which Taxicab stored as
    the thesis page (~45K theses, 2026 theses 27 of 2,812 with a PDF link). Returns the refresh target when the page
    is such a stub: status 200, HTML under META_REFRESH_MAX_BYTES, delay 0, not inside <noscript>, a comment or a
    script, an http(s) target on the same host that isn't the page itself or the site's root, and not a page
    page_class marks (login, bot wall, shell). Never another site: login.microsoftonline.com and spam lander stubs
    point off-site. Following one is what a browser does, as Taxicab already does for an HTTP redirect."""
    if getattr(r, 'status_code', None) != 200:
        return None
    content = r.content or ''
    # len() first: this runs on every page http_get returns, and a page longer than the cap in characters is longer
    # in bytes too
    if len(content) > META_REFRESH_MAX_BYTES or (isinstance(content, bytes) and has_pdf_magic(content)):
        return None
    if isinstance(content, bytes):
        content = content.decode('utf-8', 'ignore')
    elif len(content.encode('utf-8', 'ignore')) > META_REFRESH_MAX_BYTES:
        return None
    page_url = r.url or ''
    contents = _refresh_contents(content)
    if not contents:
        return None
    value = _REFRESH_VALUE.match(contents[0])
    # the whole delay must be zero ("0", "0.0"; never "0.5"); a page that refreshes later is a page, not a stub
    if not value or not value.group(1).strip('.') or float(value.group(1)) != 0:
        return None
    target = (value.group(2) or '').strip().strip('\'"').strip()
    if not target:
        return None
    try:
        parts = urlsplit(urljoin(page_url, target))._replace(fragment='')
        parts.port  # noqa: B018 (raises ValueError on a malformed port)
    except ValueError:
        return None
    target = parts.geturl()
    if parts.scheme not in ('http', 'https') or target == urlsplit(page_url)._replace(fragment='').geturl():
        return None
    if parts.path in ('', '/') and not parts.query:  # a home page is never the record
        return None
    if not _same_site(page_url, target):
        return None
    if page_class.classify(content, 'html', 200, page_url) != 'html':
        return None
    logger.info(f'Found meta refresh stub at {page_url}: {target}')
    return target


_DSPACE7_FILE_LINK = re.compile(
    r'^(https?://[^/?#]+)/(?:[^?#]*/)?bitstreams/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})'
    r'/download/?(?:[?#].*)?$', re.IGNORECASE)


def dspace7_content_url(url):
    """The REST address of a DSpace 7 file whose link is the app route /bitstreams/<uuid>/download, else None.

    oxjob #3217: the app route serves a browser, but many sites answer a fetcher with the app's HTML (an empty
    shell, or a server-rendered page, sometimes as a 500), so the file is never stored and the record stays closed.
    The file itself is <server>/api/core/bitstreams/<uuid>/content, and /server is DSpace 7's default server path.
    Probe of 129 DSpace 7 hosts whose download links were stored as HTML (10 Dec 2026): 45 served the PDF at the REST
    address; the others answered 401 (a restricted file), a wall, or 404 (server elsewhere), and keep the app link.
    A link a server-rendered page left on its own address (localhost) has no REST address to ask."""
    m = _DSPACE7_FILE_LINK.match(url or '')
    if not m or re.match(r'https?://(?:localhost|127\.0\.0\.1)(?::\d+)?$', m.group(1), re.IGNORECASE):
        return None
    return f"{m.group(1)}/server/api/core/bitstreams/{m.group(2).lower()}/content"


def _is_empty_dspace7_shell(content):
    """DSpace 7 without server-side rendering returns a bare Angular SPA shell (`<ds-app></ds-app>`) with no
    metadata. Some DSpace 7 instances use Angular Universal (SSR) and include full content; only the empty
    shell counts."""
    return (isinstance(content, str)
            and '<ds-app>' in content
            and '</ds-app>' in content
            and len(content.split('<ds-app>')[1].split('</ds-app>')[0].strip()) == 0)


def _fetch_dspace7_metadata(resolved_url):
    """Fetch metadata from the DSpace 7 REST API and synthesize an HTML page
    with standard citation_* meta tags.

    DSpace 7 pages are client-rendered Angular SPAs that contain no
    server-side metadata.  This function extracts the handle from the
    resolved URL, queries the REST API, and builds an HTML document that
    Parseland's generic publisher parser can extract authors, abstract,
    license, and PDF URLs from.

    Returns synthesized HTML string on success, or None on failure.
    """
    # Extract base URL and handle from the resolved URL
    # e.g. https://kops.uni-konstanz.de/handle/123456789/66470
    handle_match = re.search(r'(https?://[^/]+)/handle/(.+?)(?:\?|#|$)', resolved_url)
    if not handle_match:
        return None

    base_url = handle_match.group(1)
    handle = handle_match.group(2)

    # Search for the item by handle via the discover API
    try:
        search_resp = requests.get(
            f"{base_url}/server/api/discover/search/objects",
            params={"query": f"handle:{handle}"},
            headers={"Accept": "application/json"},
            timeout=bounded_timeout(15),
        )
        if search_resp.status_code != 200:
            logger.warning(f"DSpace 7 discover API returned {search_resp.status_code} for {resolved_url}")
            return None

        search_data = search_resp.json()
        objects = (search_data
                   .get("_embedded", {})
                   .get("searchResult", {})
                   .get("_embedded", {})
                   .get("objects", []))
        if not objects:
            logger.warning(f"DSpace 7 discover API returned no results for handle {handle}")
            return None

        item = objects[0].get("_embedded", {}).get("indexableObject", {})
        metadata = item.get("metadata", {})
    except Exception as e:
        logger.error(f"DSpace 7 REST API error for {resolved_url}: {e}")
        return None

    # Build HTML with citation_* meta tags
    meta_tags = []

    # Title
    for t in metadata.get("dc.title", []):
        meta_tags.append(f'<meta name="citation_title" content="{_esc(t["value"])}">')

    # Authors
    for a in metadata.get("dc.contributor.author", []):
        meta_tags.append(f'<meta name="citation_author" content="{_esc(a["value"])}">')

    # Abstract
    for ab in metadata.get("dc.description.abstract", []):
        meta_tags.append(f'<meta name="description" content="{_esc(ab["value"])}">')

    # DOI
    for doi in metadata.get("dc.identifier.doi", []):
        meta_tags.append(f'<meta name="citation_doi" content="{_esc(doi["value"])}">')

    # Date
    for d in metadata.get("dc.date.issued", []):
        meta_tags.append(f'<meta name="citation_date" content="{_esc(d["value"])}">')

    # Language
    for lang in metadata.get("dc.language.iso", []):
        meta_tags.append(f'<meta name="citation_language" content="{_esc(lang["value"])}">')

    # Journal / source
    for src in metadata.get("source.periodicalTitle", []):
        meta_tags.append(f'<meta name="citation_journal_title" content="{_esc(src["value"])}">')

    # Publisher
    for pub in metadata.get("source.publisher", []) or metadata.get("dc.publisher", []):
        meta_tags.append(f'<meta name="citation_publisher" content="{_esc(pub["value"])}">')

    # ISSN
    for issn in metadata.get("source.identifier.issn", []):
        meta_tags.append(f'<meta name="citation_issn" content="{_esc(issn["value"])}">')

    # Volume / issue / pages
    for vol in metadata.get("source.bibliographicInfo.volume", []):
        meta_tags.append(f'<meta name="citation_volume" content="{_esc(vol["value"])}">')
    for iss in metadata.get("source.bibliographicInfo.issue", []):
        meta_tags.append(f'<meta name="citation_issue" content="{_esc(iss["value"])}">')
    for fp in metadata.get("source.bibliographicInfo.firstPage", []):
        meta_tags.append(f'<meta name="citation_firstpage" content="{_esc(fp["value"])}">')
    for lp in metadata.get("source.bibliographicInfo.lastPage", []):
        meta_tags.append(f'<meta name="citation_lastpage" content="{_esc(lp["value"])}">')

    # License / rights
    for rights in metadata.get("dc.rights", []):
        meta_tags.append(f'<meta name="dc.rights" content="{_esc(rights["value"])}">')
    for rights_uri in metadata.get("dc.rights.uri", []):
        meta_tags.append(f'<meta name="dc.rights.uri" content="{_esc(rights_uri["value"])}">')

    # Canonical URL
    meta_tags.append(f'<link rel="canonical" href="{_esc(resolved_url)}">')

    # Try to get PDF bitstream URL
    bundles_url = item.get("_links", {}).get("bundles", {}).get("href")
    if bundles_url:
        try:
            bundles_resp = requests.get(
                bundles_url,
                headers={"Accept": "application/json"},
                timeout=bounded_timeout(10),
            )
            if bundles_resp.status_code == 200:
                bundles = bundles_resp.json().get("_embedded", {}).get("bundles", [])
                for bundle in bundles:
                    if bundle.get("name") == "ORIGINAL":
                        bitstreams_url = bundle.get("_links", {}).get("bitstreams", {}).get("href")
                        if bitstreams_url:
                            bs_resp = requests.get(
                                bitstreams_url,
                                headers={"Accept": "application/json"},
                                timeout=bounded_timeout(10),
                            )
                            if bs_resp.status_code == 200:
                                for bs in bs_resp.json().get("_embedded", {}).get("bitstreams", []):
                                    fmt = bs.get("format", "")
                                    name = bs.get("name", "")
                                    if name.lower().endswith(".pdf") or "pdf" in str(fmt).lower():
                                        content_url = bs.get("_links", {}).get("content", {}).get("href")
                                        if content_url:
                                            meta_tags.append(f'<meta name="citation_pdf_url" content="{_esc(content_url)}">')
                                            break
        except Exception as e:
            logger.warning(f"DSpace 7 bitstream lookup failed for {resolved_url}: {e}")

    meta_block = "\n".join(meta_tags)
    title = metadata.get("dc.title", [{}])[0].get("value", "") if metadata.get("dc.title") else ""
    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="UTF-8">
<title>{_esc(title)}</title>
{meta_block}
</head>
<body>
<!-- Synthesized from DSpace 7 REST API -->
</body>
</html>"""


def _esc(text):
    """Escape text for safe inclusion in HTML attribute values."""
    if not text:
        return ""
    return (text
            .replace("&", "&amp;")
            .replace('"', "&quot;")
            .replace("<", "&lt;")
            .replace(">", "&gt;"))


def before_retry(retry_state):
    redirected_url = retry_state.outcome.result().url
    logger.info(f"retrying due to {retry_state.outcome.result().status_code}")
    retry_state.kwargs['redirected_url'] = redirected_url
    retry_state.kwargs['attempt_n'] = retry_state.attempt_number


def is_retry_status(response):
    return response.status_code in {429, 500, 502, 503}


def too_little_time_to_retry(retry_state):
    """The retry waits 4-10 s and then needs time for a fetch; skip it when the budget can't cover that."""
    left = time_left()
    return left is not None and left < 15


def _fetch_from_fixed_address(url, verify):
    """oxjob #2381: fetch a listed repository's page from the harvester's fixed address with the harvester's
    User-Agent. Returns the response when the site let us through, or None to use the usual route (the URL isn't
    listed, the site hasn't allowlisted us yet, our proxy is down, or the fetch failed)."""
    if not fixed_address.usable(url):
        return None
    try:
        resp, body = get_within_budget(
            url,
            headers={"User-Agent": fixed_address.USER_AGENT},
            connect_timeout=fixed_address.CONNECT_SECONDS,
            read_timeout=fixed_address.FIRST_BYTE_SECONDS,
            verify=verify,
            session=fixed_address.session(),
            proxies=fixed_address.proxies(),
            max_bytes=RANGE_MAX_PDF_BYTES,
        )
    except requests.exceptions.RequestException as e:
        logger.warning(f"Fixed-address fetch failed for {url}: {e}; using the usual route")
        fixed_address.mark_refused(url)
        return None
    is_pdf = has_pdf_magic(body)
    kind = page_class.classify(body, 'pdf' if is_pdf else 'html', resp.status_code, resp.url)
    if not fixed_address.let_through(resp.status_code, kind):
        logger.info(f"Fixed-address fetch of {url} not let through ({resp.status_code}, {kind}); using the usual route")
        # A listed page that redirected off-site and was refused there says nothing about the listed repository, and a
        # sign-in or not-found page answers for that one item (a restricted file), not for the address (oxjob #2741).
        if fixed_address.is_listed(resp.url or url) and kind not in ('login', 'not_found'):
            fixed_address.mark_refused(url)
        return None
    logger.info(f"Fixed-address fetch of {url}: {resp.status_code}, {kind}")
    return ResponseObject(
        content=body if is_pdf else body.decode('utf-8', 'ignore'),
        headers=[{"name": k, "value": v} for k, v in resp.headers.items()],
        status_code=resp.status_code,
        url=resp.url,
    )


# oxjob #2784: the Zyte API gives up on a response body over ~10 MB: after ~14-45 s it answers 520 "Website Ban", so
# big PDFs (theses, books, reports) never stored and their works got no PDF link. Zyte passes a Range header through
# and returns the site's 206, so after such a 520 on a file URL, a file the site serves as a PDF over the limit is
# fetched in byte ranges under it and joined.
# A file over this is too big for one Zyte answer; under it, a 520 is a ban, not size.
RANGE_MIN_PDF_BYTES = 9_500_000
# 8 MiB: some repositories answer a bigger range with only its first 8 MiB (digital.lib.utk.edu).
RANGE_CHUNK_BYTES = 8 * 1024 * 1024
# The first range is small: it checks the file (206, PDF bytes, total size, validators) in ~1 s before the big ones.
RANGE_PROBE_BYTES = 65_536
# 100 MB: in a 1,500-URL sample of failed PDF fetches (1 Dec 2026) the big ones were median 21 MB, p90 75 MB, 12 of
# 249 over 100 MB. openalex-grobid parses up to 150 MB; raise this toward that with the task's memory.
RANGE_MAX_PDF_BYTES = 100 * 1000 * 1000
RANGE_PARALLEL = 4
# shortcut: one byte budget per gunicorn process for big PDFs in flight, held until the fetch's worker threads exit. A
# fetch holds ~2x its size at the join (the ranges and the joined copy) and a task has 3 GB for 4 processes (average
# ~40% used, peaks ~90%); big PDFs are ~100 an hour across ~200 processes, so two in one task at once is rare.
# Upgrade path past that: assemble on disk or upload S3 multipart parts as they arrive.
RANGE_INFLIGHT_BYTES = RANGE_MAX_PDF_BYTES
# Don't start without time for a HEAD and the ranges; stop fetching ranges this long before the request budget ends,
# so the harvest can still store the file before the load balancer hangs up.
RANGE_MIN_SECONDS = 12.0
RANGE_STORE_SECONDS = 5.0
_FILE_URL_RE = re.compile(r"\.pdf\b|/pdf\b|download|bitstream|/files?/|/content\b|viewcontent\.cgi|[?&]sequence=",
                          re.IGNORECASE)
# Hosts whose failed PDF fetches were mostly files over the limit (1 Dec 2026 sample: 26-30 of 30) and that answer Range.
# On them the plain GET's 520 often takes 40-55 s, leaving no time for ranges, so a file URL asks for its size first.
# Not zenodo.org: most of its files are small and it gets tens of thousands of fetches a day; Zyte's HEAD there took
# over 20 s on 43% of them (1 Dec 2026, 11:28-13:30 CT), which halved a 40,000-file campaign's rate and sent 10% of
# its fetches past the request budget. Its PDFs are asked for as file downloads instead (_is_zenodo_pdf_url).
RANGE_FIRST_HOSTS = (
    "teses.usp.br",
    "archaeologydataservice.ac.uk",
    "files.eric.ed.gov",
    "era.ed.ac.uk",
)
_PDF_MEDIA_TYPES = ("application/octet-stream", "binary/octet-stream", "application/download",
                    "application/x-download", "application/force-download")
_CONTENT_RANGE_RE = re.compile(r"^\s*bytes\s+(\d+)-(\d+)/(\d+)\s*$", re.IGNORECASE)
_range_budget_lock = threading.Lock()
_range_bytes_in_flight = 0


@dataclass
class _Range:
    body: bytes
    total: int
    url: str
    validators: tuple  # (ETag, Last-Modified): every range of one file must carry the same


def _zyte_headers(data):
    return {(h.get("name") or "").lower(): (h.get("value") or "").strip() for h in data.get("httpResponseHeaders") or []}


def _may_be_big_file(url, zyte_params):
    """A plain body fetch of a file URL: browser renders, cookie sessions and page actions keep their 520."""
    return (bool(zyte_params.get("httpResponseBody")) and not zyte_params.get("browserHtml")
            and not zyte_params.get("actions") and not zyte_params.get("requestCookies")
            and not _needs_cookie_fetch(url) and bool(_FILE_URL_RE.search(url)))


def _reserve_range_bytes(n, url):
    global _range_bytes_in_flight
    with _range_budget_lock:
        if _range_bytes_in_flight + n > RANGE_INFLIGHT_BYTES:
            logger.info(f"Not fetching {url} in ranges now: {_range_bytes_in_flight} bytes of big PDFs in flight")
            return False
        _range_bytes_in_flight += n
        return True


def _release_range_bytes(n):
    global _range_bytes_in_flight
    with _range_budget_lock:
        _range_bytes_in_flight -= n


def _release_after(pool, n):
    """Free n bytes of the budget once the pool's worker threads have exited (a range already running keeps reading)."""
    pool.shutdown(wait=True)
    _release_range_bytes(n)


def _seconds_to(stop_at):
    return None if stop_at is None else stop_at - time()


def _fetch_range(url, start, end, key, stop_at, stop=None):
    """Bytes start..end (inclusive) of url through the Zyte API, or None unless the site answered 206 with exactly
    those bytes. Runs in worker threads, so the key and the deadline come in as arguments."""
    if stop is not None and stop.is_set():
        return None
    data = requests.post(
        "https://api.zyte.com/v1/extract", auth=(key, ""), timeout=bounded_timeout((10, 60), _seconds_to(stop_at)),
        json={"url": url, "httpResponseBody": True, "httpResponseHeaders": True,
              "customHttpRequestHeaders": [{"name": "Range", "value": f"bytes={start}-{end}"}]},
    ).json()
    if data.get("statusCode") != 206:
        logger.info(f"Range {start}-{end} of {url}: Zyte {data.get('status') or data.get('statusCode')}, not 206")
        return None
    headers = _zyte_headers(data)
    match = _CONTENT_RANGE_RE.match(headers.get("content-range", ""))
    body = a2b_base64(data.pop("httpResponseBody", None) or "")  # decodes the str in place: no second copy
    if not match or (int(match.group(1)), int(match.group(2))) != (start, end) or len(body) != end - start + 1:
        logger.info(f"Range {start}-{end} of {url}: got {headers.get('content-range')!r}, {len(body)} bytes")
        return None
    return _Range(body, int(match.group(3)), data.get("url") or url,
                  (headers.get("etag"), headers.get("last-modified")))


def _head_allows_ranges(url, key, stop_at):
    """HEAD through Zyte: a cheap ban filter (a banned site answers 520 in ~1 s) and, when the site gives a size and a
    type, a filter on those. A HEAD without a size passes: the first range decides."""
    head = requests.post("https://api.zyte.com/v1/extract", auth=(key, ""),
                         timeout=bounded_timeout((10, 20), _seconds_to(stop_at)),
                         json={"url": url, "httpRequestMethod": "HEAD", "httpResponseHeaders": True}).json()
    headers = _zyte_headers(head)
    media_type = headers.get("content-type", "").split(";")[0].strip().lower()
    length = headers.get("content-length", "")
    size = int(length) if length.isascii() and length.isdigit() else None
    is_pdf_type = "pdf" in media_type or media_type in _PDF_MEDIA_TYPES
    ok = (head.get("statusCode") == 200 and headers.get("accept-ranges", "").lower() != "none"
          and (size is None or (is_pdf_type and RANGE_MIN_PDF_BYTES < size <= RANGE_MAX_PDF_BYTES)))
    if not ok:
        logger.info(f"Not a big PDF at {url}: HEAD {head.get('statusCode') or head.get('status')} {media_type!r} {size}")
    return ok


def _fetch_big_pdf_in_ranges(url):
    """The PDF at url, fetched in byte ranges through the Zyte API, or None to keep the answer we had.

    HEAD first (see _head_allows_ranges), then a small first range alone: it must be a 206 that starts like a PDF and
    names a total over RANGE_MIN_PDF_BYTES and at most RANGE_MAX_PDF_BYTES. Only then the rest, in RANGE_CHUNK_BYTES
    ranges, RANGE_PARALLEL at a time; the first bad one stops the rest. Every range must be a 206 with exactly the
    bytes asked for, the same total and the same ETag / Last-Modified as the first, and must not repeat the file's
    opening bytes.
    """
    left = time_left()
    if left is not None and left < RANGE_MIN_SECONDS:
        return None
    stop_at = None if left is None else time() + left - RANGE_STORE_SECONDS
    key = zyte_key.current()
    started = time()
    reserved, pool = 0, None
    try:
        if not _head_allows_ranges(url, key, stop_at):
            return None
        first = _fetch_range(url, 0, RANGE_PROBE_BYTES - 1, key, stop_at)
        if first is None or not has_pdf_magic(first.body):
            return None
        total = first.total
        if not RANGE_MIN_PDF_BYTES < total <= RANGE_MAX_PDF_BYTES:
            logger.info(f"Not fetching {url} in ranges: {total} bytes")
            return None
        if not _reserve_range_bytes(total, url):
            return None
        reserved = total

        spans = [(start, min(start + RANGE_CHUNK_BYTES, total) - 1)
                 for start in range(RANGE_PROBE_BYTES, total, RANGE_CHUNK_BYTES)]
        stop = threading.Event()
        pool = ThreadPoolExecutor(max_workers=min(RANGE_PARALLEL, len(spans)))
        futures = [pool.submit(_fetch_range, url, start, end, key, stop_at, stop) for start, end in spans]
        try:
            for future in as_completed(futures, timeout=None if stop_at is None else max(stop_at - time(), 0)):
                part = future.result()
                if (part is None or part.total != total or part.validators != first.validators
                        or part.body[:64] == first.body[:64]):
                    if part is not None:
                        logger.info(f"A range of {url} doesn't match the first: {part.total} bytes, "
                                    f"{part.validators} vs {first.validators}")
                    stop.set()
                    return None
        except FuturesTimeout:
            logger.info(f"Ran out of time fetching {url} in {len(spans) + 1} ranges")
            stop.set()
            return None
        content = b"".join([first.body] + [future.result().body for future in futures])
        if len(content) != total:
            return None
        logger.info(f"Fetched {url} in {len(spans) + 1} ranges: {total} bytes in {elapsed(started, 1)} s")
        return ResponseObject(
            content=content,
            headers=[{"name": "Content-Type", "value": "application/pdf"},
                     {"name": "Content-Length", "value": str(total)}],
            status_code=200,
            url=first.url,
        )
    except (requests.exceptions.RequestException, ValueError, DeadlineExceeded) as e:
        logger.info(f"Fetching {url} in ranges failed: {e}")
        return None
    finally:
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)
            threading.Thread(target=_release_after, args=(pool, reserved), daemon=True).start()
        elif reserved:
            _release_range_bytes(reserved)


@retry(stop=stop_any(stop_after_attempt(2), too_little_time_to_retry),
       wait=wait_exponential(multiplier=1, min=4, max=10),
       retry=retry_if_result(is_retry_status),
       before_sleep=before_retry)
def http_get(url,
             headers=None,
             read_timeout=60,
             connect_timeout=60,
             stream=False,
             publisher=None,
             session_id=None,
             ask_slowly=False,
             verify=False,
             cookies=None,
             redirected_url=None,
             attempt_n=0,
             doi=None,
             force_direct=False,
             follow_meta_refresh=True):
    """
    Unified function that handles both DOI resolution and Zyte API calls.

    force_direct: fetch the site ourselves, skipping the Zyte publisher recipes. The caller asks for
    this when retrying a page Zyte was banned from (oxjob #1712: 36% of those load directly). One
    exception: a direct fetch that lands on Elsevier linkinghub's "Redirecting" stub follows its
    target the normal way, which may use Zyte (oxjob #1790).

    follow_meta_refresh: a same-site, zero-delay meta-refresh stub (meta_refresh_redirect) is followed once, by
    the same route, and the target's response is returned instead (oxjob #2739). The follow passes False: one hop.
    """
    headers = headers or {}
    start_time = time()

    def meta_refresh_target_response(r, request_headers=dict(headers)):
        """The target's response when r is a meta-refresh stub, else None. A target that HTTP-redirects to another
        site gives the stub back, as stored before: the follow never trades a stub for another site's page. A target
        that fails gives the failure, so the retry lane fetches the URL again instead of keeping the stub."""
        target = meta_refresh_redirect(r) if follow_meta_refresh else None
        if not target:
            return None
        logger.info(f"Following meta refresh stub at {r.url} to {target}")
        followed = http_get(
            url=target,
            headers=request_headers,
            read_timeout=read_timeout,
            connect_timeout=connect_timeout,
            stream=stream,
            publisher=publisher,
            session_id=session_id,
            ask_slowly=ask_slowly,
            verify=verify,
            cookies=cookies,
            attempt_n=attempt_n,
            doi=doi,
            force_direct=force_direct,
            follow_meta_refresh=False,
        )
        if followed.status_code == 200 and not _same_site(r.url, followed.url or target):
            logger.info(f"Meta refresh target {target} landed on {followed.url}, another site; keeping the stub")
            return r
        return followed
    os.environ["HTTP_PROXY"] = ""

    # Use redirected URL if provided (from retry mechanism)
    if redirected_url:
        logger.info(f"Using redirected URL: {redirected_url}")
        url = redirected_url

    # Publisher-specific Zyte recipes run on the first attempt only, and never on a direct retry.
    use_recipes = not attempt_n and not force_direct

    try:
        logger.info(f"LIVE GET on {url}")

        # NVA's file link never answers the file itself, so this runs on every attempt: a plain GET would store its
        # JSON as the result, and the URL is never fetched again.
        if _is_nva_file_url(url):
            return _fetch_nva_file(url, connect_timeout, read_timeout)

        # Wiley: the in-page browser exfil beats both the shared-session rewrite
        # and the plain body strategies on the same DOIs (12/13 vs 5/13), so it
        # leads; the old strategies stay on as a fallback.
        if use_recipes and _looks_like_direct_pdf_url(url) and _is_wiley_browser_pdf_url(url):
            return _fetch_wiley_pdf(url)

        # For hosts that gate direct PDF URLs with Cloudflare-style fingerprint
        # checks, fetch via the DOI landing page within a shared Zyte session.
        # See _fetch_via_landing_page and LANDING_PAGE_REWRITE_HOSTS.
        if doi and use_recipes and _should_use_landing_page_rewrite(url):
            return _fetch_via_landing_page(url, doi)

        if use_recipes and _is_wiley_pdfdirect_url(url):
            return _fetch_wiley_pdfdirect(url)

        # Every attempt, not only the first: the usual route below would ask IOP from a subscriber's address (oxjob #1290)
        if not force_direct and _is_iop_article_pdf_url(url):
            return _fetch_iop_article_pdf(url, connect_timeout, read_timeout)

        if use_recipes and _is_acm_pdf_url(url):
            return _fetch_acm_pdf(url, connect_timeout, read_timeout)

        if use_recipes and _is_acs_pdf_url(url):
            return _fetch_acs_pdf(url, connect_timeout, read_timeout)

        if use_recipes and _is_scholarhub_pdf_url(url):
            return _fetch_scholarhub_pdf(url, connect_timeout, read_timeout)

        if use_recipes and _is_erudit_pdf_url(url):
            return _fetch_erudit_pdf(url, connect_timeout, read_timeout, verify)

        if use_recipes and _is_peerj_pdf_url(url):
            return _fetch_peerj_pdf(url, connect_timeout, read_timeout)

        if use_recipes and _is_sba_ojs_pdf_url(url):
            return _fetch_sba_ojs_pdf(url, connect_timeout, read_timeout, verify)

        _sd_am_pii = _sciencedirect_am_pii(url) if use_recipes else None
        if _sd_am_pii:
            return _fetch_sciencedirect_am_pdf(_sd_am_pii, connect_timeout, read_timeout, doi=doi)

        if use_recipes and _is_sciencedirect_pdf_url(url):
            return _fetch_sciencedirect_pdf(url, connect_timeout, read_timeout, doi=doi)

        _ssrn_id = _ssrn_abstract_id(url, doi) if use_recipes else None
        if _ssrn_id:
            return _fetch_ssrn_pdf(_ssrn_id, connect_timeout, read_timeout)

        # oxjob #3217: a DSpace 7 file link is an app route; ask the repository's REST API for the file first, by the
        # same route as the link (a direct retry stays direct). Anything but a PDF falls back to the link, as before.
        dspace7_url = dspace7_content_url(url) if not attempt_n else None
        if dspace7_url:
            try:
                # one try: a restricted file answers 401, which through Zyte reads as a retryable 500
                rest = http_get.retry_with(stop=stop_after_attempt(1))(
                    dspace7_url, headers=headers, read_timeout=read_timeout, connect_timeout=connect_timeout,
                    publisher=publisher, session_id=session_id, ask_slowly=ask_slowly, verify=verify, cookies=cookies,
                    force_direct=force_direct, follow_meta_refresh=False)
            except (tenacity.RetryError, requests.exceptions.RequestException) as e:
                logger.info(f"DSpace 7 REST address {dspace7_url} failed ({type(e).__name__}); fetching {url}")
                rest = None
            if (rest is not None and rest.status_code == 200 and isinstance(rest.content, bytes)
                    and has_pdf_magic(rest.content)):
                logger.info(f"DSpace 7 file link {url}: PDF from its REST address {dspace7_url}")
                return rest
            if rest is not None:
                logger.info(f"DSpace 7 REST address {dspace7_url} gave {rest.status_code}, no PDF; fetching {url}")

        # Check if it's a DOI or Handle URL that needs resolution
        is_doi_url = 'doi.org/' in url
        is_handle_url = 'hdl.handle.net/' in url

        if (is_doi_url or is_handle_url) and not attempt_n:  # Only resolve on first attempt
            logger.info(f"Resolving {'DOI' if is_doi_url else 'Handle'} URL: {url}")
            redirect_info = resolve_doi_redirects(url)

            if redirect_info:
                final_url = redirect_info.get("final_url")
                should_use_resolved_url = (
                    final_url
                    and (
                        redirect_info["status_code"] < 400
                        or is_browser_html_url(final_url)
                        or is_direct_fetch_url(final_url)
                        or sciencedirect_article_url_from_pdf_asset(final_url)
                        or fixed_address.usable(final_url)
                    )
                )
                if should_use_resolved_url:
                    url = final_url
                    logger.info(f"Resolved to: {url}")

        sciencedirect_article_url = sciencedirect_article_url_from_pdf_asset(url)
        if sciencedirect_article_url:
            logger.info(f"Rewriting ScienceDirect PDF asset URL to article landing page: {sciencedirect_article_url}")
            url = sciencedirect_article_url

        jbc_fulltext_url = jbc_fulltext_url_from_url(url)
        if jbc_fulltext_url:
            logger.info(f"Rewriting JBC PDF/LinkingHub URL to article landing page: {jbc_fulltext_url}")
            url = jbc_fulltext_url

        # oxjob #2381: a listed repository's pages come from our fixed address first (after DOI and handle
        # resolution, so a handle that lands on a listed repository counts too).
        r = _fetch_from_fixed_address(url, verify)
        if r is not None:
            followed = meta_refresh_target_response(r)
            return r if followed is None else followed

        # Direct fetch for open-access sites that don't need Zyte, and for direct retries
        if force_direct or is_direct_fetch_url(url):
            logger.info(f"Direct fetch (bypassing Zyte{', direct retry' if force_direct else ''}) for {url}")
            try:
                direct_resp, direct_body = get_within_budget(
                    url,
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                    connect_timeout=connect_timeout,
                    read_timeout=read_timeout,
                    verify=verify,
                    max_bytes=RANGE_MAX_PDF_BYTES,
                )
                r = ResponseObject(
                    content=direct_body,
                    headers=[{"name": k, "value": v} for k, v in direct_resp.headers.items()],
                    status_code=direct_resp.status_code,
                    url=direct_resp.url,
                )
                if not isinstance(r.content, bytes) or not has_pdf_magic(r.content):
                    try:
                        r.content = r.content.decode('utf-8', 'ignore') if isinstance(r.content, bytes) else r.content
                    except (UnicodeDecodeError, AttributeError):
                        pass
                # oxjob #1790: #1712's direct retries of Elsevier DOIs get linkinghub's "Redirecting" stub (~180 a day
                # in Oct 2026; nearly all stubs stored since 17 Oct came this way). Follow it the normal way, as the
                # Zyte path below does: ScienceDirect and the society journal hosts answer direct fetches with a
                # Cloudflare 403, so this one follow may use Zyte even on a direct retry.
                stub_target = linkinghub_redirect(r)
                if stub_target:
                    logger.info(f"Following linkinghub stub from a direct fetch to {stub_target}")
                    return http_get(
                        url=stub_target,
                        headers=headers,
                        read_timeout=read_timeout,
                        connect_timeout=connect_timeout,
                        stream=stream,
                        publisher=publisher,
                        session_id=session_id,
                        ask_slowly=ask_slowly,
                        verify=verify,
                        cookies=cookies,
                        attempt_n=attempt_n,
                        follow_meta_refresh=follow_meta_refresh,
                    )
                followed = meta_refresh_target_response(r)
                if followed is not None:
                    return followed
                if _is_empty_dspace7_shell(r.content):
                    # DSpace 7 bitstream/download URLs: rewrite to REST API
                    # content endpoint to get the actual PDF
                    bitstream_match = re.search(
                        r'(https?://[^/]+)/bitstreams/([0-9a-f-]+)/download',
                        r.url
                    )
                    if bitstream_match:
                        api_url = f"{bitstream_match.group(1)}/server/api/core/bitstreams/{bitstream_match.group(2)}/content"
                        logger.info(f"DSpace 7 SPA detected on bitstream URL {r.url}, fetching PDF from REST API: {api_url}")
                        try:
                            pdf_resp, pdf_body = get_within_budget(
                                api_url,
                                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                                connect_timeout=connect_timeout,
                                read_timeout=read_timeout,
                                verify=verify,
                                max_bytes=RANGE_MAX_PDF_BYTES,
                            )
                            if pdf_resp.status_code == 200 and pdf_body[:5] == b'%PDF-':
                                r.content = pdf_body
                                r.url = api_url
                                return r
                        except requests.exceptions.RequestException as e:
                            logger.warning(f"DSpace 7 REST API PDF fetch failed for {api_url}: {e}")

                    # Landing page: synthesize HTML with metadata from REST API
                    synthesized = _fetch_dspace7_metadata(r.url)
                    if synthesized:
                        logger.info(f"DSpace 7 SPA detected at {r.url}, synthesized HTML from REST API")
                        r.content = synthesized
                return r
            except requests.exceptions.RequestException as e:
                logger.error(f"Direct fetch failed for {url}: {e}, falling back to Zyte")

        # Set up Zyte API parameters
        zyte_params = {
            "url": url,
            "httpResponseBody": True,
            "httpResponseHeaders": True,
        }

        # Check if URL is likely a PDF
        is_likely_pdf_url = _looks_like_direct_pdf_url(url)

        # Special handling for PMC PDFs that need JavaScript to bypass challenges
        is_pmc_pdf = ('ncbi.nlm.nih.gov' in url or 'pmc.ncbi.nlm.nih.gov' in url) and is_likely_pdf_url

        if is_pmc_pdf:
            logger.info(f"Using browserHtml with httpResponseBody for PMC PDF: {url}")
            zyte_params["browserHtml"] = True
            zyte_params["httpResponseBody"] = True
            zyte_params["javascript"] = True
        elif is_browser_html_url(url) and not is_likely_pdf_url:
            logger.info(f"Setting browserHtml to True and javascript to True for {url}")
            zyte_params["browserHtml"] = True
            zyte_params["httpResponseBody"] = False
            zyte_params["javascript"] = True

        if is_browser_html_url(url) or is_pmc_pdf:
            # Apply site-specific settings
            if 'saemobilus.sae.org/articles' in url:
                zyte_params["actions"] = [{"action": "waitForSelector",
                                           "selector": {"type": "css", "state": "visible", "value": "#itemDnlBtn"}}]
            elif '10.1016/j.physletb' in url:
                zyte_params["actions"] = [
                    {"action": "waitForSelector",
                     "selector": {"type": "css", "state": "visible", "value": "#show-more-btn"}},
                    {"action": "click", "selector": {"type": "css", "value": "#show-more-btn"}},
                    {"action": "waitForSelector", "timeout": 15,
                     "selector": {"type": "css", "state": "visible",
                                  "value": "div.author-collaboration div.author-group"}}]
            elif 'sciencedirect.com/science/article' in url or 'linkinghub.elsevier.com/retrieve/pii' in url:
                zyte_params["actions"] = [
                    {"action": "evaluate",
                     "source": '(function(){ var btn = document.getElementById("show-more-btn"); if(btn) btn.click(); })()'},
                    {"action": "waitForTimeout", "timeout": 5}]
            elif 'adsabs.harvard.edu' in url:
                zyte_params["actions"] = [
                    {"action": "waitForSelector",
                     "selector": {"type": "css", "state": "visible", "value": "#toggle-aff"}},
                    {"action": "click", "selector": {"type": "css", "value": "#toggle-aff"}},
                    {"action": "waitForSelector", "timeout": 15,
                     "selector": {"type": "css", "state": "visible", "value": "span.affiliation"}}]
            elif 'doi.org/10.2196' in url:
                zyte_params["actions"] = [
                    {"action": "waitForSelector",
                     "selector": {"type": "css", "state": "visible", "value": "#toggle-aff"}},
                    {"action": "click", "selector": {"type": "css", "value": "#toggle-aff"}},
                    {"action": "waitForSelector", "timeout": 15,
                     "selector": {"type": "css", "state": "visible", "value": "span.affiliation"}}]
            elif '10.1103/physrevc' in url:
                zyte_params["actions"] = [{"action": "waitForSelector",
                                           "selector": {"type": "css", "state": "visible",
                                                        "value": "section.authors div.help-message"}},
                                          {"action": "click",
                                           "selector": {"type": "css", "value": "section.authors div.help-message"}},
                                          {"action": "waitForSelector", "timeout": 15,
                                           "selector": {"type": "css", "state": "visible",
                                                        "value": "section.authors ul li"}}]
            elif 'medsciencegroup.us' in url:
                zyte_params["requestCookies"] = [
                    {"name": "queryhead1", "value": "true", "domain": "medsciencegroup.us"}]
            elif any(re.search(f"(^|[./])({re.escape(host)})(/|$)", url) for host in SOPHIA_HOSTS):
                zyte_params["actions"] = SOPHIA_ACTIONS
            elif _host_matches(url, SCIENGINE_URLS):
                zyte_params["actions"] = SCIENGINE_ACTIONS
            elif _host_matches(url, PSYCNET_URLS):
                zyte_params["actions"] = PSYCNET_ACTIONS

        # Make the API call
        # oxjob #2784: on a host of big files, a big PDF is fetched in ranges before a plain GET can spend the budget
        tried_ranges = _may_be_big_file(url, zyte_params) and _host_matches(url, RANGE_FIRST_HOSTS)
        if tried_ranges:
            big_pdf = _fetch_big_pdf_in_ranges(url)
            if big_pdf is not None:
                return big_pdf

        # oxjob #1712: anything but a PDF (a restricted record's page, a ban, no answer) goes on to the plain fetch,
        # except a file refused for its size, which that can't return either
        if _is_zenodo_pdf_url(url) and _may_be_big_file(url, zyte_params):
            status, pdf = _download_pdf(url, first_byte_timeout=ZENODO_FIRST_BYTE_SECONDS)
            if pdf is not None:
                return pdf
            if status == FILE_REFUSED:
                return ResponseObject(content='', headers=[], status_code=520, url=url)

        zyte_api_response = call_with_zyte_api(url, zyte_params)
        good_status_code = zyte_api_response.get('statusCode')
        bad_status_code = zyte_api_response.get('status')

        if good_status_code is not None and good_status_code < 400:
            logger.info(f"Zyte API good status code for {url}: {good_status_code}")

            headers = zyte_api_response.get('httpResponseHeaders', [])

            content = None
            if 'httpResponseBody' in zyte_api_response:
                content = b64decode(zyte_api_response.get('httpResponseBody'))
            elif 'browserHtml' in zyte_api_response:
                content = zyte_api_response.get('browserHtml').encode()
            else:
                content = b''

            # Create response object
            r = ResponseObject(
                content=content,
                headers=headers,
                status_code=good_status_code,
                url=zyte_api_response.get('url', url),
            )

            # Check if content is PDF by signature first (most reliable)
            is_pdf = False
            if isinstance(r.content, bytes) and len(r.content) > 4:
                # oxjob #2531: a PDF may start with a byte-order mark or whitespace (Zenodo serves such files as
                # octet-stream); decoding one to text broke its hash (Sentry HARVESTER-C) and the stored file
                is_pdf = has_pdf_magic(r.content)

            # Also check Content-Type header as backup
            if not is_pdf:
                content_type = r.headers.get("Content-Type", "").lower()
                is_pdf = "application/pdf" in content_type

            # Only decode to UTF-8 if it's definitely not a PDF
            if not is_pdf and isinstance(r.content, bytes):
                try:
                    r.content = r.content.decode('utf-8', 'ignore')
                except (UnicodeDecodeError, AttributeError):
                    # Keep as binary if decoding fails
                    pass

            # Pages that only point elsewhere: doi.org's Crossref chooser, Elsevier linkinghub's "Redirecting" stub
            redirect_url = chooser_redirect(r) or linkinghub_redirect(r)
            if redirect_url:
                logger.info(f"Following redirect page to {redirect_url}")

                # Recursively follow the redirect
                return http_get(
                    url=redirect_url,
                    headers=headers,
                    read_timeout=read_timeout,
                    connect_timeout=connect_timeout,
                    stream=stream,
                    publisher=publisher,
                    session_id=session_id,
                    ask_slowly=ask_slowly,
                    verify=verify,
                    cookies=cookies,
                    attempt_n=attempt_n,
                    follow_meta_refresh=follow_meta_refresh,
                )
            followed = meta_refresh_target_response(r)
            if followed is not None:
                return followed

            # oxjob #1790: DSpace 7 shells fetched through Zyte (digital.library.adelaide.edu.au, lenus.ie: ~77K
            # stored empty in 14 days of Oct 2026) get the same REST API metadata as the direct path above
            if _is_empty_dspace7_shell(r.content):
                synthesized = _fetch_dspace7_metadata(r.url)
                if synthesized:
                    logger.info(f"DSpace 7 SPA detected at {r.url} via Zyte, synthesized HTML from REST API")
                    r.content = synthesized
                return r

            fulltext_url = elsevier_journal_fulltext_url_from_pdf_viewer(r.url)
            # oxjob #1790: page_class's definition, so the 271-byte viewer (society journals since ~Oct 2026: 117K DOIs
            # stored it in Oct alone) is swapped like the 536-byte one
            if fulltext_url and page_class.is_pdf_viewer(r.content):
                logger.info(f"PDF viewer shell detected at {r.url}, fetching fulltext page: {fulltext_url}")
                fulltext = http_get(
                    url=fulltext_url,
                    headers=headers,
                    read_timeout=read_timeout,
                    connect_timeout=connect_timeout,
                    stream=stream,
                    publisher=publisher,
                    session_id=session_id,
                    ask_slowly=ask_slowly,
                    verify=verify,
                    cookies=cookies,
                    attempt_n=attempt_n,
                    doi=doi,
                    follow_meta_refresh=follow_meta_refresh,
                )
                # oxjob #1790: a society site sometimes sends /fulltext to the journal's home page (gastrojournal.org,
                # 47 of 86 in the 2 Nov pilot; the same URLs gave the article minutes later). A home page is never the
                # article, so keep the viewer (evidence a PDF was served) rather than store it.
                if urlsplit(getattr(fulltext, 'url', None) or fulltext_url).path in ('', '/'):
                    logger.info(f"Fulltext page {fulltext_url} landed on the site root; keeping the PDF viewer page")
                    return r
                return fulltext

            return r
        else:
            # oxjob #2784: Zyte's 520 is also its answer to a body over ~10 MB; a big PDF is fetched in byte ranges
            if bad_status_code == 520 and not tried_ranges and _may_be_big_file(url, zyte_params):
                big_pdf = _fetch_big_pdf_in_ranges(url)
                if big_pdf is not None:
                    return big_pdf
            # Create a response for error cases
            r = ResponseObject(
                content='',
                headers=[],
                status_code=bad_status_code or 500,  # Use 500 as fallback
                url=url,
            )
            logger.info(f"Zyte API bad status code for {url}: {bad_status_code}")
            return r

    except Exception as e:
        logger.error(f"Error in http_get for {url}: {str(e)}")
        raise

    finally:
        logger.info(f"Finished http_get for {url} in {elapsed(start_time, 2)} seconds")


COOKIE_DOMAINS = [
    "iop.org",
    "wiley.com",
]

WILEY_PDFDIRECT_HOSTS = [
    "onlinelibrary.wiley.com",
    "agupubs.onlinelibrary.wiley.com",
]

IOP_ARTICLE_PDF_HOSTS = [
    "iopscience.iop.org",
]

ACM_PDF_HOSTS = [
    "dl.acm.org",
]

ACS_PDF_HOSTS = [
    "pubs.acs.org",
]

PEERJ_PDF_HOSTS = [
    "peerj.com",
]

SCHOLARHUB_PDF_HOSTS = [
    "scholarhub.ui.ac.id",
]

ERUDIT_PDF_HOSTS = [
    "erudit.org",
]

SBA_OJS_PDF_HOSTS = [
    "sba.org.br",
]

SCIENCEDIRECT_PDF_HOSTS = [
    "www.sciencedirect.com",
    "sciencedirect.com",
]


# Hosts that hide direct PDF URLs behind Cloudflare-style fingerprint checks.
# Direct httpResponseBody calls to the PDF URL get banned (Zyte 520), but
# fetching the DOI landing page first and then the PDF URL within the same
# Zyte session reuses the same egress IP + cookies, which the protection
# accepts. See _fetch_via_landing_page.
LANDING_PAGE_REWRITE_HOSTS = [
    "journalajess.com",
    "journals.sagepub.com",
    "karger.com",
    "rupress.org",
    "mdpi.com",
    # Added 2026-08-05: direct body fetches to these return Zyte 520 ban responses
    # on every strategy (default / Accept: application/pdf / Google referer), while
    # the landing-page session route returns real PDF bytes. Measured on OA articles:
    # Wiley 5/5, OUP 2/2 (incl. the watermark*.silverchair.com token redirect, which
    # only resolves inside the issuing session), T&F 2/2.
    "onlinelibrary.wiley.com",
    "academic.oup.com",
    "tandfonline.com",
    # Added 2026-08-10: AAN/Wolters Kluwer titles on Atypon, same failure shape.
    # Direct /doi/pdf/ and /doi/pdfdirect/ fetches return Zyte 520 on every
    # strategy; the session route returns real PDF bytes 6/6 on OA articles.
    # Bare host so the sibling journals (n., cp., ng., nn.) are covered too.
    "neurology.org",
]

# Since 21 Dec 2026 these hosts ban Zyte's plain body fetch of a PDF link (520 "Website Ban" after ~36 s) and refuse a
# direct fetch (403), while the landing-page session still gets the file (oxjob #1712). 24-25 Dec, failed links of open
# articles, session vs plain at the same time: RSC 14 of 14 vs 0, AIP 11 of 14 vs 0, JAMA 8 of 8 vs 0, Emerald 7 of 8 vs
# 1, JACC 6 of 8 vs 0, Royal Society 4 of 5 vs 2, ACS 9 of 22 vs 4. Session only: Cell, Lancet, MIT Press and ScienceOpen
# 4 of 4 each, ChemRxiv 3 of 4, PNAS and CABI 2 of 4, AHA 4 of 6. A closed article gives its page, as before. The
# session takes 15-60 s, so these fetches get the longer budget (needs_longer_budget).
SESSION_ONLY_PDF_HOSTS = [
    "pubs.rsc.org",
    "books.rsc.org",
    "pubs.aip.org",
    "pubs.acs.org",
    "jamanetwork.com",
    "emerald.com",
    "jacc.org",
    "royalsocietypublishing.org",
    "ahajournals.org",
    "journals.uchicago.edu",
    "cell.com",
    "thelancet.com",
    "chemrxiv.org",
    "scienceopen.com",
    "direct.mit.edu",
    "pnas.org",
    "cabidigitallibrary.org",
]

# The society journals Elsevier hosts, ~290 sites with one link form, /article/S0002-9149(00)01098-5/pdf: same ban, same
# day (~1,500 links a day, ~70% banned since; 14 of 24 open ones by session).
_ELSEVIER_SOCIETY_PDF_PATH_RE = re.compile(r"^/article/(?:PII)?S\d{4}-?\d{3}[\dX].*/pdf/?$", re.IGNORECASE)

# Hosts whose landing pages advertise citation_pdf_url=/doi/pdf/<doi>, which serves
# an HTML reader shell rather than PDF bytes. Only /doi/pdfdirect/<doi> returns the
# file, so the meta tag has to be upgraded rather than trusted. Verified live on
# 10.1212/wnl.0000000000201015: /doi/pdf/ -> html.gz, /doi/pdfdirect/ -> pdf.
PDFDIRECT_UPGRADE_HOSTS = [
    "neurology.org",
]

_CITATION_PDF_RE = re.compile(
    r'<meta\s+[^>]*name=["\']citation_pdf_url["\'][^>]*content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_CITATION_PDF_RE_REV = re.compile(
    r'<meta\s+[^>]*content=["\']([^"\']+)["\'][^>]*name=["\']citation_pdf_url["\']',
    re.IGNORECASE,
)


def _looks_like_direct_pdf_url(url):
    u = url.lower()
    return (
        u.endswith('.pdf')
        or '.pdf?' in u
        or '/pdf/' in u
        or u.endswith('/pdf')
        or '/pdf?' in u
        or '/pdfdirect/' in u
        or '/article/download/' in u
    )


def _is_wiley_pdfdirect_url(url):
    try:
        split_url = urlsplit(url)
    except ValueError:
        return False
    host = split_url.netloc.lower()
    path = split_url.path.lower()
    if "/doi/pdfdirect/" not in path:
        return False
    return any(host == wiley_host or host.endswith(f".{wiley_host}")
               for wiley_host in WILEY_PDFDIRECT_HOSTS)


# IOP's old PDF links, /0305-4470/16/11/007/pdf/0305-4470_16_11_007.pdf, which redirect to /article/<doi>/pdf
_IOP_OLD_PDF_PATH_RE = re.compile(r"^/\d{4}-\d{3}[\dx]/.+/pdf/[^/]+\.pdf$")


def _is_iop_article_pdf_url(url):
    try:
        split_url = urlsplit(url)
    except ValueError:
        return False
    host = split_url.netloc.lower()
    path = split_url.path.lower()
    if not (path.startswith("/article/") and path.endswith("/pdf")) and not _IOP_OLD_PDF_PATH_RE.match(path):
        return False
    return any(host == iop_host or host.endswith(f".{iop_host}")
               for iop_host in IOP_ARTICLE_PDF_HOSTS)


def _is_acm_pdf_url(url):
    try:
        split_url = urlsplit(url)
    except ValueError:
        return False
    host = split_url.netloc.lower()
    path = split_url.path.lower()
    if not path.startswith("/doi/pdf/"):
        return False
    return any(host == acm_host or host.endswith(f".{acm_host}")
               for acm_host in ACM_PDF_HOSTS)


def _is_acs_pdf_url(url):
    try:
        split_url = urlsplit(url)
    except ValueError:
        return False
    host = split_url.netloc.lower()
    path = split_url.path.lower()
    if not path.startswith("/doi/pdf/"):
        return False
    return any(host == acs_host or host.endswith(f".{acs_host}")
               for acs_host in ACS_PDF_HOSTS)


NVA_FILE_LINK = re.compile(r"^/publication/[^/]+/filelink/[^/]+/?$")


def _is_nva_file_url(url):
    try:
        split_url = urlsplit(url)
    except ValueError:
        return False
    return split_url.netloc.lower() == "api.nva.unit.no" and bool(NVA_FILE_LINK.match(split_url.path))


def _fetch_nva_file(url, connect_timeout=5, read_timeout=60):
    """Fetch a file from NVA, Norway's national research archive, by its file link (oxjob #2380).

    NVA serves files only through presigned S3 URLs: GET /publication/<id>/filelink/<file> answers JSON whose `id`
    is one, valid for minutes. So ask for it and fetch it at once. The response keeps the file link as its URL,
    because the presigned one expires and carries a session token.
    """
    failed = ResponseObject(content=b"", headers=[], status_code=520, url=url)
    try:
        link = requests.get(url, headers={"Accept": "application/json"},
                            timeout=bounded_timeout((connect_timeout, read_timeout)))
    except requests.exceptions.RequestException as exc:
        logger.warning(f"NVA file link request failed for {url}: {exc}")
        return failed
    if link.status_code != 200:
        # a removed or hidden file answers 4xx here; pass it on so the harvester records it as such
        return ResponseObject(content=link.content, headers=[{"name": k, "value": v} for k, v in link.headers.items()],
                              status_code=link.status_code, url=url)
    try:
        signed = link.json().get("id")
    except ValueError:
        signed = None
    if not (isinstance(signed, str) and signed.startswith("https://")):
        logger.warning(f"NVA file link for {url} answered no presigned URL")
        return failed
    try:
        response = requests.get(signed, timeout=bounded_timeout((connect_timeout, read_timeout)))
    except requests.exceptions.RequestException as exc:
        logger.warning(f"NVA presigned file fetch failed for {url}: {exc}")
        return failed
    return ResponseObject(
        content=response.content,
        headers=[{"name": k, "value": v} for k, v in response.headers.items()],
        status_code=response.status_code,
        url=url,
    )


def _is_peerj_pdf_url(url):
    try:
        split_url = urlsplit(url)
    except ValueError:
        return False
    host = split_url.netloc.lower()
    path = split_url.path.lower()
    if not path.startswith("/articles/") or not path.endswith(".pdf"):
        return False
    return any(host == peerj_host or host.endswith(f".{peerj_host}")
               for peerj_host in PEERJ_PDF_HOSTS)


def _is_scholarhub_pdf_url(url):
    try:
        split_url = urlsplit(url)
    except ValueError:
        return False
    host = split_url.netloc.lower()
    path = split_url.path.lower()
    if path != "/cgi/viewcontent.cgi":
        return False
    return any(host == scholarhub_host or host.endswith(f".{scholarhub_host}")
               for scholarhub_host in SCHOLARHUB_PDF_HOSTS)


def _is_erudit_pdf_url(url):
    try:
        split_url = urlsplit(url)
    except ValueError:
        return False
    host = split_url.netloc.lower()
    path = split_url.path.lower()
    if not path.endswith(".pdf"):
        return False
    return any(host == erudit_host or host.endswith(f".{erudit_host}")
               for erudit_host in ERUDIT_PDF_HOSTS)


def _is_sba_ojs_pdf_url(url):
    try:
        split_url = urlsplit(url)
    except ValueError:
        return False
    host = split_url.netloc.lower()
    path = split_url.path.lower()
    if not path.startswith("/open_journal_systems/index.php/cba/article/download/"):
        return False
    return any(host == sba_host or host.endswith(f".{sba_host}")
               for sba_host in SBA_OJS_PDF_HOSTS)


_SCIENCEDIRECT_PDF_PATH_RE = re.compile(
    r"^/science/article/(?:abs/|am/)?pii/[A-Za-z0-9]+/pdf/?$",
    re.IGNORECASE,
)


def _is_sciencedirect_pdf_url(url):
    """True only for the ScienceDirect PDF viewer path (`/pii/<PII>/pdf`).

    This is the PDF-intent trigger: the SD `/pdf` candidate URL passed as the
    harvest url. HTML-intent harvests pass the DOI/landing URL and never match,
    so the existing SD landing-page/author-expansion browser flow is untouched.
    Signed `pdf.sciencedirectassets.com` asset URLs are intentionally excluded;
    the recipe regenerates a fresh signed URL inside its own session.
    """
    try:
        split_url = urlsplit(url)
    except ValueError:
        return False
    host = split_url.netloc.lower()
    if not _SCIENCEDIRECT_PDF_PATH_RE.match(split_url.path):
        return False
    return any(host == sd_host or host.endswith(f".{sd_host}")
               for sd_host in SCIENCEDIRECT_PDF_HOSTS)


_SCIENCEDIRECT_AM_PATH_RE = re.compile(
    r"^/science/article/am/pii/([A-Za-z0-9]+)(?:/pdf)?/?$",
    re.IGNORECASE,
)


def _sciencedirect_am_pii(url):
    """Return the PII for a ScienceDirect accepted-manuscript URL, else None.

    The "View open manuscript" link Parseland extracts from a ScienceDirect
    landing page is `/science/article/am/pii/<PII>` (Elsevier's open accepted
    manuscript for an otherwise-paywalled article). It is a distinct asset from
    the published-version `/pii/<PII>/pdf` viewer: the AM viewer mints a signed
    `pdf.sciencedirectassets.com/.../am.pdf` asset (not `main.pdf`), and it only
    serves that asset to a session that first loaded the article landing page,
    so it needs its own two-page recipe. This is the PDF-intent trigger for it.
    """
    try:
        split_url = urlsplit(url)
    except ValueError:
        return None
    host = split_url.netloc.lower()
    if not any(host == sd_host or host.endswith(f".{sd_host}")
               for sd_host in SCIENCEDIRECT_PDF_HOSTS):
        return None
    match = _SCIENCEDIRECT_AM_PATH_RE.match(split_url.path)
    return match.group(1) if match else None


def _host_matches(url, hosts):
    return any(re.search(f"(^|[./])({re.escape(host)})(/|$)", url) for host in hosts)


def _is_session_only_pdf_url(url):
    """True for a PDF link on a host that has banned the plain fetch since 21 Dec 2026 (SESSION_ONLY_PDF_HOSTS)."""
    if not _looks_like_direct_pdf_url(url):
        return False
    if _host_matches(url, SESSION_ONLY_PDF_HOSTS):
        return True
    try:
        path = urlsplit(url).path
    except ValueError:
        return False
    # JBC's links are rewritten to its full-text page instead (jbc_fulltext_url_from_url)
    return bool(_ELSEVIER_SOCIETY_PDF_PATH_RE.match(path)) and not _host_matches(url, ["jbc.org"])


def _should_use_landing_page_rewrite(url):
    if not _looks_like_direct_pdf_url(url):
        return False
    return _host_matches(url, LANDING_PAGE_REWRITE_HOSTS) or _is_session_only_pdf_url(url)


def _extract_citation_pdf_url(html):
    m = _CITATION_PDF_RE.search(html) or _CITATION_PDF_RE_REV.search(html)
    return m.group(1) if m else None


# oxjob #1712: Zyte's proxy mode with the header Zyte-File-Download: True has no ~10 MB limit (Zyte support, ticket
# 139803, 25 Dec 2026; the header isn't in their docs). In a session the Zyte API answers a bigger file with the same 520
# "Website Ban" as a ban, and that 520 ends the session (422 "Session has expired"), so the header goes on the first
# request for the file. 25 Dec, failed links, header vs API: Oxford 12 of 12 vs 1 of 12, ACS 5 of 6 vs 0 of 6 (nearly all
# files over 10 MB); 117 random links of the landing-page hosts: 50 PDFs vs 38, and 7 bans and timeouts vs 15. Without a
# session it depends on the site: Oxford answered 520 to both tries, Zenodo gives its files (27 Dec, 13 of 14).
ZYTE_PROXY_HOST = "api.zyte.com:8014"

_ZENODO_PDF_RE = re.compile(r"^https?://(www\.)?zenodo\.org/records/\d+/files/[^?#]+\.pdf([?#]|$)", re.IGNORECASE)


def _is_zenodo_pdf_url(url):
    """A PDF in a Zenodo record. The plain fetch's 520 on one over 10 MB took ~50 s, which left no time for ranges."""
    return bool(_ZENODO_PDF_RE.match(url))


# Zyte streams the file: the first byte came in 1-3 s for 14 Zenodo PDFs of 1 to 79 MB (27 Dec). Past this the plain
# fetch, which gets a small PDF in ~2 s, still has time.
ZENODO_FIRST_BYTE_SECONDS = 20


def _zyte_proxy_ca_bundle():
    """The usual roots (for the proxy itself) plus Zyte's CA (it re-signs the site's TLS), in one file for requests.
    Zyte's: https://docs.zyte.com/_static/zyte-ca.crt, valid to May 2035."""
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "zyte-ca.crt")) as f:
        zyte_ca = f.read()
    with tempfile.NamedTemporaryFile("w", prefix="zyte-proxy-ca-", suffix=".pem", delete=False) as bundle:
        bundle.write(certifi.contents() + "\n" + zyte_ca)
    return bundle.name


ZYTE_PROXY_CA_BUNDLE = _zyte_proxy_ca_bundle()


# _download_pdf's status for a file it won't take: over RANGE_MAX_PDF_BYTES, or no room for another big one now. Not 520,
# so a caller can tell it from a ban, which a fresh session may get past. Harvests answer 520 for both.
FILE_REFUSED = 413

_HOP_HEADERS = {"host", "content-length", "transfer-encoding", "connection", "range"}


def _replay_headers(captured):
    """A captured browser request's headers, fit to send with requests: without those that belong to that one
    connection or body, and asking only for encodings that requests can decode here."""
    decodable = {e.strip() for e in requests.utils.default_headers()["Accept-Encoding"].split(",")}
    headers = {}
    for name, value in captured.items():
        if name.startswith(":") or name.lower() in _HOP_HEADERS:
            continue
        if name.lower() == "accept-encoding":
            value = ", ".join(e.strip() for e in value.split(",") if e.split(";")[0].strip().lower() in decodable)
            if not value:
                continue  # requests sends its own
        headers[name] = value
    return headers


def _download_pdf(url, session_id=None, headers=None, first_byte_timeout=None):
    """(status, response) for the PDF at url, of any size up to RANGE_MAX_PDF_BYTES. response is None unless the body is
    a PDF; the status is then Zyte's or the site's, FILE_REFUSED, or None when nothing answered.

    session_id: a Zyte session that has already rendered a page of the site. headers: sent on to the site.

    Proxy mode doesn't say where a redirect ended, so the response carries the URL asked for."""
    name = url.split("?")[0]  # for the logs: a signed link's query is a pass to the file
    started = time()
    reserved, out_of_time = 0, False
    request_headers = {**(headers or {}), "Zyte-File-Download": "True"}
    if session_id:
        request_headers["Zyte-Session-ID"] = session_id

    def on_size(size):
        # The size isn't known up front (chunked), so a big file takes its share of the byte budget as it grows
        nonlocal reserved
        if size <= RANGE_MIN_PDF_BYTES:
            return
        left = time_left()
        if left is not None and left < RANGE_STORE_SECONDS:
            raise DeadlineExceeded(f"no time left to store {name}: {size} bytes in {elapsed(started, 1)} s")
        while reserved < size:  # size is at most RANGE_MAX_PDF_BYTES (max_bytes below)
            step = min(RANGE_CHUNK_BYTES, RANGE_MAX_PDF_BYTES - reserved)
            if not _reserve_range_bytes(step, name):
                raise FileRefused("no room for another big PDF now")
            reserved += step

    try:
        resp, body = get_within_budget(
            url,
            headers=request_headers,
            connect_timeout=ZYTE_TIMEOUT[0],
            read_timeout=ZYTE_TIMEOUT[1],
            verify=ZYTE_PROXY_CA_BUNDLE,
            proxies=dict.fromkeys(("http", "https"), f"https://{zyte_key.current()}:@{ZYTE_PROXY_HOST}"),
            on_size=on_size,
            max_bytes=RANGE_MAX_PDF_BYTES,
            first_byte_timeout=first_byte_timeout,
        )
    except FileRefused as e:
        logger.info(f"Not fetching {name}: {str(e).replace(url, name)}")
        return FILE_REFUSED, None
    except DeadlineExceeded:
        out_of_time = True
    except Exception as e:
        # No error leaves this block, and only its type is logged: its text and its frames, which Sentry copies, can hold
        # the proxy's URL, and so the key
        logger.warning(f"File download of {name} failed: {type(e).__name__}")
        return None, None
    finally:
        _release_range_bytes(reserved)
    if out_of_time:
        raise DeadlineExceeded(f"file download of {name} ran out of time after {elapsed(started, 1)} s")
    if resp.status_code != 200 or not has_pdf_magic(body):
        logger.info(f"File download of {name}: no PDF, {resp.status_code} {resp.headers.get('Zyte-Error-Title', '')}")
        return resp.status_code, None
    logger.info(f"File download of {name}: {len(body)} bytes in {elapsed(started, 1)} s")
    return 200, ResponseObject(
        content=body,
        headers=[{"name": k, "value": v} for k, v in resp.headers.items()],
        status_code=200,
        url=url,
    )


def _fetch_via_landing_page(direct_pdf_url, doi):
    """Two-step Zyte session fetch for Cloudflare-protected publishers.

    1. Browser-fetch https://doi.org/<doi> with a fresh session id, capturing
       the landing-page HTML.
    2. Extract <meta name="citation_pdf_url" content="..."> from that HTML.
    3. Fetch the citation URL with the same session id; Zyte routes both
       calls through the same egress IP and persists cookies, which is what
       the bot protection requires. First as a file download, which has no
       10 MB limit (_download_pdf); an answer that isn't a PDF is
       asked for again through the API, which names the final URL.

    Returns a ResponseObject. The body may be a PDF (`%PDF-` bytes) or HTML
    (the publisher's abstract page when the work is paywalled) — the caller
    decides what to do with each case.
    """
    zyte_api_url = "https://api.zyte.com/v1/extract"
    zyte_api_key = zyte_key.current()
    session_id = str(uuid.uuid4())
    doi_url = f"https://doi.org/{doi}"

    logger.info(f"Landing-page rewrite: session={session_id[:8]} doi={doi}")

    # Step 1: browser-fetch the DOI landing page
    step1_resp = requests.post(
        zyte_api_url, auth=(zyte_api_key, ''),
        json={
            "url": doi_url,
            "browserHtml": True,
            "javascript": True,
            "session": {"id": session_id},
        },
        verify=False,
        timeout=bounded_timeout(ZYTE_TIMEOUT),
    )
    step1 = step1_resp.json()
    if step1.get("status"):
        logger.warning(f"Landing-page step1 failed for {doi}: {step1.get('status')} {step1.get('detail','')[:120]}")
        return ResponseObject(
            content=b'',
            headers=[],
            status_code=step1.get("status") or 500,
            url=doi_url,
        )

    html = step1.get("browserHtml", "")
    landing_url = step1.get("url", doi_url)
    citation_url = _extract_citation_pdf_url(html) or direct_pdf_url
    # Wiley advertises citation_pdf_url=/doi/pdf/<doi>, which yields HTML; only
    # /doi/pdfdirect/<doi> returns bytes. Keep the caller's URL when it is already
    # the pdfdirect form so the meta tag cannot downgrade it.
    if "/doi/pdfdirect/" in direct_pdf_url and "/doi/pdf/" in citation_url:
        citation_url = direct_pdf_url
    elif "/doi/pdf/" in citation_url and _host_matches(citation_url, PDFDIRECT_UPGRADE_HOSTS):
        # The caller's URL is not already pdfdirect (e.g. n.neurology.org/content/*.full.pdf),
        # so the downgrade guard above cannot fire; rewrite the advertised URL instead.
        citation_url = citation_url.replace("/doi/pdf/", "/doi/pdfdirect/", 1)
    logger.info(f"Landing-page rewrite: landing={landing_url} citation_pdf_url={citation_url}")

    # Step 2: the PDF with the same session, as a file download
    status, pdf = _download_pdf(citation_url, session_id)
    if pdf is not None:
        return pdf
    if status in (520, FILE_REFUSED):  # a ban ended the session (the API could only answer 422); a refusal is final
        return ResponseObject(content=b'', headers=[], status_code=520, url=citation_url)

    # Not a PDF (a closed article's page, an error page) or no answer: the API's plain fetch
    step2_resp = requests.post(
        zyte_api_url, auth=(zyte_api_key, ''),
        json={
            "url": citation_url,
            "httpResponseBody": True,
            "httpResponseHeaders": True,
            "session": {"id": session_id},
        },
        verify=False,
        timeout=bounded_timeout(ZYTE_TIMEOUT),
    )
    step2 = step2_resp.json()
    if step2.get("status"):
        logger.warning(f"Landing-page step2 failed for {citation_url}: {step2.get('status')} {step2.get('detail','')[:120]}")
        return ResponseObject(
            content=b'',
            headers=[],
            status_code=step2.get("status") or 500,
            url=citation_url,
        )

    body = b64decode(step2.get("httpResponseBody", "")) if step2.get("httpResponseBody") else b''
    is_pdf = has_pdf_magic(body)
    content = body if is_pdf else body.decode('utf-8', 'ignore')
    final_url = step2.get("url", citation_url)

    # Elsevier's journal sites may answer a PDF link with an empty PDF viewer; the article page from step 1 says more
    # (http_get's own swap for these viewers asks for the full-text page again). A home page is never the article.
    if (not is_pdf and html and elsevier_journal_fulltext_url_from_pdf_viewer(final_url)
            and page_class.is_pdf_viewer(content) and urlsplit(landing_url).path not in ('', '/')):
        logger.info(f"Landing-page rewrite: PDF viewer at {final_url}, keeping the article page {landing_url}")
        return ResponseObject(
            content=html,
            headers=[{"name": "Content-Type", "value": "text/html"}],
            status_code=200,
            url=landing_url,
        )

    return ResponseObject(
        content=content,
        headers=step2.get("httpResponseHeaders", []),
        status_code=step2.get("statusCode") or 200,
        url=final_url,
    )


# Markers on a ScienceDirect PDF-viewer page that mean the article is not
# entitled (paywalled). When step 1 captures no main.pdf request AND the page
# shows one of these, treat it as a clean no-public-PDF signal, not an error.
_SCIENCEDIRECT_PAYWALL_MARKERS = (
    "purchase pdf",
    "get access",
    "sign in",
)


def is_sciencedirect_pdf_recipe_url(url):
    """True when http_get answers this URL with one of the two ScienceDirect PDF recipes below (2-4 Zyte calls)."""
    return _is_sciencedirect_pdf_url(url) or _sciencedirect_am_pii(url) is not None


def needs_longer_budget(url, doi=None):
    """True when http_get answers this URL with a recipe that often takes over 55 s (deadline.SCIENCEDIRECT_PDF_BUDGET_SECONDS)."""
    return is_sciencedirect_pdf_recipe_url(url) or bool(doi and (
        _is_session_only_pdf_url(url)
        # Oxford's sessions took 22-83 s on 25 Dec 2026, and over a third of its fetches ran out of the usual 55 s
        or (_looks_like_direct_pdf_url(url) and _host_matches(url, ["academic.oup.com"]))))


def _elsevier_doi_url(doi):
    """https://doi.org/<doi> for an Elsevier (10.1016) DOI, else None."""
    bare = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:)", "", (doi or "").strip(), flags=re.IGNORECASE)
    return f"https://doi.org/{bare}" if bare.lower().startswith("10.1016/") else None


def _fetch_sciencedirect_pdf(url, connect_timeout=10, read_timeout=60, doi=None):
    """Fetch a ScienceDirect `/pii/<PII>/pdf` viewer URL as real PDF bytes.

    ScienceDirect mints a signed `pdf.sciencedirectassets.com/.../main.pdf`
    asset URL bound to the egress IP + browser fingerprint that requested it, so
    a plain httpResponseBody fetch returns a 536-byte HTML stub. This recovers
    the PDF with a two-step, single-Zyte-session flow:

      1. browserHtml render of the viewer URL with a fresh session id;
         networkCapture intercepts the browser's `main.pdf` request (its URL and
         request headers). The captured response body is the stub -- ignored.
      2. file download (_download_pdf: no 10 MB limit) of the captured signed
         URL, replaying the captured request headers, in the SAME session so
         the egress IP and fingerprint match. This returns `%PDF-` bytes;
         without those headers it was the security page 5 times of 6 (27 Dec).
         12 failed links, mostly 10-24 MB: 9 PDFs, 1 with the API's plain fetch.

    With an Elsevier DOI the session first renders https://doi.org/<doi>, the way a reader arrives. Since 21 Dec 2026
    pdf.sciencedirectassets.com puts a "Security verification" page before the file, and a fresh session that opens the
    viewer directly spends 70-100 s on it. 23 Dec, the same 40 open articles at the same time: 18 PDFs this way in a 90 s
    budget, 2 straight to the viewer in 55 s (oxjob #1712). When the replay gets that page instead of the file (a 200 with
    HTML), the viewer is asked once more in the same session; a 520 ends the session, so that starts over.

    Behaves as an entitlement gate: an entitled (OA / open-archive) article
    fires the main.pdf request and yields bytes; a paywalled article never fires
    it, so step 1 returns the article HTML (a clean no-public-PDF signal).

    Failure contract (so harvest stores correctly and never stores the stub):
      - success: ResponseObject(<%PDF- bytes>, status 200)
      - paywalled / no capture: ResponseObject(<viewer HTML str>, status 200)
        -> stored as HTML, not PDF
      - all attempts transient (520 / non-PDF replay): ResponseObject(b"",
        status 520). 520 (not 500/502/503) so the outer tenacity retry does not
        re-enter http_get with attempt_n set and fall through to the stub path.
    """
    zyte_api_url = "https://api.zyte.com/v1/extract"
    zyte_api_key = zyte_key.current()
    read_timeout = max(read_timeout, 100)  # one render can take over 60 s; the harvest's own budget still cuts it
    last_status = 520
    landing_url = _elsevier_doi_url(doi)

    for attempt in range(3):
        session_id = str(uuid.uuid4())
        logger.info(f"ScienceDirect PDF fetch attempt {attempt + 1} session={session_id[:8]}: {url}")

        if landing_url:
            landing_params = {"url": landing_url, "browserHtml": True, "javascript": True, "session": {"id": session_id}}
            try:
                landing = requests.post(
                    zyte_api_url, auth=(zyte_api_key, ''), json=landing_params,
                    verify=False, timeout=bounded_timeout((connect_timeout, read_timeout)),
                ).json()
            except requests.exceptions.RequestException as exc:
                logger.warning(f"ScienceDirect PDF landing step failed: {exc}")
                continue
            if landing.get("status"):
                last_status = landing.get("status") or 520
                logger.warning(f"ScienceDirect PDF landing step provider status {last_status}")
                continue

        for viewer_try in range(2 if landing_url else 1):
            step1_params = {
                "url": url,
                "browserHtml": True,
                "actions": [{
                    "action": "waitForResponse",
                    "urlMatchingOptions": "contains",
                    "timeout": 15,
                    "onError": "return",
                    "urlPattern": "main.pdf",
                }],
                "networkCapture": [{
                    "filterType": "url",
                    "httpResponseBody": True,
                    "matchType": "contains",
                    "value": "main.pdf",
                }],
                "session": {"id": session_id},
            }
            try:
                step1_resp = requests.post(
                    zyte_api_url, auth=(zyte_api_key, ''), json=step1_params,
                    verify=False, timeout=bounded_timeout((connect_timeout, read_timeout)),
                )
            except requests.exceptions.RequestException as exc:
                logger.warning(f"ScienceDirect PDF step1 failed: {exc}")
                break
            step1 = step1_resp.json()
            if step1.get("status"):
                last_status = step1.get("status") or 520
                logger.warning(f"ScienceDirect PDF step1 provider status {last_status}")
                break

            captures = [c for c in (step1.get("networkCapture") or [])
                        if "main.pdf" in (c.get("url") or "")]
            if not captures:
                html = step1.get("browserHtml", "") or ""
                if any(marker in html.lower() for marker in _SCIENCEDIRECT_PAYWALL_MARKERS):
                    logger.info(f"ScienceDirect no main.pdf capture + paywall markers; treating as no public PDF: {url}")
                    return ResponseObject(
                        content=html,
                        headers=[{"name": "Content-Type", "value": "text/html"}],
                        status_code=200,
                        url=step1.get("url", url),
                    )
                logger.info("ScienceDirect no main.pdf capture (transient); retrying")
                continue

            # the last capture: behind the security check the first is a redirect to it
            capture = captures[-1]
            signed_url = capture.get("url") or ""
            req_headers = (capture.get("request") or {}).get("headers") or {}
            status, pdf = _download_pdf(signed_url, session_id, _replay_headers(req_headers))
            if pdf is not None:
                logger.info(f"ScienceDirect PDF recovered ({len(pdf.content)} bytes): {url}")
                return pdf
            if status == FILE_REFUSED:  # a fresh session would find the same file
                return ResponseObject(content=b"", headers=[], status_code=520, url=url)
            if status != 200:  # a ban or no answer: start over in a fresh session
                last_status = 520
                break
            logger.info(f"ScienceDirect step2 returned no PDF (viewer try {viewer_try + 1}); retrying")

    return ResponseObject(content=b"", headers=[], status_code=last_status or 520, url=url)


def _fetch_sciencedirect_am_pdf(pii, connect_timeout=10, read_timeout=60, doi=None):
    """Fetch a ScienceDirect accepted-manuscript (`/am/pii/<PII>`) as PDF bytes.

    The open accepted manuscript is gated differently from the published-version
    viewer handled by _fetch_sciencedirect_pdf: navigating straight to the AM
    viewer trips a Cloudflare "Page not found" challenge, and the AM viewer mints
    a signed `pdf.sciencedirectassets.com/.../am.pdf` asset (not `main.pdf`) that
    is only served to a session that already loaded the article landing page.
    This recovers it with a three-page, single-Zyte-session flow:

      1. browserHtml render of the landing page, through https://doi.org/<doi> when it is an Elsevier DOI (faster
         since 21 Dec 2026, see _fetch_sciencedirect_pdf), else `/abs/pii/<PII>` (clears the
         Cloudflare challenge, sets the session cookies). The `a[href*="/am/pii/"]`
         wait doubles as the entitlement gate: no such link -> no open manuscript.
      2. browserHtml render of the `/am/pii/<PII>` viewer in the SAME session;
         networkCapture intercepts the browser's signed `am.pdf` request (its URL
         and request headers). The captured response body is the stub -- ignored.
      3. httpResponseBody fetch of the captured signed URL, replaying the captured
         request headers in the SAME session so egress IP + fingerprint match.
         This returns `%PDF-` bytes.

    Failure contract mirrors _fetch_sciencedirect_pdf so harvest stores correctly
    and never stores the stub or challenge page:
      - success: ResponseObject(<%PDF- bytes>, status 200)
      - no open manuscript (no AM link / no capture): ResponseObject(<landing
        HTML str>, status 200) -> stored as HTML, a clean no-public-PDF signal
      - all attempts transient: ResponseObject(b"", status 520) so the outer
        tenacity retry does not re-enter and fall through to the stub path.
    """
    zyte_api_url = "https://api.zyte.com/v1/extract"
    zyte_api_key = zyte_key.current()
    read_timeout = max(read_timeout, 100)  # as in _fetch_sciencedirect_pdf
    landing_url = f"https://www.sciencedirect.com/science/article/abs/pii/{pii}"
    am_url = f"https://www.sciencedirect.com/science/article/am/pii/{pii}"
    last_status = 520
    landing_html = ""

    for attempt in range(3):
        session_id = str(uuid.uuid4())
        logger.info(f"ScienceDirect AM PDF fetch attempt {attempt + 1} session={session_id[:8]} pii={pii}")

        # Step 1: landing page — clears Cloudflare, seeds the session, and the
        # AM-link wait is the entitlement gate.
        step1_params = {
            "url": _elsevier_doi_url(doi) or landing_url,
            "browserHtml": True,
            "actions": [{
                "action": "waitForSelector",
                "selector": {"type": "css", "value": 'a[href*="/am/pii/"]'},
                "timeout": 15,
                "onError": "return",
            }],
            "session": {"id": session_id},
        }
        try:
            step1_resp = requests.post(
                zyte_api_url, auth=(zyte_api_key, ''), json=step1_params,
                verify=False, timeout=bounded_timeout((connect_timeout, read_timeout)),
            )
        except requests.exceptions.RequestException as exc:
            logger.warning(f"ScienceDirect AM step1 failed: {exc}")
            continue
        step1 = step1_resp.json()
        if step1.get("status"):
            last_status = step1.get("status") or 520
            logger.warning(f"ScienceDirect AM step1 provider status {last_status}")
            continue
        html = step1.get("browserHtml", "") or ""
        if 'href="' not in html or "/am/pii/" not in html:
            # No open-manuscript link: article has no public accepted manuscript.
            landing_html = html or landing_html
            logger.info(f"ScienceDirect AM: no manuscript link for pii={pii}; treating as no public PDF")
            continue
        landing_html = html

        # Step 2: AM viewer in the SAME session; capture the signed am.pdf request.
        step2_params = {
            "url": am_url,
            "browserHtml": True,
            "actions": [{
                "action": "waitForResponse",
                "urlMatchingOptions": "contains",
                "timeout": 15,
                "onError": "return",
                "urlPattern": "am.pdf",
            }],
            "networkCapture": [{
                "filterType": "url",
                "httpResponseBody": True,
                "matchType": "contains",
                "value": "am.pdf",
            }],
            "session": {"id": session_id},
        }
        try:
            step2_resp = requests.post(
                zyte_api_url, auth=(zyte_api_key, ''), json=step2_params,
                verify=False, timeout=bounded_timeout((connect_timeout, read_timeout)),
            )
        except requests.exceptions.RequestException as exc:
            logger.warning(f"ScienceDirect AM step2 failed: {exc}")
            continue
        step2 = step2_resp.json()
        if step2.get("status"):
            last_status = step2.get("status") or 520
            logger.warning(f"ScienceDirect AM step2 provider status {last_status}")
            continue

        captures = [c for c in (step2.get("networkCapture") or [])
                    if "am.pdf" in (c.get("url") or "")]
        if not captures:
            logger.info("ScienceDirect AM: no am.pdf capture (transient); retrying with fresh session")
            continue

        capture = captures[0]
        signed_url = capture.get("url") or ""
        req_headers = (capture.get("request") or {}).get("headers") or {}
        custom_headers = [{"name": name, "value": value}
                          for name, value in req_headers.items()]

        # Step 3: replay the signed asset URL with the captured headers, same session.
        step3_params = {
            "url": signed_url,
            "httpResponseBody": True,
            "httpResponseHeaders": True,
            "customHttpRequestHeaders": custom_headers,
            "session": {"id": session_id},
        }
        try:
            step3_resp = requests.post(
                zyte_api_url, auth=(zyte_api_key, ''), json=step3_params,
                verify=False, timeout=bounded_timeout((connect_timeout, read_timeout)),
            )
        except requests.exceptions.RequestException as exc:
            logger.warning(f"ScienceDirect AM step3 failed: {exc}")
            continue
        step3 = step3_resp.json()
        if step3.get("status"):
            last_status = step3.get("status") or 520
            logger.warning(f"ScienceDirect AM step3 provider status {last_status}")
            continue

        body = b64decode(step3.get("httpResponseBody", "")) if step3.get("httpResponseBody") else b""
        if body[:5] == b"%PDF-":
            logger.info(f"ScienceDirect AM PDF recovered ({len(body)} bytes): pii={pii}")
            return ResponseObject(
                content=body,
                headers=step3.get("httpResponseHeaders", []),
                status_code=200,
                url=step3.get("url", signed_url),
            )
        logger.info("ScienceDirect AM step3 returned non-PDF (transient); retrying with fresh session")

    if landing_html:
        # Entitlement gate never yielded a manuscript: store the landing HTML so
        # the article is recorded as HTML (a clean no-public-PDF signal).
        return ResponseObject(
            content=landing_html,
            headers=[{"name": "Content-Type", "value": "text/html"}],
            status_code=200,
            url=landing_url,
        )
    return ResponseObject(content=b"", headers=[], status_code=last_status or 520, url=am_url)


SSRN_HOSTS = ("papers.ssrn.com", "ssrn.com")
_SSRN_PAYWALL_MARKERS = ("sign in", "purchase", "removed", "cannot be found", "not available")


def _ssrn_abstract_id(url, doi):
    """Return the numeric SSRN abstract id, or None.

    Sources, in order: the DOI (`10.2139/ssrn.<id>`), then an SSRN URL's
    `abstractid=`/`abstract_id=` query param. This is the PDF-intent trigger:
    it fires for an SSRN DOI whether the harvest url is the doi.org URL, a
    `Delivery.cfm` candidate, or a `papers.cfm` page.
    """
    if doi:
        m = re.search(r"ssrn\.(\d+)", doi, re.IGNORECASE)
        if m:
            return m.group(1)
    try:
        split_url = urlsplit(url or "")
    except ValueError:
        return None
    host = split_url.netloc.lower()
    if not any(host == h or host.endswith(f".{h}") for h in SSRN_HOSTS):
        return None
    params = parse_qs(split_url.query)
    for key in ("abstractid", "abstract_id"):
        for k, v in params.items():
            if k.lower() == key and v and v[0].isdigit():
                return v[0]
    return None


def _fetch_ssrn_pdf(abstract_id, connect_timeout=10, read_timeout=60):
    """Fetch an SSRN paper's PDF via the Zyte-support click + session-replay recipe.

    SSRN gates the download behind Cloudflare and a JS click; a plain fetch of
    the Delivery.cfm URL returns the ~60KB challenge HTML. This recovers the PDF
    with a two-step, single-Zyte-session flow: browserHtml render of the abstract
    page, click the download button (xpath keyed on data-abstract-id), and
    networkCapture the resulting `.pdf` request; then replay that captured signed
    URL with `httpResponseBody` and the captured headers in the SAME session.

    Entitlement gate: the .pdf request only fires when SSRN actually serves the
    download, so a removed/withdrawn paper yields no capture and its HTML is
    returned (a clean no-public-PDF signal), never a stub. Failure contract
    mirrors _fetch_sciencedirect_pdf (520 on exhaustion so the outer tenacity
    retry cannot re-enter and store the challenge HTML).
    """
    zyte_api_url = "https://api.zyte.com/v1/extract"
    zyte_api_key = zyte_key.current()
    abstract_url = f"https://papers.ssrn.com/sol3/papers.cfm?abstract_id={abstract_id}"
    last_status = 520

    for attempt in range(3):
        session_id = str(uuid.uuid4())
        logger.info(f"SSRN PDF fetch attempt {attempt + 1} session={session_id[:8]} abstract_id={abstract_id}")

        step1_params = {
            "url": abstract_url,
            "browserHtml": True,
            "actions": [
                {"action": "click",
                 "selector": {"type": "xpath", "state": "visible",
                              "value": f'//a[@class="button-link primary "][@data-abstract-id="{abstract_id}"]'},
                 "delay": 0, "button": "left", "onError": "return"},
                {"action": "waitForResponse", "urlMatchingOptions": "contains",
                 "timeout": 15, "onError": "return", "urlPattern": ".pdf"},
            ],
            "networkCapture": [{
                "filterType": "url", "httpResponseBody": True,
                "matchType": "contains", "value": ".pdf",
            }],
            "session": {"id": session_id},
        }
        try:
            step1_resp = requests.post(
                zyte_api_url, auth=(zyte_api_key, ''), json=step1_params,
                verify=False, timeout=bounded_timeout((connect_timeout, read_timeout)),
            )
        except requests.exceptions.RequestException as exc:
            logger.warning(f"SSRN PDF step1 failed: {exc}")
            continue
        step1 = step1_resp.json()
        if step1.get("status"):
            last_status = step1.get("status") or 520
            logger.warning(f"SSRN PDF step1 provider status {last_status}")
            continue

        captures = [c for c in (step1.get("networkCapture") or [])
                    if ".pdf" in (c.get("url") or "").lower()]
        if not captures:
            html = step1.get("browserHtml", "") or ""
            if any(marker in html.lower() for marker in _SSRN_PAYWALL_MARKERS):
                logger.info(f"SSRN no .pdf capture + no-download markers; treating as no public PDF: {abstract_id}")
                return ResponseObject(
                    content=html,
                    headers=[{"name": "Content-Type", "value": "text/html"}],
                    status_code=200,
                    url=abstract_url,
                )
            logger.info("SSRN no .pdf capture (transient); retrying with fresh session")
            continue

        # The real PDF is served from download.ssrn.com; the papers.ssrn.com
        # ".../<hash>-<CODE>.pdf" capture is a preview (MECA) variant. Replay the
        # download.ssrn.com capture(s) first, then any other .pdf capture, and
        # take the first replay that returns real %PDF- bytes.
        captures.sort(key=lambda c: 0 if "download.ssrn.com" in (c.get("url") or "").lower() else 1)
        for capture in captures:
            signed_url = capture.get("url") or ""
            req_headers = (capture.get("request") or {}).get("headers") or {}
            custom_headers = [{"name": name, "value": value}
                              for name, value in req_headers.items()]
            step2_params = {
                "url": signed_url,
                "httpResponseBody": True,
                "httpResponseHeaders": True,
                "customHttpRequestHeaders": custom_headers,
                "session": {"id": session_id},
            }
            try:
                step2_resp = requests.post(
                    zyte_api_url, auth=(zyte_api_key, ''), json=step2_params,
                    verify=False, timeout=bounded_timeout((connect_timeout, read_timeout)),
                )
            except requests.exceptions.RequestException as exc:
                logger.warning(f"SSRN PDF step2 failed: {exc}")
                continue
            step2 = step2_resp.json()
            if step2.get("status"):
                last_status = step2.get("status") or 520
                logger.warning(f"SSRN PDF step2 provider status {last_status}")
                continue
            body = b64decode(step2.get("httpResponseBody", "")) if step2.get("httpResponseBody") else b""
            if body[:5] == b"%PDF-":
                logger.info(f"SSRN PDF recovered ({len(body)} bytes) from {urlsplit(signed_url).netloc}: abstract_id={abstract_id}")
                return ResponseObject(
                    content=body,
                    headers=step2.get("httpResponseHeaders", []),
                    status_code=200,
                    url=step2.get("url", signed_url),
                )
        logger.info("SSRN step2 replays returned no PDF (transient); retrying with fresh session")

    return ResponseObject(content=b"", headers=[], status_code=last_status or 520, url=abstract_url)


def _wiley_pdfdirect_strategy_params(url):
    base = {
        "url": url,
        "httpResponseBody": True,
        "httpResponseHeaders": True,
    }
    return [
        ("default_body", base),
        ("accept_pdf", base | {
            "customHttpRequestHeaders": [
                {"name": "Accept", "value": "application/pdf,*/*"},
            ],
        }),
        ("google_referer", base | {
            "customHttpRequestHeaders": [
                {"name": "Accept", "value": "application/pdf,*/*"},
                {"name": "Referer", "value": "https://www.google.com/"},
            ],
        }),
    ]


def _response_from_zyte_body(data, fallback_url):
    status_code = data.get("statusCode") or data.get("status") or 500
    body = b64decode(data.get("httpResponseBody", "")) if data.get("httpResponseBody") else b""
    return ResponseObject(
        content=body,
        headers=data.get("httpResponseHeaders", []),
        status_code=status_code,
        url=data.get("url", fallback_url),
    )


def _fetch_wiley_pdfdirect(url):
    """Fetch Wiley PDF-direct URLs as PDF bytes, not browser HTML.

    The PDF Phase 2 residual probe recovered Wiley rows with plain Zyte
    httpResponseBody strategies. Browser HTML returns article shells or JS,
    which must not be treated as a PDF response.
    """
    zyte_api_url = "https://api.zyte.com/v1/extract"
    zyte_api_key = zyte_key.current()
    last_response = ResponseObject(content=b"", headers=[], status_code=520, url=url)

    for strategy_name, params in _wiley_pdfdirect_strategy_params(url):
        logger.info(f"Wiley PDF-direct fetch using {strategy_name}: {url}")
        response = requests.post(zyte_api_url, auth=(zyte_api_key, ''), json=params, verify=False, timeout=bounded_timeout(ZYTE_TIMEOUT))
        data = response.json()
        current = _response_from_zyte_body(data, url)
        last_response = current
        if isinstance(current.content, bytes) and current.content[:5] == b"%PDF-":
            return current

    return last_response


# Any Wiley Online Library journal subdomain (alz-journals, wires, nph, agupubs,
# ...). The DOI route redirects to the owning journal's subdomain, so a route
# keyed on the two bare hosts in WILEY_PDFDIRECT_HOSTS misses most of the corpus.
_WILEY_OLIBRARY_HOST_RE = re.compile(r'(^|\.)onlinelibrary\.wiley\.com$', re.IGNORECASE)

# /doi/pdfdirect/<doi>, /doi/pdf/<doi>, /doi/epdf/<doi>, /doi/<doi>, ...
_WILEY_DOI_PATH_RE = re.compile(
    r'^/doi/(?:pdfdirect/|pdfx/|pdf/|epdf/|full/|abs/)?(10\.\d{4,9}/\S+)$',
    re.IGNORECASE,
)

# Runs inside the rendered article page, which has already cleared the bot check.
# The PDF URL is passed RELATIVE so it resolves against the journal subdomain the
# DOI redirected to; an absolute onlinelibrary.wiley.com URL is cross-origin from
# (e.g.) nph.onlinelibrary.wiley.com and dies as "TypeError: Failed to fetch".
# Bail before reading the body unless the response is really a PDF, so a 2MB
# challenge page is never base64'd back to us.
_WILEY_EXFIL_JS = """(async () => {
  var d = document.createElement('div'); d.id = '__pdfout';
  (document.body || document.documentElement).appendChild(d);
  try {
    var r = await fetch(%s, {credentials: 'include'});
    d.setAttribute('data-status', r.status);
    var ct = r.headers.get('content-type') || '';
    d.setAttribute('data-ct', ct);
    if (!r.ok || ct.indexOf('pdf') === -1) return;
    var b = await r.arrayBuffer();
    var u = new Uint8Array(b), s = '', CH = 8192;
    for (var i = 0; i < u.length; i += CH) s += String.fromCharCode.apply(null, u.subarray(i, i + CH));
    d.textContent = btoa(s);
  } catch (e) { d.setAttribute('data-err', String(e)); }
})()"""

_WILEY_EXFIL_DIV_RE = re.compile(r'<div id="__pdfout"([^>]*)>([A-Za-z0-9+/=]*)</div>')

# The stored-bytes probe (evidence report461-wiley-publictrue-corrupt-probe5)
# found 4/4 sampled Wiley payloads that carried %PDF- and %%EOF yet failed xref
# parsing, plus a 174-byte viewer shell that passes any status/non-empty check.
# Require header AND trailer AND a floor that no real article PDF falls under.
_WILEY_MIN_PDF_BYTES = 20_000

# Statuses that mean "no PDF at this DOI" rather than "try again". 403 is
# deliberately absent -- see the retry note in _fetch_wiley_browser_pdf.
_WILEY_TERMINAL_STATUSES = {404, 410}

# The article page's own access label (oxjob #1291). It reads the same from a subscriber's address and a plain one, so
# TaxiCab can keep a copy Wiley stamped with a subscriber's name when the article is free anyway.
WILEY_ACCESS_HEADER = "X-Taxicab-Wiley-Access"
_WILEY_ACCESS_RE = re.compile(r'class="doi-access">([^<]+)<')
_WILEY_FREE_ACCESS_RE = re.compile(r"free access|open access|free to read", re.I)


def _wiley_page_access(html):
    """The article page's access label ("" when it has none), or None when this isn't an article page."""
    if 'name="citation_doi"' not in html:
        return None
    label = _WILEY_ACCESS_RE.search(html)
    return label.group(1).strip() if label else ""


def _wiley_access_headers(access):
    return [] if access is None else [{"name": WILEY_ACCESS_HEADER, "value": access}]


def _is_complete_pdf(content):
    """Header AND trailer AND a floor no real article PDF falls under."""
    return (
        isinstance(content, bytes)
        and content[:5] == b"%PDF-"
        and len(content) >= _WILEY_MIN_PDF_BYTES
        and b"%%EOF" in content[-2048:]
    )


def _wiley_backoff(attempt, attempts):
    """Wiley rate-limits per egress IP; give the window time to roll over."""
    if attempt < attempts:
        sleep(2 ** attempt)


def _wiley_doi_from_url(url):
    """Return (article_url, relative_pdf_path) for a Wiley URL, or (None, None)."""
    try:
        split_url = urlsplit(url)
    except ValueError:
        return None, None
    if not _WILEY_OLIBRARY_HOST_RE.search(split_url.netloc or ''):
        return None, None
    match = _WILEY_DOI_PATH_RE.match(split_url.path or '')
    if not match:
        return None, None
    doi = match.group(1)
    scheme = split_url.scheme or 'https'
    return f"{scheme}://{split_url.netloc}/doi/{doi}", f"/doi/pdfdirect/{doi}"


def _is_wiley_browser_pdf_url(url):
    return _wiley_doi_from_url(url)[0] is not None


def _fetch_wiley_browser_pdf(url, attempts=3, timeout=180):
    """Fetch a Wiley PDF as bytes by exfiltrating it from the rendered article page.

    Wiley's bot protection binds the PDF to the browser session that loaded the
    article: every out-of-band fetch of /doi/pdfdirect/<doi> -- plain body, custom
    Accept, Google referer, even a shared-Zyte-session replay -- gets a 403 shell
    or Zyte 520. The pattern that works (advised by Zyte on ticket 4267740) keeps
    the request inside the page: browser-render the article, then `fetch()` the
    PDF from that document with `credentials: 'include'` and hand the bytes back
    through the DOM as base64.

    Failure contract, matching the other provider routes:
      - real PDF                -> ResponseObject(<%PDF- bytes>, status 200)
      - no PDF at this DOI (404/410) -> ResponseObject(b"", that status), no retry
      - everything else (403 rate limit, Zyte 5xx, render failure, incomplete
        payload) -> retried up to `attempts`, then ResponseObject(b"", last
        status seen) so the caller retries rather than storing junk.
    """
    article_url, pdf_path = _wiley_doi_from_url(url)
    if not article_url:
        return ResponseObject(content=b"", headers=[], status_code=520, url=url)

    zyte_api_url = "https://api.zyte.com/v1/extract"
    zyte_api_key = zyte_key.current()
    payload = {
        "url": article_url,
        "browserHtml": True,
        "actions": [{
            "action": "evaluate",
            "onError": "continue",
            "source": _WILEY_EXFIL_JS % json.dumps(pdf_path),
        }],
    }

    last_status = 520
    access = None
    for attempt in range(1, attempts + 1):
        logger.info(f"Wiley browser-exfil fetch attempt {attempt}/{attempts}: {article_url}")
        try:
            response = requests.post(
                zyte_api_url, auth=(zyte_api_key, ''), json=payload,
                verify=False, timeout=bounded_timeout(timeout),
            )
        except requests.exceptions.RequestException as exc:
            logger.warning(f"Wiley browser-exfil request failed for {article_url}: {exc}")
            _wiley_backoff(attempt, attempts)
            continue

        if response.status_code != 200:
            logger.warning(f"Wiley browser-exfil got Zyte {response.status_code} for {article_url}")
            _wiley_backoff(attempt, attempts)
            continue

        html = response.json().get("browserHtml", "") or ""
        access = _wiley_page_access(html) if access is None else access
        match = _WILEY_EXFIL_DIV_RE.search(html)
        if not match:
            logger.warning(f"Wiley browser-exfil div missing (render failed): {article_url}")
            _wiley_backoff(attempt, attempts)
            continue

        attrs, encoded = match.group(1), match.group(2)
        if not encoded:
            # The JS ran but got no PDF. Only "this DOI has no PDF here" is
            # terminal. In particular 403 is NOT an entitlement signal on Wiley:
            # it is per-IP rate limiting, and the same DOIs that 403 under
            # concurrency return full PDFs on a retry -- so it must be retried,
            # or open articles get recorded as paywalled.
            status_match = re.search(r'data-status="(\d+)"', attrs)
            status_code = int(status_match.group(1)) if status_match else 0
            if status_code in _WILEY_TERMINAL_STATUSES:
                logger.info(f"Wiley browser-exfil no PDF ({attrs.strip()}): {article_url}")
                return ResponseObject(content=b"", headers=_wiley_access_headers(access),
                                      status_code=status_code, url=url)
            last_status = status_code or last_status
            logger.warning(f"Wiley browser-exfil no PDF, retrying ({attrs.strip()}): {article_url}")
            _wiley_backoff(attempt, attempts)
            continue

        content = b64decode(encoded)
        if not _is_complete_pdf(content):
            logger.warning(
                f"Wiley browser-exfil payload is not a complete PDF "
                f"({len(content)} bytes): {article_url}"
            )
            _wiley_backoff(attempt, attempts)
            continue

        logger.info(f"Wiley browser-exfil recovered {len(content)} PDF bytes: {article_url}")
        return ResponseObject(content=content, headers=_wiley_access_headers(access), status_code=200, url=url)

    return ResponseObject(content=b"", headers=_wiley_access_headers(access), status_code=last_status, url=url)


def _fetch_wiley_pdf(url):
    """Wiley PDF route: in-page browser exfil, falling back to body strategies.

    The exfil is the strong path (see _fetch_wiley_browser_pdf). The older
    httpResponseBody strategies stay behind it so any row they were already
    recovering keeps working; a terminal status (no PDF at this DOI) skips the
    fallback, since there is nothing there for it to find either.
    """
    response = _fetch_wiley_browser_pdf(url)
    access = response.headers.get(WILEY_ACCESS_HEADER)
    if isinstance(response.content, bytes) and response.content[:5] == b"%PDF-":
        return _unless_subscriber_copy_of_closed_article(response, access, url)
    if response.status_code in _WILEY_TERMINAL_STATUSES:
        return response

    logger.info(f"Wiley browser-exfil yielded no PDF; trying body strategies: {url}")
    fallback = _fetch_wiley_pdfdirect(_wiley_pdfdirect_url(url))
    if _is_complete_pdf(fallback.content):
        return _unless_subscriber_copy_of_closed_article(fallback, access, url)
    return response


def _unless_subscriber_copy_of_closed_article(response, access, url):
    """No file when Wiley stamped the PDF with an account some Zyte exits map to and the article page TaxiCab rendered
    shows no free label: that copy came through a subscriber's licence (oxjob #1291). Everything else is kept, including
    a stamped copy of a free article and any copy when no article page was seen."""
    if access is None or _WILEY_FREE_ACCESS_RE.search(access) or not is_zyte_wiley_account_pdf(response.content):
        return response
    logger.warning(f"Wiley served a closed article's PDF under a subscriber's licence; not keeping it: {url}")
    return ResponseObject(content=b"", headers=[], status_code=520, url=url)


def _wiley_pdfdirect_url(url):
    """Normalise any Wiley article/PDF URL to its /doi/pdfdirect/ form."""
    article_url, pdf_path = _wiley_doi_from_url(url)
    if not article_url:
        return url
    split_url = urlsplit(article_url)
    return f"{split_url.scheme}://{split_url.netloc}{pdf_path}"


def _fetch_iop_article_pdf(url, connect_timeout=5, read_timeout=60):
    """Fetch IOP article PDF URLs as PDF bytes with narrow fallback headers.

    Only from data-center addresses (oxjob #1290): some of Zyte's default addresses are a subscriber's at IOP, which then
    serves the PDFs of articles it sells, and we called those free to read. Data-center addresses get what any reader
    gets: the PDF when it is free, else the article page with its offer.
    """
    zyte_api_url = "https://api.zyte.com/v1/extract"
    zyte_api_key = zyte_key.current()
    last_response = ResponseObject(content=b"", headers=[], status_code=520, url=url)

    for strategy_name, params in _wiley_pdfdirect_strategy_params(url):
        params = params | {"ipType": "datacenter"}
        logger.info(f"IOP article-PDF fetch using {strategy_name}: {url}")
        try:
            response = requests.post(
                zyte_api_url,
                auth=(zyte_api_key, ''),
                json=params,
                verify=False,
                timeout=bounded_timeout((connect_timeout, read_timeout)),
            )
        except requests.exceptions.RequestException as exc:
            logger.warning(f"IOP article-PDF fetch failed using {strategy_name}: {exc}")
            continue
        data = response.json()
        current = _response_from_zyte_body(data, url)
        last_response = current
        if isinstance(current.content, bytes) and current.content[:5] == b"%PDF-":
            return current

    return last_response


def _fetch_acm_pdf(url, connect_timeout=5, read_timeout=60):
    """Fetch ACM /doi/pdf/ URLs as PDF bytes with narrow fallback headers."""
    zyte_api_url = "https://api.zyte.com/v1/extract"
    zyte_api_key = zyte_key.current()
    last_response = ResponseObject(content=b"", headers=[], status_code=520, url=url)

    for strategy_name, params in _wiley_pdfdirect_strategy_params(url):
        logger.info(f"ACM PDF fetch using {strategy_name}: {url}")
        try:
            response = requests.post(
                zyte_api_url,
                auth=(zyte_api_key, ''),
                json=params,
                verify=False,
                timeout=bounded_timeout((connect_timeout, read_timeout)),
            )
        except requests.exceptions.RequestException as exc:
            logger.warning(f"ACM PDF fetch failed using {strategy_name}: {exc}")
            continue
        data = response.json()
        current = _response_from_zyte_body(data, url)
        last_response = current
        if isinstance(current.content, bytes) and current.content[:5] == b"%PDF-":
            return current

    return last_response


def _fetch_acs_pdf(url, connect_timeout=5, read_timeout=60):
    """Fetch ACS /doi/pdf/ URLs as PDF bytes with narrow fallback headers."""
    zyte_api_url = "https://api.zyte.com/v1/extract"
    zyte_api_key = zyte_key.current()
    last_response = ResponseObject(content=b"", headers=[], status_code=520, url=url)

    for strategy_name, params in _wiley_pdfdirect_strategy_params(url):
        logger.info(f"ACS PDF fetch using {strategy_name}: {url}")
        try:
            response = requests.post(
                zyte_api_url,
                auth=(zyte_api_key, ''),
                json=params,
                verify=False,
                timeout=bounded_timeout((connect_timeout, read_timeout)),
            )
        except requests.exceptions.RequestException as exc:
            logger.warning(f"ACS PDF fetch failed using {strategy_name}: {exc}")
            continue
        data = response.json()
        current = _response_from_zyte_body(data, url)
        last_response = current
        if isinstance(current.content, bytes) and current.content[:5] == b"%PDF-":
            return current

    return last_response


def _fetch_scholarhub_pdf(url, connect_timeout=5, read_timeout=60):
    """Fetch Scholarhub viewcontent URLs as PDF bytes with narrow fallback headers."""
    zyte_api_url = "https://api.zyte.com/v1/extract"
    zyte_api_key = zyte_key.current()
    last_response = ResponseObject(content=b"", headers=[], status_code=520, url=url)

    for strategy_name, params in _wiley_pdfdirect_strategy_params(url):
        logger.info(f"Scholarhub PDF fetch using {strategy_name}: {url}")
        try:
            response = requests.post(
                zyte_api_url,
                auth=(zyte_api_key, ''),
                json=params,
                verify=False,
                timeout=bounded_timeout((connect_timeout, read_timeout)),
            )
        except requests.exceptions.RequestException as exc:
            logger.warning(f"Scholarhub PDF fetch failed using {strategy_name}: {exc}")
            continue
        data = response.json()
        current = _response_from_zyte_body(data, url)
        last_response = current
        if isinstance(current.content, bytes) and current.content[:5] == b"%PDF-":
            return current

    return last_response


def _fetch_peerj_pdf(url, connect_timeout=5, read_timeout=60):
    """Fetch PeerJ /articles/*.pdf URLs as PDF bytes with narrow fallback headers."""
    zyte_api_url = "https://api.zyte.com/v1/extract"
    zyte_api_key = zyte_key.current()
    last_response = ResponseObject(content=b"", headers=[], status_code=520, url=url)

    for strategy_name, params in _wiley_pdfdirect_strategy_params(url):
        logger.info(f"PeerJ PDF fetch using {strategy_name}: {url}")
        try:
            response = requests.post(
                zyte_api_url,
                auth=(zyte_api_key, ''),
                json=params,
                verify=False,
                timeout=bounded_timeout((connect_timeout, read_timeout)),
            )
        except requests.exceptions.RequestException as exc:
            logger.warning(f"PeerJ PDF fetch failed using {strategy_name}: {exc}")
            continue
        data = response.json()
        current = _response_from_zyte_body(data, url)
        last_response = current
        if isinstance(current.content, bytes) and current.content[:5] == b"%PDF-":
            return current

    return last_response


def _fetch_erudit_pdf(url, connect_timeout=5, read_timeout=60, verify=False):
    """Fetch Erudit PDF URLs directly.

    Erudit serves verification HTML to browser-style user agents and to Zyte's
    default body fetch, while a plain PDF request returns public PDF bytes. Keep
    this route PDF-only so article HTML still uses the normal path.
    """
    try:
        response = requests.get(
            url,
            headers={"Accept": "application/pdf,*/*"},
            timeout=bounded_timeout((connect_timeout, read_timeout)),
            verify=verify,
        )
    except requests.exceptions.RequestException as exc:
        logger.warning(f"Erudit PDF direct fetch failed for {url}: {exc}")
        return ResponseObject(content=b"", headers=[], status_code=520, url=url)

    return ResponseObject(
        content=response.content,
        headers=[{"name": key, "value": value} for key, value in response.headers.items()],
        status_code=response.status_code,
        url=response.url,
    )


def _fetch_sba_ojs_pdf(url, connect_timeout=5, read_timeout=60, verify=False):
    """Fetch public SBA OJS article-download PDF URLs directly.

    SBA serves the OJS download path as plain public PDF bytes, while Zyte
    timed out or returned empty provider responses for the same URL. Keep this
    PDF-only so article HTML still uses the normal path.
    """
    try:
        response = requests.get(
            url,
            headers={"Accept": "application/pdf,*/*"},
            timeout=bounded_timeout((connect_timeout, read_timeout)),
            verify=verify,
        )
    except requests.exceptions.RequestException as exc:
        logger.warning(f"SBA OJS PDF direct fetch failed for {url}: {exc}")
        return ResponseObject(content=b"", headers=[], status_code=520, url=url)

    return ResponseObject(
        content=response.content,
        headers=[{"name": key, "value": value} for key, value in response.headers.items()],
        status_code=response.status_code,
        url=response.url,
    )


def _needs_cookie_fetch(url):
    """Check if URL needs the two-step cookie approach."""
    # PMC PDFs
    if ("ncbi.nlm.nih.gov" in url or "pmc.ncbi.nlm.nih.gov" in url) and (".pdf" in url or "/pdf/" in url):
        return True
    return any(domain in url for domain in COOKIE_DOMAINS)


def _fetch_with_cookies(url, zyte_api_url, zyte_api_key, fallback_params):
    """Fetch with browser to bypass bot protection. Uses the browser response
    directly if it has valid HTML content, otherwise gets cookies and makes a
    second request (needed for PDFs and some publishers)."""
    logger.info(f"getting cookies for {url}")
    browser_response = requests.post(zyte_api_url, auth=(zyte_api_key, ''),
                                     json={
                                         "url": url,
                                         "browserHtml": True,
                                         "javascript": True,
                                         "experimental": {
                                             "responseCookies": True
                                         }
                                     }, verify=False, timeout=bounded_timeout(ZYTE_TIMEOUT))
    browser_data = json.loads(browser_response.text)
    browser_html = browser_data.get("browserHtml", "")
    cookies = browser_data.get("experimental", {}).get("responseCookies", {})

    # If browser response has valid HTML content, use it directly
    is_pdf_url = _looks_like_direct_pdf_url(url)
    # When Zyte's browser navigates to a PDF, browserHtml captures Chromium's
    # PDF-viewer stub (a ~174-byte shell with a `chrome-extension://...pdf_embed`
    # link) rather than the PDF binary. Force the fall-through so the
    # second request fetches the real PDF with the captured cookies.
    is_chrome_pdf_wrapper = (
        browser_html
        and len(browser_html) < 2000
        and 'chrome-extension://' in browser_html[:500]
        and 'pdf' in browser_html[:500].lower()
    )
    if browser_html and not is_pdf_url and not is_chrome_pdf_wrapper and '<title>Radware Bot Manager' not in browser_html:
        logger.info(f"Using browser HTML directly for {url}")
        return browser_response

    # Otherwise use cookies for a second request (PDFs, challenge pages)
    if cookies:
        logger.info(f"Using cookies for second request to {url}")
        return requests.post(zyte_api_url, auth=(zyte_api_key, ''),
                             json={
                                 "url": url,
                                 "httpResponseHeaders": True,
                                 "httpResponseBody": True,
                                 "experimental": {
                                     "requestCookies": cookies
                                 }
                             }, verify=False, timeout=bounded_timeout(ZYTE_TIMEOUT))
    else:
        logger.info(f"No cookies returned for {url}, using standard request")
        return requests.post(zyte_api_url, auth=(zyte_api_key, ''),
                             json=fallback_params, verify=False,
                             timeout=bounded_timeout(ZYTE_TIMEOUT))


def call_with_zyte_api(url, params=None):
    zyte_api_url = "https://api.zyte.com/v1/extract"
    zyte_api_key = zyte_key.current()
    default_params = {
        "url": url,
        "httpResponseHeaders": True,
        "httpResponseBody": True,
        "requestHeaders": {"referer": "https://www.google.com/"},
    }
    if not params:
        params = default_params
    params['url'] = url
    os.environ["HTTP_PROXY"] = ''
    os.environ["HTTPS_PROXY"] = ''

    logger.info(f"calling zyte api for {url}")

    if _needs_cookie_fetch(url):
        response = _fetch_with_cookies(url, zyte_api_url, zyte_api_key, params)
    else:
        response = requests.post(zyte_api_url, auth=(zyte_api_key, ''),
                                 json=params, verify=False,
                                 timeout=bounded_timeout(ZYTE_TIMEOUT))
    return response.json()


def get_cookies_with_zyte_api(url):
    zyte_api_url = "https://api.zyte.com/v1/extract"
    cookies_response = requests.post(zyte_api_url, auth=(zyte_key.current(), ''),
                                     json={
                                         "url": url,
                                         "browserHtml": True,
                                         "javascript": True,
                                         "experimental": {
                                             "responseCookies": True
                                         }
                                     }, timeout=bounded_timeout(ZYTE_TIMEOUT))
    cookies_response = json.loads(cookies_response.text)
    cookies = cookies_response.get("experimental", {}).get("responseCookies",
                                                           {})
    return cookies
