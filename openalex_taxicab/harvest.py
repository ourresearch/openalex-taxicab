import uuid
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import os
import re
from typing import Optional
from urllib.parse import quote

import boto3
import botocore.exceptions
from boto3.dynamodb.conditions import Key
import requests.exceptions
import tenacity

from . import deadline, page_class, zyte_key
from .http_cache import FileRefused, http_get, needs_longer_budget
from .log import _make_logger
from .pdf_end import pdf_end
from .util import guess_mime_type, has_pdf_magic

logger = _make_logger()


class Harvester:
    HTML_BUCKET = 'openalex-html'
    PDF_BUCKET = 'openalex-pdfs'
    XML_BUCKET = 'openalex-grobid-xml'
    PDF_MD5_TABLE = 'pdf-md5'
    # a pdf-md5 claim this recent whose file is not in the bucket yet is another upload in flight, not a lost file
    MD5_IN_FLIGHT = timedelta(minutes=10)

    def __init__(self, s3=None):
        if s3 is None:
            # Configure R2 client if no S3 client provided
            r2_account_id = os.environ.get('R2_ACCOUNT_ID')
            r2_access_key = os.environ.get('R2_ACCESS_KEY_ID')
            r2_secret_key = os.environ.get('R2_SECRET_ACCESS_KEY')

            if not all([r2_account_id, r2_access_key, r2_secret_key]):
                raise ValueError("R2 credentials not configured. Set R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, and R2_SECRET_ACCESS_KEY environment variables.")

            self._s3 = boto3.client(
                's3',
                endpoint_url=f'https://{r2_account_id}.r2.cloudflarestorage.com',
                aws_access_key_id=r2_access_key,
                aws_secret_access_key=r2_secret_key,
                region_name='auto'
            )
        else:
            self._s3 = s3

        self._dynamodb = None
        self._html_table = None
        self._pdf_table = None
        self._grobid_table = None
        self._md5_table = None

    @property
    def dynamodb(self):
        if self._dynamodb is None:
            self._dynamodb = boto3.resource('dynamodb', region_name='us-east-1')
        return self._dynamodb

    @property
    def html_table(self):
        if self._html_table is None:
            self._html_table = self.dynamodb.Table('harvested-html')
        return self._html_table

    @property
    def pdf_table(self):
        if self._pdf_table is None:
            self._pdf_table = self.dynamodb.Table('harvested-pdf')
        return self._pdf_table

    @property
    def grobid_table(self):
        if self._grobid_table is None:
            self._grobid_table = self.dynamodb.Table('grobid-xml')
        return self._grobid_table

    @property
    def md5_table(self):
        if self._md5_table is None:
            self._md5_table = self.dynamodb.Table(self.PDF_MD5_TABLE)
        return self._md5_table

    def _is_valid_pdf(self, content: bytes) -> bool:
        """Validate that the content is a PDF"""
        return (
            content
            and has_pdf_magic(content)
            and len(content) >= 100
        )

    def _held_pdf(self, content: bytes, harvest_id: str) -> Optional[str]:
        """The id of the PDF we already hold with these bytes, or None: store this fetch as harvest_id.

        One stored PDF per distinct bytes (oxjob #2023; same rule as walden utils/pdf_store.py, which the arXiv and
        PMC sweeps use): claim the MD5 in DynamoDB pdf-md5; when another file holds it and is still in the bucket,
        reuse that file. A held file that left the bucket is replaced. Any error: store as before.
        """
        now = datetime.now(timezone.utc)
        item = {'md5': hashlib.md5(content).hexdigest(), 'id': harvest_id, 'created_date': now.isoformat()}
        conflict = self.md5_table.meta.client.exceptions.ConditionalCheckFailedException
        try:
            try:
                self.md5_table.put_item(Item=item, ConditionExpression='attribute_not_exists(md5)',
                                        ReturnValuesOnConditionCheckFailure='ALL_OLD')
                return None
            except conflict as e:
                held = e.response.get('Item', {})
            held_id = held.get('id', {}).get('S')
            if held_id and self._pdf_exists(held_id):
                return held_id
            held_at = held.get('created_date', {}).get('S')
            if held_at and now - datetime.fromisoformat(held_at) < self.MD5_IN_FLIGHT:
                return None  # another writer is uploading these bytes right now: keep its claim, store our own copy
            try:
                self.md5_table.put_item(Item=item, ConditionExpression='id = :held',
                                        ExpressionAttributeValues={':held': held_id})
            except conflict:
                pass  # another writer took it over first
            return None
        except Exception as e:
            logger.warning(f"pdf-md5 lookup failed, storing {harvest_id} as before: {e}")
            return None

    def _pdf_exists(self, pdf_id: str) -> bool:
        try:
            self._s3.head_object(Bucket=self.PDF_BUCKET, Key=f"{pdf_id}.pdf")
            return True
        except botocore.exceptions.ClientError as e:
            if e.response.get('Error', {}).get('Code') in ('404', 'NoSuchKey', 'NotFound'):
                return False
            raise

    def _check_soft_block(self, content: bytes) -> bool:
        """Check if the content is a bot wall (markers: page_class.BOT_WALL_MARKERS)"""
        if not content:
            return False
        return page_class.is_bot_wall(content)

    def _normalize_doi(self, native_id) -> Optional[str]:
        native_id = native_id.strip().lower()

        # test cases for this regex are at https://regex101.com/r/zS4hA0/4
        p = re.compile(r'(10\.\d+/[^\s]+)')
        matches = re.findall(p, native_id)

        if len(matches) == 0:
            return None

        doi = matches[0]
        if isinstance(doi, bytes):
            doi = str(doi, "utf-8", errors="ignore")

        return doi.replace('\0', '')

    def get_dynamodb_table_count(self, table):
        dynamodb = boto3.client("dynamodb")
        response = dynamodb.describe_table(TableName=table.name)
        return response["Table"]["ItemCount"]

    def _create_item_dict(self, item: dict) -> OrderedDict:
        """Create a standardized OrderedDict for item responses."""
        return OrderedDict([
            ("id", item.get("id")),
            ("url", item.get("url")),
            ("resolved_url", item.get("resolved_url")),
            ("native_id", item.get("native_id")),
            ("native_id_namespace", item.get("native_id_namespace")),
            ("download_url",
             f"http://harvester-load-balancer-366186003.us-east-1.elb.amazonaws.com/taxicab/{item.get('id')}"),
            ("s3_path", item.get("s3_path")),
            ("version", item.get("type")),
            ("created_date", item.get("created_date")),
        ])

    def metadata(self):
        # get count of records in HTML table
        html_count = self.get_dynamodb_table_count(self.html_table)
        pdf_count = self.get_dynamodb_table_count(self.pdf_table)
        grobid_count = self.get_dynamodb_table_count(self.grobid_table)

        html_sample_doi = self.html_table.query(
            IndexName="by_native_id_namespace_with_sort",
            KeyConditionExpression=Key("native_id_namespace").eq("doi"),
            ScanIndexForward=False,
            Limit=10
        ).get("Items", [])

        html_sample_pmh = self.html_table.query(
            IndexName="by_native_id_namespace_with_sort",
            KeyConditionExpression=Key("native_id_namespace").eq("pmh"),
            ScanIndexForward=False,
            Limit=10
        ).get("Items", [])

        pdf_sample_doi = self.pdf_table.query(
            IndexName="by_native_id_namespace_with_sort",
            KeyConditionExpression=Key("native_id_namespace").eq("doi"),
            ScanIndexForward=False,
            Limit=10
        ).get("Items", [])

        pdf_sample_pmh = self.pdf_table.query(
            IndexName="by_native_id_namespace_with_sort",
            KeyConditionExpression=Key("native_id_namespace").eq("pmh"),
            ScanIndexForward=False,
            Limit=10
        ).get("Items", [])

        grobid_sample = self.grobid_table.scan(
            Limit=20,
            FilterExpression='attribute_exists(created_date)'
        )

        # merge and sort results for HTML
        html_sample = html_sample_doi + html_sample_pmh
        html_items = sorted(html_sample, key=lambda x: x["created_timestamp"], reverse=True)

        # merge and sort results for PDF
        pdf_sample = pdf_sample_doi + pdf_sample_pmh
        pdf_items = sorted(pdf_sample, key=lambda x: x["created_timestamp"], reverse=True)

        grobid_items = sorted(grobid_sample['Items'],
                                key=lambda x: x.get('created_date', ''),
                                reverse=True)[:20]

        ordered_html_items = [self._create_item_dict(item) for item in html_items]
        ordered_pdf_items = [self._create_item_dict(item) for item in pdf_items]
        ordered_grobid_items = [self._create_item_dict(item) for item in grobid_items]

        return {
            'meta': {
                'html': html_count,
                'pdf': pdf_count,
                'grobid': grobid_count,
                'total': html_count + pdf_count + grobid_count
            },
            'results': {
                'html': ordered_html_items,
                'pdf': ordered_pdf_items,
                'grobid': ordered_grobid_items
            }
        }

    def fetch_by_doi(self, doi: str) -> dict:
        """Fetch content by DOI"""
        normalized_doi = self._normalize_doi(doi)
        if not normalized_doi:
            return {}

        html_response = self.html_table.query(
            IndexName='by_normalized_doi',
            KeyConditionExpression='normalized_doi = :doi',
            ExpressionAttributeValues={':doi': normalized_doi}
        )

        pdf_response = self.pdf_table.query(
            IndexName='by_normalized_doi',
            KeyConditionExpression='normalized_doi = :doi',
            ExpressionAttributeValues={':doi': normalized_doi}
        )

        grobid_response = self.grobid_table.query(
            IndexName='by_normalized_doi',
            KeyConditionExpression='normalized_doi = :doi',
            ExpressionAttributeValues={':doi': normalized_doi}
        )

        html_items = [self._create_item_dict(item) for item in html_response.get('Items', [])]
        pdf_items = [self._create_item_dict(item) for item in pdf_response.get('Items', [])]
        grobid_items = [self._create_item_dict(item) for item in grobid_response.get('Items', [])]

        return {
            'html': html_items,
            'pdf': pdf_items,
            'grobid': grobid_items
        }

    def fetch_by_pmh_id(self, pmh_id: str) -> dict:
        """Fetch content by PMH ID"""
        html_response = self.html_table.query(
            IndexName='by_native_id',
            KeyConditionExpression='native_id = :pmh_id',
            ExpressionAttributeValues={':pmh_id': pmh_id}
        )

        pdf_response = self.pdf_table.query(
            IndexName='by_native_id',
            KeyConditionExpression='native_id = :pmh_id',
            ExpressionAttributeValues={':pmh_id': pmh_id}
        )

        grobid_response = self.grobid_table.query(
            IndexName='by_native_id',
            KeyConditionExpression='native_id = :pmh_id',
            ExpressionAttributeValues={':pmh_id': pmh_id}
        )

        html_items = [self._create_item_dict(item) for item in html_response.get('Items', [])]
        pdf_items = [self._create_item_dict(item) for item in pdf_response.get('Items', [])]
        grobid_items = [self._create_item_dict(item) for item in grobid_response.get('Items', [])]

        return {
            'html': html_items,
            'pdf': pdf_items,
            'grobid': grobid_items
        }

    def _store_content(
            self,
            harvest_id: str,
            url: str,
            resolved_url: str,
            content: bytes,
            content_type: str,
            created_date: str,
            native_id: str,
            native_id_namespace: str
    ) -> None:
        """Store content in appropriate S3 bucket and DynamoDB table"""
        if content_type == 'pdf':
            bucket = self.PDF_BUCKET
            table = self.pdf_table
            key = f"{harvest_id}.pdf"
        else:
            bucket = self.HTML_BUCKET
            table = self.html_table
            key = f"{harvest_id}.html.gz"

            if isinstance(content, str):
                content = content.encode('utf-8')
            elif not isinstance(content, bytes):
                content = str(content).encode('utf-8')
            content = gzip.compress(content)

        encoded_url = quote(str(url or ''))
        encoded_resolved_url = quote(str(resolved_url or ''))

        s3_metadata = {
            'url': encoded_url,
            'resolved_url': encoded_resolved_url,
            'created_date': str(created_date or ''),
            'content_type': str(content_type or ''),
            'id': str(harvest_id or ''),
            'native_id': str(native_id or ''),
            'native_id_namespace': str(native_id_namespace or '')
        }

        s3_path = f"s3://{bucket}/{key}"

        # store in s3
        self._s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=content,
            Metadata=s3_metadata
        )

        # store metadata in DynamoDB
        normalized_doi = self._normalize_doi(native_id)
        if not normalized_doi:
            normalized_doi = f"non-doi-{harvest_id}"

        table.put_item(Item={
            'id': harvest_id,
            'url': url,
            'native_id': native_id,
            'native_id_namespace': native_id_namespace,
            'normalized_doi': normalized_doi,
            'resolved_url': resolved_url,
            's3_key': key,
            's3_path': s3_path,
            'created_date': created_date,
        })

    @staticmethod
    def _direct_past_fastly(url, doi, walled):
        """Zyte got Fastly's "Client Challenge": fetch the site ourselves once and keep that answer if it is a page
        and not a wall. Springer Nature walls Zyte but lets a direct GET through (nature.com, link.springer.com,
        springermedizin.de: 8 of 8 on 29 Oct 2026; eLife PDFs too); JSTOR, PyPI and Scribd wall both (oxjob #1790)."""
        try:
            direct = http_get(url, ask_slowly=True, doi=doi, force_direct=True)
        except FileRefused:  # final: the wall's answer would have the page asked for again (oxjob #1712)
            raise
        except Exception as e:
            logger.info(f"Direct fetch past Fastly's challenge failed for {url}: {e}")
            return walled
        if direct.status_code == 200 and direct.content and not page_class.is_bot_wall(direct.content):
            logger.info(f"Fastly challenged Zyte on {url}; the direct fetch got the page")
            return direct
        return walled

    @staticmethod
    def _refetch_cut_pdf(url, doi, fetch_mode, cut):
        """The PDF came without its end (the download stopped early): fetch it once more and keep the new answer if it
        is a whole PDF (oxjob #981)."""
        try:
            again = http_get(url, ask_slowly=True, doi=doi, force_direct=(fetch_mode == 'direct'))
        except Exception as e:
            logger.info(f"Second fetch of a cut PDF failed for {url}: {e}")
            return cut
        if again.status_code == 200 and has_pdf_magic(again.content) and pdf_end(again.content)[0] != 'cut':
            logger.info(f"Second fetch got the whole PDF of {url}")
            return again
        return cut

    def harvest(
            self,
            url: str,
            native_id: str,
            native_id_namespace: str,
            started_at: Optional[float] = None,
            fetch_mode: Optional[str] = None,
            zyte_key_name: Optional[str] = None,
    ) -> dict:
        """Harvest content from URL and store in appropriate location.

        started_at: when the load balancer received the request; the fetch must finish within
        deadline.REQUEST_BUDGET_SECONDS of it (oxjob #1712).
        fetch_mode: "direct" fetches the site without Zyte (used to retry Zyte bans, oxjob #1712).
        zyte_key_name: bill Zyte calls to this campaign key from ZYTE_CAMPAIGN_KEYS (oxjob #1790);
        an unknown name raises zyte_key.UnknownZyteKey before anything is fetched.
        """
        if not url:
            raise ValueError('url must be specified')

        harvest_id = str(uuid.uuid4())

        doi = native_id if native_id_namespace == 'doi' else None

        def nothing_stored(status_code, resolved_url):
            return OrderedDict([
                ("id", None),
                ("url", url),
                ("status_code", status_code),
                ("resolved_url", resolved_url),
                ("native_id", native_id),
                ("native_id_namespace", native_id_namespace),
                ("s3_path", None),
                ("content_type", None),
                ("is_soft_block", False),
                ("created_date", None),
                ("page_class", "error"),
            ])

        zyte_key.use(zyte_key_name)
        if fetch_mode != 'direct' and needs_longer_budget(url, doi):
            deadline.start(started_at, budget=deadline.SCIENCEDIRECT_PDF_BUDGET_SECONDS)
        else:
            deadline.start(started_at)
        try:
            response = http_get(url, ask_slowly=True, doi=doi, force_direct=(fetch_mode == 'direct'))
            # a PDF is never a challenge page; decoding a big one as text would cost ~its size in memory (#2784)
            if (fetch_mode != 'direct' and not has_pdf_magic(response.content)
                    and page_class.is_fastly_challenge(response.content)):
                response = self._direct_past_fastly(url, doi, response)
            if (response.status_code == 200 and has_pdf_magic(response.content)
                    and pdf_end(response.content)[0] == 'cut'):
                response = self._refetch_cut_pdf(url, doi, fetch_mode, response)
        except tenacity.RetryError as e:
            # get status code from the last failed attempt
            last_attempt = e.last_attempt.result()
            return nothing_stored(last_attempt.status_code, last_attempt.url)
        except (deadline.DeadlineExceeded, requests.exceptions.Timeout) as e:
            # Out of time: answer now, before the load balancer gives up, so the caller records
            # a timeout (504) instead of re-asking while this thread is still busy.
            logger.info(f"Gave up on {url} at the request budget: {e}")
            return nothing_stored(504, url)
        finally:
            deadline.clear()
            zyte_key.clear()

        content = response.content
        status_code = response.status_code
        resolved_url = response.url
        created_date = datetime.now().isoformat()
        content_type = guess_mime_type(content) if content else None
        # bot walls, login pages and empty app shells are reported as soft blocks and not stored (oxjob #1790)
        kind = page_class.classify(content, content_type, status_code, resolved_url)
        is_soft_block = kind in page_class.NOT_STORED

        # Skip invalid PDFs
        if content_type == 'pdf' and not self._is_valid_pdf(content):
            raise ValueError(f"Invalid PDF content from {url}")

        # A PDF cut short is not stored; web junk after a whole PDF's end is cut off (oxjob #981)
        if content_type == 'pdf' and status_code == 200:
            kind_of_end, end = pdf_end(content)
            if kind_of_end == 'cut':
                raise ValueError(f"Invalid PDF content from {url}: cut short at {len(content)} bytes")
            if kind_of_end == 'junk':
                logger.info(f"Cut {len(content) - end} bytes of junk after the PDF's end from {url}")
                content = content[:end]

        # skip if not valid content type
        if not content_type or ('html' not in content_type and 'pdf' not in content_type):
            raise ValueError(f"Invalid content type from {url}, got {content_type}")

        # Only store successful responses with valid content; a PDF we already hold is not stored again (oxjob #2023)
        reused = False
        if status_code == 200 and content and not is_soft_block:
            held = self._held_pdf(content, harvest_id) if content_type == 'pdf' else None
            if held:
                harvest_id, reused = held, True
            else:
                self._store_content(
                    harvest_id,
                    url,
                    resolved_url,
                    content,
                    content_type,
                    created_date,
                    native_id,
                    native_id_namespace
                )

        return OrderedDict([
            ("id", harvest_id),
            ("url", url),
            ("status_code", status_code),
            ("resolved_url", resolved_url),
            ("native_id", native_id),
            ("native_id_namespace", native_id_namespace),
            ("s3_path", f"s3://{self.HTML_BUCKET}/{harvest_id}.html.gz" if content_type != 'pdf' else f"s3://{self.PDF_BUCKET}/{harvest_id}.pdf"),
            ("is_soft_block", is_soft_block),
            ("content_type", content_type),
            ("created_date", created_date),
            ("page_class", kind),
            ("reused", reused),
        ])
