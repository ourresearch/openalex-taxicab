"""What a fetched page is (oxjob #1790, landing-pages charter).

Taxicab used to store any HTTP 200 as a success, so bot walls, login pages and empty app shells were stored,
sent to Parseland and never fetched again. `classify` names the page; walls, logins and shells are not stored
(the harvester reports them with is_soft_block, as it always has for bot walls).

Classes: pdf, html (anything that may be an article or abstract page), pdf_viewer (a browser's PDF-viewer wrapper:
the URL served a PDF; stored), bot_wall, login, shell, not_found (a 200 page saying the site doesn't know the item),
error (not a 200).
Markers are body substrings seen on real stored pages (#1790 EXPLORE § 3a) or vendor block pages, chosen to
appear only on the block page itself, never on the normal pages those vendors protect.
"""
import re
from urllib.parse import urlsplit

BOT_WALL_MARKERS = [
    'ShieldSquare Captcha',
    '429 - Too many requests',
    'We apologize for the inconvenience',
    '<title>APA PsycNet</title>',
    'Your request cannot be processed at this time',
    '/cookieAbsent',
    'Project MUSE -- Verification required!',
    '<div class="frc-captcha"',
    # Anubis proof-of-work challenge (HAL since spring 2026; oxjob #1402)
    'id="anubis_challenge"',
    'Making sure you&#39;re not a bot!',
    # PMC bot checks, both HTTP 200: Google reCAPTCHA challenge page (served in place of ~319K PMC landing
    # pages Apr-Aug 2026) and PMC's "Preparing to download" PDF proof-of-work page
    'RecaptchaChallengePageUi',
    '<title>Checking your browser - reCAPTCHA</title>',
    'cloudpmc-viewer-pow',
    # oxjob #1790:
    # Akamai Bot Manager: meta refresh to ?bm-verify=... (MDPI, 48% of its stored HTML in Oct 2026)
    'bm-verify=',
    # Cloudflare managed challenge
    'window._cf_chl_opt',
    '<title>Just a moment...</title>',
    # DataDome block page (its normal-page tag is js.datadome.co, not this host)
    'captcha-delivery.com',
    # PerimeterX / HUMAN block page
    'id="px-captcha"',
    # Imperva / Distil
    '<title>Pardon Our Interruption</title>',
    # ucc.edu.co and others: "Bot Detection" challenge
    'Please prove that you are Human before accessing this website',
    # F5 BIG-IP access gateway's session-ended page (Leiden's repository, 19.6K stored 22-23 Oct 2026)
    '<title>BIG-IP logout page</title>',
    # Imperva / Incapsula block page: an iframe to the incident resource (spiedigitallibrary.org, 16 of 100
    # stored pages 24-25 Oct 2026); normal Imperva pages load /_Incapsula_Resource?SWJIYLWA= scripts, not this
    '_Incapsula_Resource?SWUDNSAI=',
    # F5 Advanced WAF ("TSPD") JavaScript challenge (ekb.eg, every stored page 24-25 Oct 2026)
    'window["bobcmn"]',
    # F5 TSPD interstitial as a browser render returns it (HTTP 200, ~4 KB): an empty head, then the challenge
    # script inside <apm_do_not_touch>. ~1 in 15 IEEE Xplore browser renders, 2 Nov 2026 (#1790 EXPLORE § 23).
    # Real IEEE pages carry <apm_do_not_touch> too, but deep in a full page, never right after an empty head.
    '<head></head><body><apm_do_not_touch>',
    # Silverchair JS challenge ("Loading...", ~1.5 KB): stored on ~11% of older OUP article pages (#1809)
    'function leastFactor(n)',
    # Silverchair captcha page (ashpublications.org, 1 of 100 stored pages 25-26 Oct 2026)
    '<title>Validate User</title>',
]
# Fastly bot-management "Client Challenge" (3,038 bytes, assets under /_fs-ch-<token>/): Springer Nature
# (nature.com, link.springer.com PDF links, springermedizin.de), JSTOR, eLife, PyPI, Scribd; ~19.8K stored as
# articles Mar-Oct 2026, nature.com almost every fetch from 28 Oct (#1789's alarm, #1790 EXPLORE § 14). Both strings:
# every normal consultant360.com page loads /_fs-ch-<token>/ scripts too.
FASTLY_CHALLENGE = ('<title>Client Challenge</title>', '/_fs-ch-')
# oxjob #2741: SophiA Biblioteca Web's request validation page (2,185 bytes, "Aguarde, estamos validando sua
# requisição...", /scripts/acervo/validacao.js), served for every record of Unicamp's repository and catalogue
# (repositorio.unicamp.br, acervus.unicamp.br) from Nov 2026, desk's own browser-UA curl included; ~7K a day stored as
# records. Both strings: neither is on SophiA's real record pages (biblioteca.sophia.com.br, slmandic, Unicamp in 2025).
SOPHIA_VALIDATION = ('/scripts/acervo/validacao.js', 'estamos validando sua requisi')
# oxjob #2741: zenodo.org's JS cookie check (914 bytes, "<title>Verifying…</title>"; its script sets the cookie
# zenodo_clear and reloads). ~20K a day stored as record pages from 24 Nov 2026, ~90% of zenodo.org HTML. Both strings,
# so a record that quotes the script is still a record.
ZENODO_CHECK = ('<title>Verifying', 'zenodo_clear=')
# oxjob #1792: Akamai Bot Manager's crypto challenge ("Challenge Validation", ~1.9 KB, a proof-of-work iframe
# id="sec-cpt-if" provider="crypto"), served on ~12% of MDPI PDF links from 7 Dec 2026 (0-35% by hour) and stored as
# pages: 1,581 URLs to 10 Dec, 20 of 20 sampled were this page. Both strings, so an article titled "Challenge
# Validation" is still an article. MDPI's older Akamai page is the bm-verify refresh above.
AKAMAI_CRYPTO_CHALLENGE = ('<title>Challenge Validation</title>', 'id="sec-cpt-if"')
# oxjob #2785: a slider CAPTCHA on many Chinese journal sites ("安全验证", ~5.1 KB, HTTP 200: "your visits are
# frequent, please pass the check"), on article pages of 52 of 111 sites asked on 2 Jan 2027. Both strings, so an
# article about security checks is still an article.
SLIDER_CAPTCHA_ZH = ('<title>安全验证</title>', '/captcha/check')
# Walls that need every string of a group, for vendors whose single strings could appear on a normal page.
BOT_WALL_MARKER_GROUPS = [FASTLY_CHALLENGE, SOPHIA_VALIDATION, ZENODO_CHECK, AKAMAI_CRYPTO_CHALLENGE,
                          SLIDER_CAPTCHA_ZH]
# Chrome's PDF-viewer wrapper: what a browser render returns when the URL serves a PDF (Elsevier society journals'
# /article/<PII>/pdf, cell.com's /<journal>/pdf/<PII>.pdf). It is evidence that a PDF was served (#1290 scores it so), so
# it is stored like any page. 125e840 classed it as a wall by mistake (25 Oct 2026, #1790 EXPLORE § 6). Two variants:
# the 271-byte empty page (society journals since ~Oct 2026) and the 536-byte pdf_embedder page. http_get swaps either
# for the article's /fulltext page where it knows the URL shape (oxjob #1790, 2 Nov 2026).
PDF_VIEWER_MARKER = '<!-- the placeholder in the body style is for an optional background-color -->'
PDF_VIEWER_MARKERS = (PDF_VIEWER_MARKER, 'pdf_embedder.css', 'chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai')
# Login pages whose title the login-title rule can't safely catch
LOGIN_MARKERS = [
    '<title>Sign in with subscription number</title>',   # J-STAGE
    'Log in to Bloomsbury Collections</h1>',              # bloomsburycollections.com (title "collections-NN")
    "value='login_required'",                             # RSC's auto-posting OIDC sign-in form (994 bytes)
]
# Redirect targets that are never the page we asked for
WALL_REDIRECTS = ('muse.jhu.edu/verify', 'fbi.gov', '/vdesk/hangup.php3')
# oxjob #2741: single sign-on endpoints a restricted file or record redirects to, matched on the final URL's path (or
# host). The page there is a sign-in, never the item: ~30K stored as pages in the 30 days to 30 Nov 2026 on ~60 hosts,
# most of them Cineca IRIS restricted files (iris.uniroma1.it's CAS client /au/login, flore.unifi.it's U-Gov SSO; ~10K
# on 24-26 Nov), Shibboleth IdPs (/idp/profile/SAML2/, 36 hosts), Apereo CAS (/cas/login), SimpleSAMLphp
# (idp.u-szeged.hu) and Microsoft Entra ID (bristol.ac.uk files).
_LOGIN_PATH = re.compile(r'/idp/profile/saml2/|/u-gov-sso/login|/simplesaml/module\.php/|/(?:cas|au)/login/?$'
                         r'|/protocol/openid-connect/')
LOGIN_HOSTS = {'login.microsoftonline.com', 'ou-identity.open.ac.uk'}
# oxjob #2381: hosts named login.* or sso.* only sign people in (login.openathens.net, EZproxy's login.*.idm.oclc.org,
# login.wolterskluwer.com, sso.cirad.fr, sso.uned.es; ~800 stored as pages 28 Nov-19 Dec). The Open University's
# ou-identity.open.ac.uk is where a staff-only ORO file redirects: ~1,600 stored as pages in that time, and each became
# its record's newest fetch, so the record's landing page was a sign-in and its PDF link went. Keycloak's
# /protocol/openid-connect/ (auth.cern.ch) is the same. Not cas.*: cas.uoz.ac.ir is a journal.
_LOGIN_HOST = re.compile(r'^(?:login|sso)\.')
# oxjob #2741: HighWire's "DOI Not Found | <journal>" page (bioRxiv, medRxiv, BMJ journals: /lookup/doi/<DOI>), a 200
# for a DOI the site doesn't know. Fresh bioRxiv DOIs fetched hours after Crossref registers them got it (~300 on
# 23-27 Nov 2026), and a few days later the same URL is the preprint; it is never the record, so it is not stored.
_NOT_FOUND_TITLE = re.compile(r'<title[^>]*>\s*DOI Not Found\s*\|', re.IGNORECASE)

# Pages whose title starts with a login phrase followed by the end of the title or a separator.
# ("Login-free authentication: ..." is an article; "Login | Journal" and "Connectez-vous ou créez un
# compte. | Cairn.info" are not.)
_LOGIN_TITLE = re.compile(
    r'<title[^>]*>\s*(?:log ?in|sign ?in|se connecter|connectez-vous[^<]*|iniciar sesi[oó]n|anmelden)'
    r'(?:\s*</title>|\s+[|\-–:]\s|\s*\|)',
    re.IGNORECASE,
)
# An empty custom element used as an app root: <ds-app></ds-app>, <app-root></app-root>, <nde-app-root>, <app-wos>.
# Angular's <router-outlet> is always empty, even on a fully rendered page (its content renders after it), so it
# never counts (taylorfrancis.com chapter pages, 25 Oct 2026).
_EMPTY_APP_ROOT = re.compile(r'<(?!router-outlet\b)([a-z][a-z0-9]*(?:-[a-z0-9]+)+)\b[^>]*>\s*</\1>', re.IGNORECASE)
_CITATION_META = re.compile(r'name=["\']?(?:citation_title|dc\.title|eprints\.title|dcterms\.title)["\']?', re.IGNORECASE)
# Pages that name their item in Open Graph or JSON-LD carry metadata Parseland can read, so they are never
# shells (T&F keeps title, authors and abstract there; the Primo shell's JSON-LD block is empty).
_OG_TITLE = re.compile(r'property=["\']?og:title["\']?', re.IGNORECASE)
_JSON_LD = re.compile(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', re.IGNORECASE | re.DOTALL)
JSON_LD_MIN = 100
_NON_TEXT = re.compile(r'<(script|style|noscript)\b[^>]*>.*?</\1>|<[^>]+>', re.IGNORECASE | re.DOTALL)
SHELL_MAX_TEXT = 200

NOT_STORED = {'bot_wall', 'login', 'shell', 'not_found'}


def _text(content):
    return content.decode('utf-8', errors='ignore') if isinstance(content, bytes) else str(content or '')


def is_pdf_viewer(content):
    if isinstance(content, (bytes, str)):
        content = content[:4096]
    head = _text(content).lower()
    return any(marker in head for marker in PDF_VIEWER_MARKERS)


def is_bot_wall(content):
    text = _text(content)
    return (any(marker in text for marker in BOT_WALL_MARKERS)
            or any(all(marker in text for marker in group) for group in BOT_WALL_MARKER_GROUPS))


def is_fastly_challenge(content):
    text = _text(content)
    return all(marker in text for marker in FASTLY_CHALLENGE)


def is_shell(text):
    """A client-rendered app with nothing in it yet: an empty app root, no citation, Open Graph or JSON-LD
    metadata, almost no text."""
    if not _EMPTY_APP_ROOT.search(text) or _CITATION_META.search(text) or _OG_TITLE.search(text):
        return False
    if any(len(block.strip()) >= JSON_LD_MIN for block in _JSON_LD.findall(text)):
        return False
    return len(' '.join(_NON_TEXT.sub(' ', text).split())) < SHELL_MAX_TEXT


def is_login_redirect(resolved_url):
    """The final URL is a single sign-on endpoint (path or host), not a page that mentions one in its query."""
    try:
        parts = urlsplit(resolved_url.strip().lower())
    except (AttributeError, ValueError):
        return False
    host = parts.hostname or ''
    return host in LOGIN_HOSTS or bool(_LOGIN_HOST.match(host)) or bool(_LOGIN_PATH.search(parts.path))


def classify(content, content_type, status_code, resolved_url=None):
    if content_type == 'pdf':
        return 'pdf'
    if resolved_url and any(target in resolved_url for target in WALL_REDIRECTS):
        return 'bot_wall'
    text = _text(content)
    # markers count on any status, as they always have (a 403 carrying a captcha is a bot wall)
    if is_bot_wall(text):
        return 'bot_wall'
    if status_code == 202:   # Akamai's challenge answer (IEEE): never a page
        return 'bot_wall'
    if status_code != 200:
        return 'error'
    if is_pdf_viewer(text):
        return 'pdf_viewer'
    if _NOT_FOUND_TITLE.search(text[:20000]):
        return 'not_found'
    if resolved_url and is_login_redirect(resolved_url):
        return 'login'
    if _LOGIN_TITLE.search(text[:20000]) or any(marker in text for marker in LOGIN_MARKERS):
        return 'login'
    if is_shell(text):
        return 'shell'
    return 'html'
