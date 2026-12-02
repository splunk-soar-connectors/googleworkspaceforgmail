# Copyright (c) 2026 Splunk Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
from dataclasses import dataclass, asdict
import json
import re
import base64
from email.utils import parseaddr, parsedate_to_datetime
from datetime import UTC, datetime
from enum import StrEnum
from collections.abc import Generator, Iterator
from urllib.parse import urlparse
from pydantic import ValidationError, field_validator
from logging import DEBUG, Filter, LogRecord, getLogger as get_standard_logger

from soar_sdk.exceptions import PollingError
from soar_sdk.polling import diagnose_es_poll
from soar_sdk.abstract import SOARClient
from soar_sdk.app import App
from soar_sdk.models import Finding
from soar_sdk.params import OnESPollParams, OnPollParams
from soar_sdk.asset import BaseAsset, AssetField, FieldCategory
from soar_sdk.logging import getLogger
from soar_sdk.models.container import Container
from soar_sdk.models.artifact import Artifact
from soar_sdk.exceptions import ActionFailure
from soar_sdk.extras.email.utils import is_ip

from soar_sdk.models.finding import (
    FindingAttachment,
    FindingEmail,
    FindingEmailAttachment,
    FindingEmailReporter,
)

from email.mime.text import MIMEText

from google_service import (
    GoogleServiceBuilder,
    GMAIL_READ_SCOPE,
    GMAIL_SEND_SCOPE,
    ADMIN_DIRECTORY_SCOPE,
)
from soar_sdk.extras.email import extract_email_data, RFC5322EmailData

from .actions.get_user import render_get_user_view
from .actions.get_users import render_list_users_view
from .actions.get_email import render_get_email_view
from .actions.run_query import RunQuerySummary
from .actions.add_label import AddLabelSummary
from .actions.delete_email import DeleteEmailSummary
from .actions.trash_email import TrashEmailSummary
from .actions.untrash_email import UntrashEmailSummary

from .poll_errors import _setup_reason

logger = getLogger()


class _EmailParserLogFilter(Filter):
    """Keep released SDK parser debug events without echoing message data."""

    def filter(self, record: LogRecord) -> bool:
        source = record.pathname.replace("\\", "/")
        parser_event = record.levelno == DEBUG and source.endswith(
            (
                "/soar_sdk/extras/email/utils.py",
                "/soar_sdk/extras/email/email_data.py",
            )
        )
        http_event = (
            record.name == "httpx2"
            and isinstance(record.msg, str)
            and record.msg.startswith("HTTP Request:")
        )
        if parser_event or http_event:
            args = record.args
            record.msg = (
                "SDK email parser debug event; message details omitted"
                if parser_event
                else "HTTP request completed; URL omitted"
            )
            record.args = ()
            if http_event and isinstance(args, tuple) and len(args) >= 4:
                method, status = args[0], args[3]
                if (
                    isinstance(method, str)
                    and method
                    in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
                    and type(status) is int
                    and 100 <= status <= 599
                ):
                    record.msg = "%s request returned HTTP %s; URL omitted"
                    record.args = (method, status)
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
        return True


logger.addFilter(_EmailParserLogFilter())
get_standard_logger("httpx2").addFilter(_EmailParserLogFilter())


def _email_failure_reason(error: Exception) -> str:
    """Describe a failure using only allowlisted metadata, never exception text."""
    kind = type(error).__name__
    status = next(
        (
            value
            for value in (
                getattr(error, "status_code", None),
                getattr(getattr(error, "response", None), "status_code", None),
                getattr(getattr(error, "resp", None), "status", None),
            )
            if type(value) is int and 100 <= value <= 599
        ),
        None,
    )
    if status is None:
        # Graph wraps HTTP failures in ActionFailure. Read only its fixed status
        # prefix; never include the response body or remainder of the message.
        match = re.match(
            r"(?:API Error|Error|Empty response with status) ([1-5][0-9]{2})(?::|$)",
            str(error),
        )
        if match:
            status = int(match[1])
    if status is not None:
        reason = {
            400: "invalid_request",
            401: "authentication",
            403: "permission_denied",
            404: "not_found",
            410: "gone",
            413: "payload_too_large",
            422: "invalid_data",
            429: "rate_limited",
        }.get(status, "service_unavailable" if status >= 500 else "http_error")
        return f"HTTP {status} {reason} ({kind})"
    if isinstance(error, ValidationError):
        issue = error.errors(
            include_input=False, include_context=False, include_url=False
        )[0]
        field = next(iter(issue["loc"]), "payload")
        if field not in {
            "rule_title",
            "email",
            "attachments",
            "headers",
            "urls",
            "raw_email_link",
            "file_name",
            "data",
            "severity",
            "urgency",
            "finding_source",
            "security_domain",
        }:
            field = "payload"
        rule = issue["type"]
        if rule not in {
            "missing",
            "string_type",
            "string_too_long",
            "string_too_short",
            "int_parsing",
            "bool_parsing",
            "url_parsing",
            "list_type",
            "dict_type",
            "value_error",
            "bytes_type",
            "literal_error",
            "extra_forbidden",
        }:
            rule = "invalid_value"
        return f"validation field={field} rule={rule}"
    if kind in {
        "TimeoutError",
        "Timeout",
        "ReadTimeout",
        "ConnectTimeout",
        "WriteTimeout",
        "PoolTimeout",
    }:
        reason = "timeout"
    elif kind in {"SSLError", "SSLCertVerificationError", "CertificateError"}:
        reason = "tls_error"
    elif isinstance(error, ConnectionError) or kind in {
        "ConnectError",
        "gaierror",
        "IMAP4.abort",
        "abort",
    }:
        reason = "connection_failed"
    elif isinstance(error, UnicodeError) or type(error).__module__ == "binascii":
        reason = "invalid_encoding"
    elif kind == "JSONDecodeError":
        reason = "invalid_json"
    elif isinstance(error, (ValueError, TypeError)):
        reason = "invalid_data"
    else:
        reason = "processing_failed"
    return f"{reason} ({kind})"


MAX_POLL_PAGES = 100
LATEST_FIRST_HIGH_WATER_KEY = "latest_first_high_water"


class IngestManner(StrEnum):
    OLDEST_FIRST: str = "oldest first"
    LATEST_FIRST: str = "latest first"


@dataclass
class ExtractedEmail:
    message_id: str
    parsed: RFC5322EmailData
    full_message: dict
    extracted_ips: list[str]
    extracted_urls: list[str]
    extracted_domains: list[str]
    extracted_hashes: list[str]


class Asset(BaseAsset):
    login_email: str = AssetField(required=True, description="Login (Admin) email")
    key_json: str = AssetField(
        required=True,
        description="Contents of Service Account JSON file",
        sensitive=True,
    )
    label: str = AssetField(
        required=False, description="Mailbox Label (folder) to be polled", default=""
    )
    ingest_manner: str = AssetField(
        required=False,
        description="How to ingest",
        default="oldest first",
        value_list=["oldest first", "latest first"],
    )
    first_run_max_emails: int = AssetField(
        required=False,
        description="Maximum emails for scheduled polling first time",
        default=1000,
    )
    max_containers: int = AssetField(
        required=False,
        description="Maximum emails for scheduled polling",
        default=100,
    )
    data_type: str = AssetField(
        required=False,
        description="Ingestion data type when polling",
        default="utf-8",
        value_list=["utf-8", "ascii"],
    )
    forwarding_address: str = AssetField(
        required=False, description="Address to forward polled emails to"
    )
    auto_reply: str = AssetField(
        required=False, description="Auto reply to emails with a set body"
    )
    extract_attachments: bool = AssetField(
        required=False,
        description="Extract Attachments",
        default=False,
        category=FieldCategory.INGEST,
    )
    default_format: str = AssetField(
        required=False,
        description="Format used for the get email action",
        default="metadata",
        value_list=["metadata", "minimal", "raw"],
    )
    extract_urls: bool = AssetField(
        required=False,
        description="Extract URLs",
        default=False,
        category=FieldCategory.INGEST,
    )
    extract_ips: bool = AssetField(
        required=False,
        description="Extract IPs",
        default=False,
        category=FieldCategory.INGEST,
    )
    extract_domains: bool = AssetField(
        required=False,
        description="Extract Domain Names",
        default=False,
        category=FieldCategory.INGEST,
    )
    extract_hashes: bool = AssetField(
        required=False,
        description="Extract Hashes",
        default=False,
        category=FieldCategory.INGEST,
    )
    download_eml_attachments: bool = AssetField(
        required=False,
        description="Download EML attachments",
        default=False,
        category=FieldCategory.INGEST,
    )
    extract_eml: bool = AssetField(
        required=False,
        description="Extract root (primary) email as Vault",
        default=True,
        category=FieldCategory.INGEST,
    )

    @field_validator("first_run_max_emails", "max_containers")
    @classmethod
    def validate_email_limit(cls, limit: int) -> int:
        # Limits become message slice bounds, where zero or negative values
        # select most or all of the label instead of none.
        if limit < 1:
            raise ValueError("Maximum emails for polling must be a positive integer")
        return limit

    def _extract_iocs(
        self, parsed: RFC5322EmailData, force_extract_iocs: bool
    ) -> tuple[list[str], list[str], list[str], list[str]]:
        body_text = ""
        if body_plain := parsed.body.plain_text:
            body_text += body_plain
        if body_html := parsed.body.html:
            body_text += body_html

        extracted_ips = []
        if self.extract_ips or force_extract_iocs:
            ip_regex = r"\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}"
            for ip in re.findall(ip_regex, body_text):
                if is_ip(ip):
                    extracted_ips.append(ip)

        extracted_urls = []
        if self.extract_urls or force_extract_iocs:
            extracted_urls = parsed.urls

        extracted_domains = set()
        if self.extract_domains or force_extract_iocs:
            for url in parsed.urls:
                try:
                    domain = urlparse(url).hostname
                    if domain and not is_ip(domain):
                        extracted_domains.add(domain)
                except ValueError as e:
                    logger.debug(
                        "Email URL domain extraction failed: %s",
                        _email_failure_reason(e),
                    )
        extracted_domains = list(extracted_domains)

        extracted_hashes = []
        if self.extract_hashes or force_extract_iocs:
            hash_regex = r"\b[0-9a-fA-F]{32}\b|\b[0-9a-fA-F]{40}\b|\b[0-9a-fA-F]{64}\b"
            extracted_hashes = list(set(re.findall(hash_regex, body_text)))

        return extracted_ips, extracted_urls, extracted_domains, extracted_hashes

    def _build_gmail_send_service(self):
        return GoogleServiceBuilder(self.key_json).build_service(
            "gmail", "v1", [GMAIL_SEND_SCOPE], delegated_user=self.login_email
        )

    def _auto_reply(self, message: RFC5322EmailData) -> None:
        reply = MIMEText(self.auto_reply, "plain")
        reply["From"] = self.login_email
        reply["To"] = message.headers.from_address
        subject = message.headers.subject or ""
        reply["Subject"] = (
            subject if subject.lower().startswith("re:") else f"Re: {subject}"
        )
        if message.headers.message_id:
            reply["In-Reply-To"] = message.headers.message_id
            reply["References"] = message.headers.message_id

        raw = base64.urlsafe_b64encode(reply.as_bytes()).decode()
        service = self._build_gmail_send_service()
        service.users().messages().send(
            userId=self.login_email, body={"raw": raw}
        ).execute()

    def _forward_email(self, message: RFC5322EmailData) -> None:
        original_body = message.body.plain_text or message.body.html or ""
        subject = message.headers.subject or ""
        forward_body = (
            f"---------- Forwarded message ----------\n"
            f"From: {message.headers.from_address or ''}\n"
            f"Date: {message.headers.date or ''}\n"
            f"Subject: {subject}\n"
            f"To: {message.headers.to or ''}\n\n"
            f"{original_body}"
        )

        fwd = MIMEText(forward_body, "plain")
        fwd["From"] = self.login_email
        fwd["To"] = self.forwarding_address
        fwd["Subject"] = (
            subject if subject.lower().startswith("fwd:") else f"Fwd: {subject}"
        )

        raw = base64.urlsafe_b64encode(fwd.as_bytes()).decode()
        service = self._build_gmail_send_service()
        service.users().messages().send(
            userId=self.login_email, body={"raw": raw}
        ).execute()

    def fetch_and_parse_emails(
        self,
        max_emails: int,
        force_extract_iocs: bool = False,
        *,
        checkpoint_per_email: bool = False,
    ) -> Iterator[ExtractedEmail]:
        """
        Poll Gmail and yield parsed email objects with metadata and (optionally) IOCs.

        If force_extract_iocs is True, asset IOC extraction settings are ignored and all
        IPs, domains, and hashes are always extracted.

        checkpoint_per_email stages pending IDs for ES batch checkpoints. It is
        disabled by default so classic polling keeps its existing state handling.
        """
        logger.progress("Starting Gmail poll...")

        # Ingest state / checkpoints
        state = self.ingest_state
        last_email_epoch = state.get("last_email_epoch", 0)
        label_cache = state.setdefault("label_cache", {})
        processed_message_ids = state.get("processed_message_ids", [])
        skipped_ids = (
            set(state.get("es_skipped_message_ids", []))
            if checkpoint_per_email
            else set()
        )

        # Get Gmail client
        service = GoogleServiceBuilder(self.key_json).build_service(
            "gmail", "v1", [GMAIL_READ_SCOPE], delegated_user=self.login_email
        )

        # Look up label ID
        if not (label_name := self.label):
            label_name = "INBOX"
        if not (label_id := label_cache.get(label_name)):
            logger.progress(f"Looking up label ID for {label_name}...")
            labels = service.users().labels().list(userId=self.login_email).execute()
            for label in labels.get("labels", []):
                if label["name"].lower() == label_name.lower():
                    label_id = label["id"]
                    label_cache[label_name] = label_id
                    break
            else:
                if checkpoint_per_email:
                    raise PollingError("mailbox")
                raise ActionFailure(f"Label {label_name} not found")

        query_parts = []
        if last_email_epoch:
            query_parts.append(f"after:{int(last_email_epoch)}")
        query = " ".join(query_parts)
        logger.progress(f"Searching for emails with query: {query}...")

        pending_ids = (
            state.get("es_pending_message_ids", []) if checkpoint_per_email else []
        )
        messages = [{"id": message_id} for message_id in pending_ids]
        kwargs = {"userId": self.login_email, "q": query, "labelIds": [label_id]}
        page_token = None
        ingest_manner = IngestManner(self.ingest_manner)
        if ingest_manner == IngestManner.LATEST_FIRST and (
            page_token := state.get("page_token")
        ):
            kwargs["pageToken"] = page_token
        elif ingest_manner == IngestManner.OLDEST_FIRST:
            state.pop("page_token", None)
            state.pop(LATEST_FIRST_HIGH_WATER_KEY, None)
        seen_page_tokens = {page_token} if page_token else set()
        pages_fetched = 0
        continuation_token = (
            state.get("es_pending_next_page_token") if pending_ids else None
        )

        while not pending_ids:
            if ingest_manner == IngestManner.LATEST_FIRST:
                remaining = max_emails - len(messages)
                if remaining <= 0:
                    break
                kwargs["maxResults"] = min(remaining, 500)
            pages_fetched += 1
            if pages_fetched > MAX_POLL_PAGES:
                raise ActionFailure(
                    f"Gmail polling exceeded the safety limit of {MAX_POLL_PAGES} pages"
                )
            search_response = service.users().messages().list(**kwargs).execute()
            page_messages = search_response.get("messages", [])
            if checkpoint_per_email:
                page_messages = [
                    item
                    for item in page_messages
                    if item["id"] not in processed_message_ids
                    and item["id"] not in skipped_ids
                ]
            if ingest_manner == IngestManner.LATEST_FIRST:
                page_messages = page_messages[: max_emails - len(messages)]
            messages.extend(page_messages)
            logger.progress(
                f"Fetched {len(page_messages)} messages, total so far: {len(messages)}"
            )

            if not (next_page_token := search_response.get("nextPageToken")):
                break
            if next_page_token in seen_page_tokens:
                raise ActionFailure("Gmail polling returned a repeated page token")
            seen_page_tokens.add(next_page_token)
            if (
                ingest_manner == IngestManner.LATEST_FIRST
                and len(messages) >= max_emails
            ):
                continuation_token = next_page_token
                break
            # Keep only a rolling window to avoid unbounded memory growth;
            # we'll take the tail (oldest = last returned) after pagination.
            if (
                ingest_manner == IngestManner.OLDEST_FIRST
                and len(messages) > max_emails
            ):
                messages = messages[-max_emails:]
            kwargs["pageToken"] = next_page_token
        logger.progress(f"Found {len(messages)} total messages")

        if not pending_ids:
            if ingest_manner == IngestManner.OLDEST_FIRST:
                messages = messages[-max_emails:]
            else:
                messages = messages[:max_emails]

        for position, message_info in enumerate(messages):
            if checkpoint_per_email and position >= max_emails:
                break
            message_id = message_info["id"]
            if checkpoint_per_email:
                processed_message_ids = state.get("processed_message_ids", [])
            if message_id in processed_message_ids or message_id in skipped_ids:
                logger.debug(f"Skipping already-processed message {message_id}")
                continue
            logger.debug(f"Fetching message {message_id}")
            if checkpoint_per_email:
                remaining = [item["id"] for item in messages[position + 1 :]]
                if remaining:
                    state["es_pending_message_ids"] = remaining
                    state["es_pending_next_page_token"] = continuation_token
                else:
                    state.pop("es_pending_message_ids", None)
                    state.pop("es_pending_next_page_token", None)
                    if ingest_manner == IngestManner.LATEST_FIRST:
                        if continuation_token:
                            state["page_token"] = continuation_token
                        else:
                            state.pop("page_token", None)

            full_message = {}
            stage = "fetch"
            try:
                full_message = (
                    service.users()
                    .messages()
                    .get(userId=self.login_email, id=message_id, format="raw")
                    .execute()
                )
                if not (raw_b64 := full_message.get("raw")):
                    if checkpoint_per_email:
                        raise ValueError("Missing raw email")
                    logger.warning(
                        f"Message {message_id} has no raw content despite format='raw'; skipping"
                    )
                    continue
                stage = "decode"
                raw_email_bytes = base64.urlsafe_b64decode(raw_b64.encode("utf-8"))
                stage = "parse"
                parsed = extract_email_data(
                    raw_email_bytes,
                    email_id=message_id,
                    include_attachment_content=self.extract_attachments
                    or force_extract_iocs,
                )
                stage = "extract_iocs"
                extracted_ips, extracted_urls, extracted_domains, extracted_hashes = (
                    self._extract_iocs(parsed, force_extract_iocs)
                )
                if self.auto_reply:
                    self._auto_reply(parsed)
                if self.forwarding_address:
                    self._forward_email(parsed)
            except Exception as error:
                if not checkpoint_per_email:
                    raise
                logger.warning(
                    "Skipping ES email %s at %s: %s",
                    message_id,
                    stage,
                    _email_failure_reason(error),
                )
                # Without metadata there is no timestamp to move beyond. Keep
                # the skipped identity durably, not only in the bounded ID cache.
                if not full_message.get("internalDate"):
                    skipped_ids.add(message_id)
                    state["es_skipped_message_ids"] = sorted(skipped_ids)
                _checkpoint_es_email(state, message_id, full_message, ingest_manner)
                continue

            yield ExtractedEmail(
                message_id,
                parsed,
                full_message,
                extracted_ips,
                extracted_urls,
                extracted_domains,
                extracted_hashes,
            )

        if ingest_manner == IngestManner.LATEST_FIRST and (
            not checkpoint_per_email or not state.get("es_pending_message_ids")
        ):
            if continuation_token:
                state["page_token"] = continuation_token
            else:
                state.pop("page_token", None)


def _commit_poll_checkpoint(
    ingest_state: dict, ingest_manner: IngestManner, max_email_epoch: int
) -> None:
    """Commit a checkpoint without stranding a latest-first continuation."""
    if ingest_manner == IngestManner.LATEST_FIRST:
        high_water = max(
            int(ingest_state.get(LATEST_FIRST_HIGH_WATER_KEY, 0)), max_email_epoch
        )
        if ingest_state.get("page_token"):
            if high_water:
                ingest_state[LATEST_FIRST_HIGH_WATER_KEY] = high_water
            return
        if high_water:
            ingest_state["last_email_epoch"] = high_water
        ingest_state.pop(LATEST_FIRST_HIGH_WATER_KEY, None)
        return

    if max_email_epoch:
        ingest_state["last_email_epoch"] = max_email_epoch


def _extract_address(header_value: str | None) -> str | None:
    """Extract the bare email address from an RFC 5322 From header."""
    if not header_value:
        return None
    _, addr = parseaddr(header_value)
    return addr or None


def _format_date_fallback(date_header: str | None) -> str:
    """Format an RFC 5322 date header as 'YYYY-MM-DD HH:mm UTC', falling back to now."""
    if date_header:
        try:
            dt = parsedate_to_datetime(date_header)
            return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
        except (ValueError, TypeError):
            pass
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")


def _extract_inner_email(
    parsed: RFC5322EmailData,
) -> tuple[RFC5322EmailData, int] | None:
    """Return the first .eml/.msg attachment parsed as an email, plus its index.

    Returns None if no such attachment exists or all candidates fail to parse.
    """
    for i, att in enumerate(parsed.attachments):
        if att.content is None:
            continue
        lower_name = (att.filename or "").lower()
        if not (lower_name.endswith(".eml") or lower_name.endswith(".msg")):
            continue
        try:
            inner = extract_email_data(att.content, include_attachment_content=False)
            return inner, i
        except Exception as error:
            logger.warning(
                "Inner email attachment %s could not be parsed: %s",
                i,
                _email_failure_reason(error),
            )
    return None


app = App(
    name="G Suite for GMail",
    app_type="email",
    logo="logo_google.svg",
    logo_dark="logo_google_dark.svg",
    product_vendor="Google",
    product_name="GMail",
    publisher="Splunk",
    appid="9c73f233-2c4a-406a-855e-41d8d2497d0e",
    fips_compliant=True,
    asset_cls=Asset,
)


@app.on_poll()
def on_poll(
    params: OnPollParams,
    soar: SOARClient,
    asset: Asset,
) -> Iterator[Container | Artifact]:
    """
    Poll for new emails from Gmail and yield Container objects.
    """
    if not params.is_manual_poll() or not (max_emails := params.container_count):
        if not asset.ingest_state.get("last_email_epoch"):
            max_emails = asset.first_run_max_emails
        else:
            max_emails = asset.max_containers

    logger.debug(f"Polling for max {max_emails} containers")

    ingest_state = asset.ingest_state
    processed_message_ids = ingest_state.get("processed_message_ids", [])
    container_count = 0
    max_email_epoch = 0

    for email_obj in asset.fetch_and_parse_emails(max_emails=max_emails):
        artifacts = [
            {
                "run_automation": False,
                "name": "Email Artifact",
                "cef": {
                    "fromEmail": email_obj.parsed.headers.from_address or "",
                    "toEmail": email_obj.parsed.headers.to or "",
                    "emailHeaders": {
                        key.lower(): value
                        for key, value in email_obj.parsed.headers.raw_headers.items()
                    },
                    "emailId": email_obj.message_id,
                },
                "cef_types": {
                    "fromEmail": ["email"],
                    "toEmail": ["email"],
                    "emailId": ["gmail email id"],
                },
            },
        ]

        for ip in email_obj.extracted_ips:
            artifacts.append(
                {
                    "run_automation": False,
                    "name": "IP Artifact",
                    "cef": {"sourceAddress": ip},
                    "cef_types": {"sourceAddress": ["ip"]},
                }
            )

        for url in email_obj.extracted_urls:
            artifacts.append(
                {
                    "run_automation": False,
                    "name": "URL Artifact",
                    "cef": {"requestURL": url},
                    "cef_types": {"requestURL": ["url"]},
                }
            )

        for domain in email_obj.extracted_domains:
            artifacts.append(
                {
                    "run_automation": False,
                    "name": "Domain Artifact",
                    "cef": {"destinationDnsDomain": domain},
                    "cef_types": {"destinationDnsDomain": ["domain"]},
                }
            )

        for hash_val in email_obj.extracted_hashes:
            artifacts.append(
                {
                    "run_automation": False,
                    "name": "Hash Artifact",
                    "cef": {"fileHash": hash_val},
                    "cef_types": {"fileHash": ["hash"]},
                }
            )

        if artifacts:
            artifacts[-1]["run_automation"] = True

        subject = email_obj.parsed.headers.subject or "(No Subject)"
        from_addr = email_obj.parsed.headers.from_address or "(Unknown)"

        yield Container(
            source_data_identifier=email_obj.message_id,
            name=f"Email: {subject}",
            description=f"From: {from_addr}",
            artifacts=artifacts,
        )

        processed_message_ids.append(email_obj.message_id)
        if len(processed_message_ids) > 1000:
            processed_message_ids = processed_message_ids[-1000:]
        internal_date_ms = int(email_obj.full_message.get("internalDate", "0"))
        max_email_epoch = max(max_email_epoch, internal_date_ms // 1000)
        container_count += 1

    ingest_state["processed_message_ids"] = processed_message_ids
    _commit_poll_checkpoint(
        ingest_state, IngestManner(asset.ingest_manner), max_email_epoch
    )
    logger.progress(f"Poll complete. Created {container_count} containers.")


def _checkpoint_es_email(
    state: dict, message_id: str, full_message: dict, ingest_manner: IngestManner
) -> int:
    """Retain processed IDs and advance past successful or skipped messages."""
    processed = list(state.get("processed_message_ids", []))
    if message_id not in processed:
        processed.append(message_id)
    state["processed_message_ids"] = processed[-1000:]
    try:
        email_epoch = int(full_message.get("internalDate", "0")) // 1000
    except (ValueError, TypeError):
        email_epoch = 0
    high_water = max(
        int(state.get("es_pending_high_water", 0)),
        int(state.get(LATEST_FIRST_HIGH_WATER_KEY, 0)),
        int(state.get("last_email_epoch", 0)),
        email_epoch,
    )
    if state.get("es_pending_message_ids"):
        state["es_pending_high_water"] = high_water
    else:
        state.pop("es_pending_high_water", None)
        _commit_poll_checkpoint(state, ingest_manner, high_water)
    return high_water


def _build_es_finding(email_obj: ExtractedEmail) -> Finding:
    """Prepare one email before advancing its source checkpoint."""
    parsed = email_obj.parsed
    inner_result = _extract_inner_email(parsed)

    # Build finding title
    sender = (
        _extract_address(parsed.headers.from_address)
        or parsed.headers.from_address
        or "Unknown sender"
    )
    if inner_result is not None:
        inner_email, inner_att_index = inner_result
        original_sender = (
            _extract_address(inner_email.headers.from_address)
            or inner_email.headers.from_address
            or "Unknown sender"
        )
        inner_subject = inner_email.headers.subject
        if inner_subject:
            title = f"{sender} reported email from {original_sender} - {inner_subject}"
        else:
            date_str = _format_date_fallback(inner_email.headers.date)
            title = f"{sender} reported email from {original_sender} - No subject ({date_str})"
    else:
        outer_subject = parsed.headers.subject
        if outer_subject:
            title = f"{sender} reported email - {outer_subject}"
        else:
            date_str = _format_date_fallback(parsed.headers.date)
            title = f"{sender} reported email - No subject ({date_str})"
    if len(title) > 100:
        title = title[:97] + "..."

    # Build attachments list; insert inner EML right after the raw outer email
    attachments = [
        FindingAttachment(
            file_name=f"email_{email_obj.message_id}.eml",
            data=parsed.raw_email.encode("utf-8"),
            is_raw_email=True,
        ),
    ]
    email_attachments = []
    inner_att_finding = None

    for idx, att in enumerate(parsed.attachments):
        finding_att = None
        if att.content is not None:
            data = (
                att.content
                if isinstance(att.content, bytes)
                else att.content.encode("utf-8")
            )
            finding_att = FindingAttachment(
                file_name=att.filename,
                data=data,
                is_raw_email=False,
            )
        email_attachments.append(
            FindingEmailAttachment(
                filename=att.filename,
                filesize=att.size,
            )
        )
        if (
            inner_result is not None
            and idx == inner_att_index
            and finding_att is not None
        ):
            inner_att_finding = finding_att
        elif finding_att is not None:
            attachments.append(finding_att)

    if inner_att_finding is not None:
        attachments.insert(1, inner_att_finding)

    # Build FindingEmail; use inner email data and populate reporter when forwarded
    if inner_result is not None:
        inner_email_attachments = [
            FindingEmailAttachment(
                filename=att.filename,
                filesize=att.size,
            )
            for att in inner_email.attachments
        ]
        reporter = FindingEmailReporter(
            from_=sender,
            to=parsed.headers.to,
            cc=parsed.headers.cc,
            bcc=parsed.headers.bcc,
            subject=parsed.headers.subject,
            message_id=parsed.headers.message_id,
            id=email_obj.message_id,
            body=(parsed.body.plain_text or parsed.body.html or None),
            date=parsed.headers.date,
        )
        finding_email = FindingEmail(
            headers=asdict(inner_email.headers),
            body=(inner_email.body.plain_text or inner_email.body.html or None),
            urls=inner_email.urls,
            attachments=inner_email_attachments,
            reporter=reporter,
        )
    else:
        finding_email = FindingEmail(
            headers=asdict(parsed.headers),
            body=(parsed.body.plain_text or parsed.body.html or None),
            urls=parsed.urls,
            attachments=email_attachments,
        )

    return Finding(
        rule_title=title,
        attachments=attachments,
        email=finding_email,
    )


@app.on_es_poll()
@diagnose_es_poll(_setup_reason)
def on_es_poll(
    params: OnESPollParams, soar: SOARClient, asset: Asset
) -> Generator[Finding, int | None]:
    """
    Poll for new emails and yield Finding objects for ES ingestion.
    """
    if not params.is_manual_poll() or not (max_emails := params.container_count):
        if not asset.ingest_state.get("last_email_epoch"):
            max_emails = asset.first_run_max_emails
        else:
            max_emails = asset.max_containers

    ingest_state = asset.ingest_state
    findings_count = 0
    max_email_epoch = max(
        int(ingest_state.get("es_pending_high_water", 0)),
        int(ingest_state.get(LATEST_FIRST_HIGH_WATER_KEY, 0)),
        int(ingest_state.get("last_email_epoch", 0)),
    )

    for email_obj in asset.fetch_and_parse_emails(
        max_emails=max_emails, force_extract_iocs=True, checkpoint_per_email=True
    ):
        finding = None
        try:
            finding = _build_es_finding(email_obj)
        except Exception as error:
            logger.warning(
                "Skipping ES email %s at build: %s",
                email_obj.message_id,
                _email_failure_reason(error),
            )
        max_email_epoch = _checkpoint_es_email(
            ingest_state,
            email_obj.message_id,
            email_obj.full_message,
            IngestManner(asset.ingest_manner),
        )
        if finding is not None:
            findings_count += 1
            finding.source_record_id = json.dumps(
                [asset.login_email.lower(), email_obj.message_id]
            )
            yield finding

    if not ingest_state.get("es_pending_message_ids"):
        _commit_poll_checkpoint(
            ingest_state,
            IngestManner(asset.ingest_manner),
            max(
                max_email_epoch,
                int(ingest_state.get("last_email_epoch", 0)),
                int(ingest_state.get(LATEST_FIRST_HIGH_WATER_KEY, 0)),
            ),
        )
    logger.progress(f"ES Poll complete. Prepared {findings_count} findings.")


@app.test_connectivity()
def test_connectivity(soar: SOARClient, asset: Asset) -> None:
    """
    Test connectivity to Google Workspace.

    Verifies that the service account credentials are valid and can access
    the configured domain.
    """
    logger.progress("Testing service account credentials...")

    # Build the service
    builder = GoogleServiceBuilder(asset.key_json)
    service = builder.build_service(
        "admin",
        "directory_v1",
        [ADMIN_DIRECTORY_SCOPE],
        delegated_user=asset.login_email,
    )

    logger.progress("Retrieving domain users to verify domain access...")

    # Test by listing a single user to verify domain access
    try:
        service.users().list(
            domain=asset.login_email.split("@")[1], maxResults=1
        ).execute()
        logger.progress("Test connectivity passed")
    except Exception as e:
        raise ActionFailure(f"Test connectivity failed: {e}") from e


# Register all other actions from their modules
app.register_action(
    "actions.get_user.get_user",
    view_handler=render_get_user_view,
    view_template="get_user.html",
    read_only=True,
)
app.register_action(
    "actions.get_users.list_users",
    view_handler=render_list_users_view,
    view_template="list_users.html",
    read_only=True,
)
app.register_action(
    "actions.run_query.run_query",
    render_as="table",
    summary_type=RunQuerySummary,
    read_only=True,
)
app.register_action(
    "actions.delete_email.delete_email",
    render_as="table",
    summary_type=DeleteEmailSummary,
    read_only=False,
)
app.register_action(
    "actions.get_email.get_email",
    view_handler=render_get_email_view,
    view_template="get_email.html",
    read_only=True,
)
app.register_action("actions.send_email.send_email", render_as="table", read_only=False)
app.register_action(
    "actions.trash_email.trash_email",
    render_as="table",
    summary_type=TrashEmailSummary,
    read_only=False,
)
app.register_action(
    "actions.untrash_email.untrash_email",
    render_as="table",
    summary_type=UntrashEmailSummary,
    read_only=False,
)
app.register_action(
    "actions.add_label.add_label",
    render_as="table",
    summary_type=AddLabelSummary,
    read_only=False,
)

from .actions import make_request  # noqa: F401


if __name__ == "__main__":
    app.cli()
