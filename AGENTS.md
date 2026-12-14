# OpenAlex TaxiCab (the harvester)

Fetches a landing page or PDF for a DOI or URL, checks it is a real page and not a bot wall, and stores it in R2 / S3 with
a DynamoDB record. A Flask API on AWS ECS (service `harvester-service`). `CLAUDE.md` links to this file: keep it under 200
lines, with how to work here only. Results, evidence and handoffs go in the oxjob that did the work.

## Ship

- **Pushing `main` deploys to ECS** (`.github/workflows/aws.yml`), docs included; put `[skip ci]` in the merge commit of a
  docs-only change. `git log origin/main..HEAD` before a push: peers' commits deploy with yours.
- A change to how production fetches needs a targeted check on the hosts it names, and proof that others don't lose pages.
- After a deploy: `ox-errors harvester`, and one live fetch of the page you changed.
- Commit subjects start with the oxjob: `#2381 harvester: list <host> for the fixed address`.

## Where things are

- `app.py`: the API. Never import it from tests or eval code: it opens R2 clients at import.
- `openalex_taxicab/http_cache.py`: how a URL is fetched (`http_get()`, `call_with_zyte_api()`, `resolve_doi_redirects()`).
  - `BROWSER_HTML_URLS`: hosts that need Zyte's browser (`browserHtml`, `javascript`). Add a host here when its bot
    protection needs JavaScript.
  - `BOT_PROTECTION_DOMAINS`: bot-wall services (`perfdrive.com`); a DOI redirect that ends on one walks back the chain.
  - Per-publisher cookies, actions and `waitForSelector` live here too.
- `openalex_taxicab/harvest.py`: `Harvester`, soft-block detection (`_check_soft_block()`: HTTP 200 pages that are a captcha
  or a check), storage.
- `openalex_taxicab/page_class.py`: which class a fetched page is.
- `openalex_taxicab/fixed_address.py` and `fixed_address_hosts.txt`: repositories that allowlist our fixed address
  (44.208.99.237). To add one, add a line to the `.txt`; a refusal falls back to the usual route.
- `openalex_taxicab/zyte_key.py`: which Zyte key pays (campaign keys).
- `openalex_taxicab/publisher_index.py`: publisher by DOI prefix or domain, copied from Parseland.
- `openalex_taxicab/eval_harness.py`, `pdf_eval_harness.py`: scorers behind `scripts/taxicab_eval.py` and
  `scripts/taxicab_pdf_eval.py`.

Zyte is the production fetcher. Browserbase is for evidence only, never a production route.

## Test

```bash
uv run --with-requirements requirements.txt python -m unittest discover -s tests    # no keys needed
python3 scripts/taxicab_eval.py --fixture-smoke --out /tmp/taxicab-fixture-smoke
python3 scripts/taxicab_pdf_eval.py --fixture-smoke --out /tmp/taxicab-pdf-fixture-smoke
python3 scripts/secret_scan.py                                                      # before a commit; names are fine, values are not
```

One URL through your working copy (needs `.env` or the keys in your shell; spends Zyte credit):

```bash
uv run --with-requirements requirements.txt python - <<'PY'
from openalex_taxicab.http_cache import http_get
from openalex_taxicab.harvest import Harvester
r = http_get('https://doi.org/10.1088/0256-307x/40/10/100401')
body = r.content if isinstance(r.content, bytes) else r.content.encode()
print(r.status_code, r.url, len(body), 'soft block:', Harvester.__new__(Harvester)._check_soft_block(body))
PY
```

## PDF and HTML evals

- The PDF eval set is `data/taxicab-human-goldie-pdf-availability-elsevier.draft - Sheet3.csv` (human-labeled; not in
  git: ask #461). Score against its `correct_taxicab_retrieval` column: a right "no PDF" counts as a success. Not
  `taxicab-ai-goldier-oa-pdf-fetching.csv`, which has no such column.
- Keep HTML (`good_html_rate`, oxjob #133) and PDF (`good_pdf_rate`, oxjob #461) scores apart, and both apart from
  Parseland's extraction scores.
- Bound a live run: `--limit`, `--workers 2`, `--row-timeout 60` (one stuck fetch then records `timeout`).

## Never

- Print or commit a secret, cookie or signed URL. Public reports carry totals only: no raw DOI rows or PDF URLs.

## History

The June-July 2026 PDF and HTML improvement loop, evidence by publisher, is in `GOAL.md`, `NEXT_TO_DO.md` and the old guides
in git: `git show b77c0dcf0:CLAUDE.md`. `grep` a publisher's name there before you work on its fetch route; don't
read them whole.
