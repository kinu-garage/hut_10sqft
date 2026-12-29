# Copyright 2026 Kinu Garage Inc.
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

"""Automated, priority-ordered Google Drive file sorter with Gemini classification."""

from __future__ import annotations

import argparse
import contextlib
from dataclasses import dataclass, field
from datetime import datetime
import io
import json
import logging
import math
import os
import re
import sys
import time
from typing import Any, Callable, Iterator, NoReturn, Protocol, Sequence
import urllib.error
import urllib.request
import warnings
from zoneinfo import ZoneInfo

import yaml

EASTERN_TZ = ZoneInfo("America/New_York")
FOLDER_MIME = "application/vnd.google-apps.folder"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
IGNORED_MIMES = frozenset({FOLDER_MIME, SHORTCUT_MIME})
GDOC_MIME = "application/vnd.google-apps.document"
GSHEET_MIME = "application/vnd.google-apps.spreadsheet"
PDF_MIME = "application/pdf"
IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp"}
SUPPORTED_TEXT_MIMES = frozenset({"application/json", "application/csv"})
MAX_MULTIMODAL_BYTES = 15 * 1024 * 1024
MIN_PDF_TEXT_CHARS = 40
DEFAULT_GEMINI_MODELS: tuple[str, ...] = (
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
)
DEFAULT_GEMINI_TIMEOUT_SEC = 90.0
DEFAULT_GEMINI_TRANSIENT_RETRIES = 2
DEFAULT_GEMINI_RETRY_BACKOFF_SEC = 2.0
DEFAULT_GEMINI_REQUEST_INTERVAL_SEC = 1.0
FATAL_AUTH_STATUS_CODES = frozenset({401, 403})
FALLBACK_STATUS_CODES = frozenset({404, 429})
TRANSIENT_STATUS_CODES = frozenset({503})
FATAL_API_STATUS_CODES = frozenset({401, 403, 404})

LOGGER = logging.getLogger("drive_sorter")


class SanitizedSorterError(RuntimeError):
    """Exception whose message is guaranteed not to contain document text."""


class ClassificationError(SanitizedSorterError):
    """Raised when the LLM classifier returns an empty or invalid response."""


class FatalClassifierError(SanitizedSorterError):
    """Raised on non-recoverable LLM API errors (e.g., invalid key or model)."""


class ContentExtractionError(SanitizedSorterError):
    """Raised when extracting content from a file fails."""


class DriveClient(Protocol):
    """Minimal Google Drive operations used by the sorter."""

    def list_files(self, folder_id: str) -> list[dict[str, Any]]: ...

    def download_bytes(self, file_id: str) -> bytes: ...

    def export_text(self, file_id: str, mime_type: str) -> str: ...

    def get_folder_metadata(self, folder_id: str) -> dict[str, Any]: ...

    def find_subfolder(self, parent_id: str, name: str) -> dict[str, Any] | None: ...

    def create_subfolder(self, parent_id: str, name: str) -> dict[str, Any]: ...

    def move_file(
        self, file_id: str, add_parent_id: str, remove_parent_ids: list[str]
    ) -> dict[str, Any]: ...


class ClassifierClient(Protocol):
    """Minimal Gemini classification and OCR operations used by the sorter."""

    def extract_text_from_bytes(
        self, data: bytes, mime_type: str, filename: str
    ) -> str: ...

    def classify(
        self,
        *,
        filename: str,
        text: str,
        prompt: str,
        raw_bytes: bytes | None = None,
        mime_type: str | None = None,
    ) -> tuple[bool, str]: ...


@dataclass
class Rule:
    """Single routing rule loaded from YAML configuration."""

    rule_id: str
    rule_type: str  # "llm_classifier" | "text_match" | "hybrid_match"
    target_folder_id: str
    report_section: str = "filed"  # "action_required" | "other_parties" | "filed"
    prompt: str = ""
    patterns: list[str] = field(default_factory=list)
    regex_patterns: list[str] = field(default_factory=list)
    subfolder_mode: str = "none"  # "none" | "current_year"
    target_folder_name: str = ""


@dataclass(frozen=True)
class ExtractedContent:
    """Result of extracting content from a Drive file."""

    text: str
    raw_bytes: bytes | None = None
    unexamined_reason: str = ""


@dataclass
class MatchDecision:
    """Outcome of evaluating a single Drive file against the ordered rules."""

    file_id: str
    filename: str
    file_url: str
    matched_rule: Rule | None = None
    destination_folder_id: str = ""
    destination_folder_name: str = ""
    destination_folder_url: str = ""
    reason: str = ""
    moved: bool = False
    error: str = ""


class GoogleDriveAdapter:
    """Google Drive v3 API implementation backed by a Service Account."""

    def __init__(self, service: Any) -> None:
        self._service = service
        self._folder_cache: dict[str, dict[str, Any]] = {}

    @classmethod
    def from_env(cls, key_value: str) -> GoogleDriveAdapter:
        from google.oauth2 import service_account
        from googleapiclient.discovery import build

        raw_key = key_value.strip()
        if raw_key.startswith("{"):
            info = json.loads(raw_key)
        else:
            with open(raw_key, encoding="utf-8") as handle:
                info = json.load(handle)

        creds = service_account.Credentials.from_service_account_info(
            info,
            scopes=["https://www.googleapis.com/auth/drive"],
        )
        service = build("drive", "v3", credentials=creds, cache_discovery=False)
        return cls(service)

    def list_files(self, folder_id: str) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        page_token: str | None = None
        query = (
            f"'{folder_id}' in parents and trashed = false "
            f"and mimeType != '{FOLDER_MIME}' "
            f"and mimeType != '{SHORTCUT_MIME}'"
        )
        while True:
            resp = (
                self._service.files()
                .list(
                    q=query,
                    fields=(
                        "nextPageToken, "
                        "files(id, name, mimeType, size, webViewLink, parents)"
                    ),
                    pageSize=100,
                    pageToken=page_token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )
            results.extend(resp.get("files", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return results

    def _download_request(self, request: Any) -> bytes:
        from googleapiclient.http import MediaIoBaseDownload

        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        return buf.getvalue()

    def download_bytes(self, file_id: str) -> bytes:
        request = self._service.files().get_media(
            fileId=file_id, supportsAllDrives=True
        )
        return self._download_request(request)

    def export_text(self, file_id: str, mime_type: str) -> str:
        request = self._service.files().export_media(
            fileId=file_id, mimeType=mime_type
        )
        return self._download_request(request).decode("utf-8", errors="replace")

    def get_folder_metadata(self, folder_id: str) -> dict[str, Any]:
        if folder_id in self._folder_cache:
            return self._folder_cache[folder_id]
        meta = (
            self._service.files()
            .get(
                fileId=folder_id,
                fields="id, name, webViewLink",
                supportsAllDrives=True,
            )
            .execute()
        )
        self._folder_cache[folder_id] = meta
        return meta

    def find_subfolder(self, parent_id: str, name: str) -> dict[str, Any] | None:
        safe_name = name.replace("'", "\\'")
        query = (
            f"'{parent_id}' in parents and name = '{safe_name}' "
            f"and mimeType = '{FOLDER_MIME}' and trashed = false"
        )
        resp = (
            self._service.files()
            .list(
                q=query,
                fields="files(id, name, webViewLink)",
                pageSize=5,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        matches = resp.get("files", [])
        if matches:
            self._folder_cache[matches[0]["id"]] = matches[0]
            return matches[0]
        return None

    def create_subfolder(self, parent_id: str, name: str) -> dict[str, Any]:
        body = {
            "name": name,
            "mimeType": FOLDER_MIME,
            "parents": [parent_id],
        }
        created = (
            self._service.files()
            .create(
                body=body,
                fields="id, name, webViewLink",
                supportsAllDrives=True,
            )
            .execute()
        )
        self._folder_cache[created["id"]] = created
        return created

    def move_file(
        self, file_id: str, add_parent_id: str, remove_parent_ids: list[str]
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "fileId": file_id,
            "addParents": add_parent_id,
            "fields": "id, parents, webViewLink",
            "supportsAllDrives": True,
        }
        if remove_parent_ids:
            kwargs["removeParents"] = ",".join(remove_parent_ids)
        return self._service.files().update(**kwargs).execute()


def _extract_http_status_code(exc: Exception) -> int | None:
    """Return integer HTTP status code from SDK exceptions when present."""
    code = getattr(exc, "code", None)
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    return None


def parse_model_list(raw: str | None) -> list[str]:
    """Parse a comma-separated list of model IDs, preserving order without duplicates."""
    if not raw:
        return []
    result: list[str] = []
    for item in raw.split(","):
        cleaned = item.strip()
        if cleaned and cleaned not in result:
            result.append(cleaned)
    return result


def _validate_gemini_options(
    timeout_seconds: float | None,
    max_transient_retries: int,
    retry_backoff_seconds: float,
    request_interval_seconds: float,
) -> None:
    """Validate numeric GeminiAdapter options, rejecting non-finite floats."""
    if timeout_seconds is not None and (
        not math.isfinite(timeout_seconds) or timeout_seconds <= 0
    ):
        raise ValueError("timeout_seconds must be a finite number > 0 or None")
    if max_transient_retries < 0:
        raise ValueError("max_transient_retries must be >= 0")
    if not math.isfinite(retry_backoff_seconds) or retry_backoff_seconds < 0:
        raise ValueError("retry_backoff_seconds must be a finite number >= 0")
    if not math.isfinite(request_interval_seconds) or request_interval_seconds < 0:
        raise ValueError("request_interval_seconds must be a finite number >= 0")


class GeminiAdapter:
    """Google Gemini API wrapper using google-genai with structured JSON outputs."""

    def __init__(
        self,
        api_key: str,
        models: Sequence[str] | str = DEFAULT_GEMINI_MODELS,
        *,
        timeout_seconds: float | None = DEFAULT_GEMINI_TIMEOUT_SEC,
        max_transient_retries: int = DEFAULT_GEMINI_TRANSIENT_RETRIES,
        retry_backoff_seconds: float = DEFAULT_GEMINI_RETRY_BACKOFF_SEC,
        request_interval_seconds: float = DEFAULT_GEMINI_REQUEST_INTERVAL_SEC,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        from google import genai

        if isinstance(models, str):
            candidates = parse_model_list(models)
        else:
            candidates = []
            for raw_name in models:
                cleaned = (raw_name or "").strip()
                if cleaned and cleaned not in candidates:
                    candidates.append(cleaned)
        if not candidates:
            raise ValueError("At least one non-empty Gemini model must be specified")
        _validate_gemini_options(
            timeout_seconds,
            max_transient_retries,
            retry_backoff_seconds,
            request_interval_seconds,
        )

        client_kwargs: dict[str, Any] = {"api_key": api_key}
        if timeout_seconds is not None:
            from google.genai import types

            client_kwargs["http_options"] = types.HttpOptions(
                timeout=int(round(timeout_seconds * 1000))
            )
        self._client = genai.Client(**client_kwargs)
        self._models = candidates
        self._model_index = 0
        self._model = self._models[0]
        self._max_transient_retries = max_transient_retries
        self._retry_backoff_seconds = retry_backoff_seconds
        self._request_interval_seconds = request_interval_seconds
        self._sleep = sleep_fn
        self._last_request_monotonic: float | None = None

    @property
    def active_model(self) -> str:
        """Return the model currently active for Gemini API requests."""
        return self._model

    def _pace_request(self) -> None:
        if (
            self._request_interval_seconds > 0
            and self._last_request_monotonic is not None
        ):
            elapsed = time.monotonic() - self._last_request_monotonic
            remaining = self._request_interval_seconds - elapsed
            if remaining > 0:
                self._sleep(remaining)
        self._last_request_monotonic = time.monotonic()

    def _try_switch_fallback(self, current_model: str, code: int) -> bool:
        if self._model_index + 1 >= len(self._models):
            return False
        self._model_index += 1
        self._model = self._models[self._model_index]
        LOGGER.warning(
            "Gemini model '%s' returned HTTP %d; switching to fallback model '%s'",
            current_model,
            code,
            self._model,
        )
        return True

    def _raise_exhausted_fallback_error(
        self, current_model: str, code: int
    ) -> NoReturn:
        if code == 429:
            exhausted = ", ".join(self._models)
            raise FatalClassifierError(
                "Gemini API returned HTTP 429; all configured models "
                f"exhausted ({exhausted})"
            ) from None
        raise FatalClassifierError(
            f"Gemini API returned HTTP {code} for model '{current_model}' "
            "(verify GEMINI_API_KEY and GEMINI_MODELS)"
        ) from None

    def _handle_api_error(
        self,
        exc: Exception,
        current_model: str,
        transient_attempt: int,
    ) -> int:
        """Handle an exception from generate_content; return next transient_attempt or raise."""
        code = _extract_http_status_code(exc)
        if code in FATAL_AUTH_STATUS_CODES:
            raise FatalClassifierError(
                f"Gemini API returned HTTP {code} for model '{current_model}' "
                "(verify GEMINI_API_KEY)"
            ) from None
        if code in FALLBACK_STATUS_CODES:
            if self._try_switch_fallback(current_model, code):
                return 0
            self._raise_exhausted_fallback_error(current_model, code)
        if code in TRANSIENT_STATUS_CODES:
            if transient_attempt < self._max_transient_retries:
                delay = self._retry_backoff_seconds * (2**transient_attempt)
                next_attempt = transient_attempt + 1
                LOGGER.warning(
                    "Gemini model '%s' returned HTTP %d (attempt %d/%d); "
                    "retrying in %.1fs",
                    current_model,
                    code,
                    next_attempt,
                    self._max_transient_retries,
                    delay,
                )
                if delay > 0:
                    self._sleep(delay)
                return next_attempt
            if self._try_switch_fallback(current_model, code):
                return 0
            raise ClassificationError(
                f"Gemini API returned HTTP {code} for model '{current_model}'"
            ) from None
        if code is not None:
            raise ClassificationError(
                f"Gemini API returned HTTP {code} for model '{current_model}'"
            ) from None
        raise exc

    def _generate_content(self, **kwargs: Any) -> Any:
        transient_attempt = 0
        while True:
            current_model = self._models[self._model_index]
            self._model = current_model
            try:
                self._pace_request()
                return self._client.models.generate_content(
                    model=current_model,
                    **kwargs,
                )
            except Exception as exc:
                transient_attempt = self._handle_api_error(
                    exc, current_model, transient_attempt
                )

    def extract_text_from_bytes(
        self, data: bytes, mime_type: str, filename: str
    ) -> str:
        from google.genai import types

        if not data or len(data) > MAX_MULTIMODAL_BYTES:
            return ""
        part = types.Part.from_bytes(data=data, mime_type=mime_type)
        prompt = (
            f"Extract all readable text verbatim from this document ({filename}). "
            "Return only the extracted text without commentary."
        )
        response = self._generate_content(contents=[prompt, part])
        return (response.text or "").strip()

    def classify(
        self,
        *,
        filename: str,
        text: str,
        prompt: str,
        raw_bytes: bytes | None = None,
        mime_type: str | None = None,
    ) -> tuple[bool, str]:
        from google.genai import types

        instruction = (
            f"{prompt.strip()}\n\n"
            'Respond strictly as JSON with schema {"match": boolean, "reason": string}. '
            "Keep reason brief (under 25 words) without quoting private numbers or secrets.\n\n"
            f"Filename: {filename}\n"
            f"Extracted text:\n{text[:15000]}"
        )
        contents: list[Any] = [instruction]
        if (
            raw_bytes
            and mime_type
            and len(raw_bytes) <= MAX_MULTIMODAL_BYTES
            and len(text.strip()) < MIN_PDF_TEXT_CHARS
        ):
            contents.append(types.Part.from_bytes(data=raw_bytes, mime_type=mime_type))

        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.0,
        )
        response = self._generate_content(contents=contents, config=config)
        return parse_classifier_response(response.text)


def parse_classifier_response(raw_text: str | None) -> tuple[bool, str]:
    """Validate and parse strict JSON output {"match": bool, "reason": str}."""
    if raw_text is None or not raw_text.strip():
        raise ClassificationError("classifier returned empty response")
    try:
        parsed = json.loads(raw_text.strip())
    except json.JSONDecodeError:
        raise ClassificationError("classifier returned invalid JSON") from None
    if not isinstance(parsed, dict) or "match" not in parsed:
        raise ClassificationError(
            "classifier response must be a JSON object with a boolean 'match' field"
        )
    match_val = parsed["match"]
    if not isinstance(match_val, bool):
        raise ClassificationError(
            "classifier response must be a JSON object with a boolean 'match' field"
        )
    reason_raw = parsed.get("reason", "")
    reason = reason_raw[:120] if isinstance(reason_raw, str) else ""
    return match_val, reason


def _parse_pattern_list(item: dict[str, Any], field_name: str, rule_id: str) -> list[str]:
    """Validate an optional pattern list field without iterating scalar strings."""
    raw_val = item.get(field_name)
    if raw_val is None:
        return []
    if not isinstance(raw_val, list) or not all(isinstance(el, str) for el in raw_val):
        raise ValueError(
            f"Rule '{rule_id}' field '{field_name}' must be a list of strings"
        )
    return list(raw_val)


def _sanitize_error(exc: Exception) -> str:
    """Return a safe error description that never leaks document or response text."""
    if isinstance(exc, SanitizedSorterError):
        return f"{type(exc).__name__}: {exc}"
    return f"{type(exc).__name__} during file processing"


def expand_env_vars(value: str) -> str:
    """Expand ${VAR} placeholders strictly; raise if an expected variable is missing."""
    pattern = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        resolved = os.environ.get(name, "").strip()
        if not resolved:
            raise ValueError(f"Required environment variable '{name}' is unset or empty")
        return resolved

    return pattern.sub(replace, value)


def load_rules(config_path: str) -> list[Rule]:
    """Load and validate ordered routing rules from a YAML file."""
    with open(config_path, encoding="utf-8") as handle:
        raw = yaml.safe_load(handle) or {}

    raw_rules = raw.get("rules", [])
    if not isinstance(raw_rules, list) or not raw_rules:
        raise ValueError(f"Config '{config_path}' must define a non-empty 'rules' list")

    rules: list[Rule] = []
    valid_types = {"llm_classifier", "text_match", "hybrid_match"}
    valid_sections = {"action_required", "other_parties", "filed"}
    valid_subfolders = {"none", "current_year"}

    for item in raw_rules:
        rule_id = str(item["id"])
        rule_type = str(item["type"])
        if rule_type not in valid_types:
            raise ValueError(f"Rule '{rule_id}' has unsupported type '{rule_type}'")
        report_section = str(item.get("report_section", "filed"))
        if report_section not in valid_sections:
            raise ValueError(
                f"Rule '{rule_id}' has invalid report_section '{report_section}'"
            )
        subfolder_mode = str(item.get("subfolder_mode", "none"))
        if subfolder_mode not in valid_subfolders:
            raise ValueError(
                f"Rule '{rule_id}' has invalid subfolder_mode '{subfolder_mode}'"
            )
        target_id = expand_env_vars(str(item["target_folder_id"]))
        patterns = _parse_pattern_list(item, "patterns", rule_id)
        regex_patterns = _parse_pattern_list(item, "regex_patterns", rule_id)
        rules.append(
            Rule(
                rule_id=rule_id,
                rule_type=rule_type,
                target_folder_id=target_id,
                report_section=report_section,
                prompt=str(item.get("prompt", "")),
                patterns=patterns,
                regex_patterns=regex_patterns,
                subfolder_mode=subfolder_mode,
                target_folder_name=str(item.get("target_folder_name", "")),
            )
        )
    return rules


@contextlib.contextmanager
def _suppress_pypdf_diagnostics() -> Iterator[None]:
    """Suppress pypdf logger output and warnings that may include PDF text."""
    pypdf_logger = logging.getLogger("pypdf")
    saved_root = (
        pypdf_logger.level,
        pypdf_logger.propagate,
        list(pypdf_logger.handlers),
        pypdf_logger.disabled,
    )
    saved_children: list[tuple[logging.Logger, bool, bool]] = []
    for name, obj in list(logging.Logger.manager.loggerDict.items()):
        if isinstance(obj, logging.Logger) and (
            name == "pypdf" or name.startswith("pypdf.")
        ):
            saved_children.append((obj, obj.disabled, obj.propagate))
            obj.disabled = True
            obj.propagate = False

    pypdf_logger.setLevel(logging.CRITICAL + 1)
    pypdf_logger.propagate = False
    pypdf_logger.handlers = [logging.NullHandler()]
    pypdf_logger.disabled = True

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            yield
    finally:
        pypdf_logger.setLevel(saved_root[0])
        pypdf_logger.propagate = saved_root[1]
        pypdf_logger.handlers = saved_root[2]
        pypdf_logger.disabled = saved_root[3]
        for child, prev_disabled, prev_propagate in saved_children:
            child.disabled = prev_disabled
            child.propagate = prev_propagate


def extract_pdf_text(data: bytes) -> str:
    """Extract text from PDF bytes using pypdf."""
    from pypdf import PdfReader

    try:
        with _suppress_pypdf_diagnostics():
            reader = PdfReader(io.BytesIO(data))
            chunks: list[str] = []
            for page in reader.pages:
                page_text = page.extract_text() or ""
                if page_text:
                    chunks.append(page_text)
            return "\n".join(chunks).strip()
    except Exception:
        raise ContentExtractionError("PDF text extraction failed") from None


def is_supported_mime_type(mime_type: str) -> bool:
    """Return True if extract_file_content examines content for this MIME type."""
    return (
        mime_type in {GDOC_MIME, GSHEET_MIME, PDF_MIME}
        or mime_type in IMAGE_MIMES
        or mime_type.startswith("text/")
        or mime_type in SUPPORTED_TEXT_MIMES
    )


def _extract_pdf_content(
    drive: DriveClient,
    classifier: ClassifierClient | None,
    file_id: str,
    filename: str,
) -> ExtractedContent:
    """
    Extract text from a PDF, falling back to OCR when content is sparse.

    Sparse text (for example, only a page number) does not show that a scanned
    page was examined, so whenever OCR cannot run the PDF is marked unexamined.
    Genuinely short text PDFs are conservatively marked as well.
    """
    raw_bytes = drive.download_bytes(file_id)
    text = extract_pdf_text(raw_bytes)
    if len("".join(text.split())) >= MIN_PDF_TEXT_CHARS:
        return ExtractedContent(text=text, raw_bytes=raw_bytes)

    if classifier is None:
        return ExtractedContent(
            text=text,
            raw_bytes=raw_bytes,
            unexamined_reason=(
                "scanned or sparse-text PDF requires Gemini OCR (content not examined)"
            ),
        )
    if not raw_bytes:
        return ExtractedContent(
            text=text,
            raw_bytes=raw_bytes,
            unexamined_reason="empty PDF (content not examined)",
        )
    if len(raw_bytes) > MAX_MULTIMODAL_BYTES:
        return ExtractedContent(
            text=text,
            raw_bytes=raw_bytes,
            unexamined_reason=(
                "PDF exceeds multimodal size limit for OCR (content not examined)"
            ),
        )

    ocr_text = classifier.extract_text_from_bytes(raw_bytes, PDF_MIME, filename)
    if ocr_text and ocr_text.strip():
        return ExtractedContent(text=ocr_text, raw_bytes=raw_bytes)
    return ExtractedContent(
        text=text,
        raw_bytes=raw_bytes,
        unexamined_reason=(
            "Gemini OCR returned no readable text for PDF (content not examined)"
        ),
    )


def _extract_image_content(
    drive: DriveClient,
    classifier: ClassifierClient | None,
    file_id: str,
    filename: str,
    mime_type: str,
) -> ExtractedContent:
    """Extract text from an image via Gemini OCR when available and within size limits."""
    raw_bytes = drive.download_bytes(file_id)
    if classifier is None:
        return ExtractedContent(
            text="",
            raw_bytes=raw_bytes,
            unexamined_reason=(
                f"image '{mime_type}' requires Gemini OCR (content not examined)"
            ),
        )
    if not raw_bytes:
        return ExtractedContent(
            text="",
            raw_bytes=raw_bytes,
            unexamined_reason=f"empty image '{mime_type}' (content not examined)",
        )
    if len(raw_bytes) > MAX_MULTIMODAL_BYTES:
        return ExtractedContent(
            text="",
            raw_bytes=raw_bytes,
            unexamined_reason=(
                f"image '{mime_type}' exceeds multimodal size limit "
                "(content not examined)"
            ),
        )
    ocr_text = classifier.extract_text_from_bytes(raw_bytes, mime_type, filename)
    if ocr_text and ocr_text.strip():
        return ExtractedContent(text=ocr_text, raw_bytes=raw_bytes)
    return ExtractedContent(
        text="",
        raw_bytes=raw_bytes,
        unexamined_reason=(
            f"Gemini OCR returned no readable text for image '{mime_type}' "
            "(content not examined)"
        ),
    )


def extract_file_content(
    drive: DriveClient,
    classifier: ClassifierClient | None,
    file_meta: dict[str, Any],
) -> ExtractedContent:
    """Extract text and optional raw bytes, flagging when content was not examined."""
    file_id = file_meta["id"]
    filename = file_meta.get("name", "")
    mime_type = file_meta.get("mimeType", "")

    if mime_type == GDOC_MIME:
        return ExtractedContent(text=drive.export_text(file_id, "text/plain"))
    if mime_type == GSHEET_MIME:
        return ExtractedContent(text=drive.export_text(file_id, "text/csv"))
    if mime_type == PDF_MIME:
        return _extract_pdf_content(drive, classifier, file_id, filename)
    if mime_type in IMAGE_MIMES:
        return _extract_image_content(drive, classifier, file_id, filename, mime_type)
    if mime_type.startswith("text/") or mime_type in SUPPORTED_TEXT_MIMES:
        raw_bytes = drive.download_bytes(file_id)
        return ExtractedContent(text=raw_bytes.decode("utf-8", errors="replace"))

    return ExtractedContent(
        text="",
        raw_bytes=None,
        unexamined_reason=(
            f"unsupported MIME type '{mime_type or 'unknown'}' "
            "(content not examined)"
        ),
    )


def deterministic_text_match(rule: Rule, filename: str, text: str) -> str | None:
    """Return match reason if any literal or regex pattern matches filename + text."""
    haystack = f"{filename}\n{text}"
    haystack_lower = haystack.lower()
    for literal in rule.patterns:
        if literal and literal.lower() in haystack_lower:
            return "matched configured keyword pattern"
    for pattern in rule.regex_patterns:
        if pattern and re.search(pattern, haystack, flags=re.IGNORECASE):
            return "matched configured regex pattern"
    return None


def evaluate_rule(
    rule: Rule,
    *,
    filename: str,
    text: str,
    raw_bytes: bytes | None,
    mime_type: str,
    classifier: ClassifierClient | None,
) -> tuple[bool, str]:
    """Evaluate a single rule against one file without mutating state."""
    if rule.rule_type == "text_match":
        hit = deterministic_text_match(rule, filename, text)
        return (hit is not None, hit or "")

    if rule.rule_type == "llm_classifier":
        if classifier is None:
            raise RuntimeError(
                f"Rule '{rule.rule_id}' requires Gemini classifier client"
            )
        return classifier.classify(
            filename=filename,
            text=text,
            prompt=rule.prompt,
            raw_bytes=raw_bytes,
            mime_type=mime_type,
        )

    if rule.rule_type == "hybrid_match":
        hit = deterministic_text_match(rule, filename, text)
        if hit is not None:
            return True, hit
        if classifier is None or not rule.prompt:
            return False, ""
        return classifier.classify(
            filename=filename,
            text=text,
            prompt=rule.prompt,
            raw_bytes=raw_bytes,
            mime_type=mime_type,
        )

    raise ValueError(f"Unsupported rule type: {rule.rule_type}")


def drive_link_for_file(file_id: str, web_view_link: str | None = None) -> str:
    return web_view_link or f"https://drive.google.com/file/d/{file_id}/view"


def drive_link_for_folder(folder_id: str, web_view_link: str | None = None) -> str:
    return web_view_link or f"https://drive.google.com/drive/folders/{folder_id}"


def resolve_destination_folder(
    drive: DriveClient,
    rule: Rule,
    *,
    tax_year: str,
    dry_run: bool,
) -> tuple[str, str, str]:
    """Resolve (folder_id, folder_name, folder_url), creating year subfolder if needed."""
    root_meta = drive.get_folder_metadata(rule.target_folder_id)
    root_name = rule.target_folder_name or root_meta.get("name", rule.target_folder_id)

    if rule.subfolder_mode != "current_year":
        return (
            rule.target_folder_id,
            root_name,
            drive_link_for_folder(rule.target_folder_id, root_meta.get("webViewLink")),
        )

    existing = drive.find_subfolder(rule.target_folder_id, tax_year)
    if existing:
        sub_id = existing["id"]
        sub_name = existing.get("name", tax_year)
        sub_url = drive_link_for_folder(sub_id, existing.get("webViewLink"))
        return sub_id, f"{root_name}/{sub_name}", sub_url

    if dry_run:
        return (
            f"{rule.target_folder_id}/{tax_year}",
            f"{root_name}/{tax_year} (would create)",
            drive_link_for_folder(rule.target_folder_id, root_meta.get("webViewLink")),
        )

    created = drive.create_subfolder(rule.target_folder_id, tax_year)
    sub_id = created["id"]
    return (
        sub_id,
        f"{root_name}/{created.get('name', tax_year)}",
        drive_link_for_folder(sub_id, created.get("webViewLink")),
    )


def _match_first_rule(
    rules: list[Rule],
    *,
    filename: str,
    text: str,
    raw_bytes: bytes | None,
    mime_type: str,
    classifier: ClassifierClient | None,
) -> tuple[Rule | None, str]:
    """Evaluate rules strictly top-to-bottom and return the first match."""
    for rule in rules:
        matched, why = evaluate_rule(
            rule,
            filename=filename,
            text=text,
            raw_bytes=raw_bytes,
            mime_type=mime_type,
            classifier=classifier,
        )
        if matched:
            return rule, why
    return None, ""


def _apply_folder_route(
    drive: DriveClient,
    *,
    decision: MatchDecision,
    file_meta: dict[str, Any],
    source_folder_id: str,
    dest_id: str,
    dest_name: str,
    dest_url: str,
    reason: str,
    route_tag: str,
    dry_run: bool,
) -> None:
    """Record destination metadata on decision and execute or log the Drive move."""
    decision.destination_folder_id = dest_id
    decision.destination_folder_name = dest_name
    decision.destination_folder_url = dest_url
    decision.reason = reason

    if dry_run:
        LOGGER.info(
            "DRY-RUN MOVE | file='%s' (%s) | %s | dest='%s' (%s)",
            decision.filename,
            decision.file_id,
            route_tag,
            dest_name,
            dest_id,
        )
        return

    parents = file_meta.get("parents") or [source_folder_id]
    drive.move_file(decision.file_id, dest_id, parents)
    decision.moved = True
    LOGGER.info(
        "MOVED | file='%s' (%s) | %s | dest='%s' (%s)",
        decision.filename,
        decision.file_id,
        route_tag,
        dest_name,
        dest_id,
    )


def process_files(
    *,
    drive: DriveClient,
    classifier: ClassifierClient | None,
    source_folder_id: str,
    rules: list[Rule],
    tax_year: str,
    dry_run: bool,
    max_files: int | None = None,
    unmatched_folder_id: str | None = None,
) -> list[MatchDecision]:
    """List files in source_folder_id, evaluate priority-ordered rules, and route."""
    if max_files is not None and max_files < 1:
        raise ValueError("max_files must be >= 1")
    normalized_unmatched_id = (unmatched_folder_id or "").strip()
    if normalized_unmatched_id and normalized_unmatched_id == source_folder_id:
        raise ValueError("unmatched_folder_id must differ from source_folder_id")

    files = drive.list_files(source_folder_id)
    filtered_files = [f for f in files if f.get("mimeType") not in IGNORED_MIMES]
    ignored_count = len(files) - len(filtered_files)
    if ignored_count:
        LOGGER.info(
            "Ignoring %d folder/shortcut item(s) in source folder %s",
            ignored_count,
            source_folder_id,
        )
    files = filtered_files
    LOGGER.info("Found %d file(s) in source folder %s", len(files), source_folder_id)
    if max_files is not None and len(files) > max_files:
        LOGGER.info(
            "Limiting run to first %d of %d file(s) (--max-files)",
            max_files,
            len(files),
        )
        files = files[:max_files]

    decisions: list[MatchDecision] = []
    for file_meta in files:
        file_id = file_meta["id"]
        filename = file_meta.get("name", file_id)
        mime_type = file_meta.get("mimeType", "")
        file_url = drive_link_for_file(file_id, file_meta.get("webViewLink"))
        decision = MatchDecision(file_id=file_id, filename=filename, file_url=file_url)

        try:
            extracted = extract_file_content(drive, classifier, file_meta)
            matched_rule, reason = _match_first_rule(
                rules,
                filename=filename,
                text=extracted.text,
                raw_bytes=extracted.raw_bytes,
                mime_type=mime_type,
                classifier=classifier,
            )

            if matched_rule is None:
                if extracted.unexamined_reason:
                    LOGGER.info(
                        "SKIPPED | file='%s' (%s) | %s",
                        filename,
                        file_id,
                        extracted.unexamined_reason,
                    )
                    decision.reason = extracted.unexamined_reason
                    decisions.append(decision)
                    continue

                if not normalized_unmatched_id:
                    LOGGER.info(
                        "SKIPPED | file='%s' (%s) | no rule matched", filename, file_id
                    )
                    decision.reason = "no rule matched"
                    decisions.append(decision)
                    continue

                unmatched_meta = drive.get_folder_metadata(normalized_unmatched_id)
                _apply_folder_route(
                    drive,
                    decision=decision,
                    file_meta=file_meta,
                    source_folder_id=source_folder_id,
                    dest_id=normalized_unmatched_id,
                    dest_name=unmatched_meta.get("name", normalized_unmatched_id),
                    dest_url=drive_link_for_folder(
                        normalized_unmatched_id, unmatched_meta.get("webViewLink")
                    ),
                    reason="no rule matched",
                    route_tag="unmatched",
                    dry_run=dry_run,
                )
                decisions.append(decision)
                continue

            dest_id, dest_name, dest_url = resolve_destination_folder(
                drive, matched_rule, tax_year=tax_year, dry_run=dry_run
            )
            decision.matched_rule = matched_rule
            _apply_folder_route(
                drive,
                decision=decision,
                file_meta=file_meta,
                source_folder_id=source_folder_id,
                dest_id=dest_id,
                dest_name=dest_name,
                dest_url=dest_url,
                reason=reason,
                route_tag=f"rule={matched_rule.rule_id}",
                dry_run=dry_run,
            )
        except FatalClassifierError as exc:
            decision.error = _sanitize_error(exc)
            LOGGER.error(
                "FATAL | file='%s' (%s) | %s — aborting remaining files",
                filename,
                file_id,
                decision.error,
            )
            decisions.append(decision)
            break
        except Exception as exc:
            decision.error = _sanitize_error(exc)
            LOGGER.error(
                "ERROR | file='%s' (%s) | %s", filename, file_id, decision.error
            )

        decisions.append(decision)

    return decisions


def format_report_markdown(
    decisions: list[MatchDecision],
    *,
    started_at: datetime,
    ended_at: datetime,
    dry_run: bool = False,
) -> str:
    """Format the final run report matching the required GitHub issue template."""
    start_str = started_at.astimezone(EASTERN_TZ).strftime("%Y/%m/%d %H:%M ET")
    end_str = ended_at.astimezone(EASTERN_TZ).strftime("%Y/%m/%d %H:%M ET")
    prefix = "[DRY-RUN] " if dry_run else ""

    action_items = [
        d
        for d in decisions
        if d.matched_rule
        and d.matched_rule.report_section == "action_required"
        and not d.error
    ]
    other_party_items = [
        d
        for d in decisions
        if d.matched_rule
        and d.matched_rule.report_section == "other_parties"
        and not d.error
    ]
    filed_items = [
        d
        for d in decisions
        if d.matched_rule
        and d.matched_rule.report_section == "filed"
        and not d.error
    ]
    skipped_items = [d for d in decisions if d.matched_rule is None and not d.error]
    error_items = [d for d in decisions if d.error]

    lines = [
        f"{prefix}Scanned Google Drive: started on {start_str}, ended on {end_str}",
        "",
        "1. Files requires action",
    ]
    if action_items:
        for d in action_items:
            lines.append(f"- [{d.filename}]({d.file_url})")
    else:
        lines.append("- (none)")

    lines.extend(["", "2. Mails in need of attention from other parties"])
    if other_party_items:
        for d in other_party_items:
            lines.append(
                f"- [{d.filename}]({d.file_url})  (moved to the "
                f"[{d.destination_folder_name}]({d.destination_folder_url}))"
            )
    else:
        lines.append("- (none)")

    if filed_items or skipped_items or error_items:
        lines.extend(["", "3. Other auto-filed / skipped"])
        for d in filed_items:
            assert d.matched_rule is not None
            lines.append(
                f"- [{d.filename}]({d.file_url})  (rule `{d.matched_rule.rule_id}` -> "
                f"[{d.destination_folder_name}]({d.destination_folder_url}))"
            )
        for d in skipped_items:
            if d.destination_folder_id:
                lines.append(
                    f"- [{d.filename}]({d.file_url})  (unmatched -> "
                    f"[{d.destination_folder_name}]({d.destination_folder_url}))"
                )
            elif d.reason and d.reason != "no rule matched":
                lines.append(f"- [{d.filename}]({d.file_url})  (skipped: {d.reason})")
            else:
                lines.append(f"- [{d.filename}]({d.file_url})  (skipped: unmatched)")
        for d in error_items:
            lines.append(f"- [{d.filename}]({d.file_url})  (error: {d.error})")

    return "\n".join(lines) + "\n"


def parse_github_issue_url(issue_url: str) -> tuple[str, str, int]:
    """Parse https://github.com/<owner>/<repo>/issues/<number>."""
    match = re.fullmatch(
        r"https://github\.com/([^/]+)/([^/]+)/issues/(\d+)/?",
        issue_url.strip(),
    )
    if not match:
        raise ValueError(f"Invalid GitHub issue URL: '{issue_url}'")
    return match.group(1), match.group(2), int(match.group(3))


def post_github_issue_comment(issue_url: str, token: str, body: str) -> str:
    """Post a Markdown comment on a GitHub issue and return the created comment URL."""
    owner, repo, number = parse_github_issue_url(issue_url)
    endpoint = f"https://api.github.com/repos/{owner}/{repo}/issues/{number}/comments"
    payload = json.dumps({"body": body}).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=payload,
        method="POST",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return str(data.get("html_url", endpoint))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"GitHub API {exc.code} posting comment: {detail}") from exc


def _positive_int(value: str) -> int:
    """Parse a strictly positive integer CLI argument."""
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"expected a positive integer, got '{value}'"
        ) from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError(
            f"expected a positive integer (>= 1), got {parsed}"
        )
    return parsed


def _positive_float(value: str) -> float:
    """Parse a strictly positive finite float CLI argument."""
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"expected a positive number, got '{value}'"
        ) from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError(
            f"expected a finite positive number (> 0), got '{value}'"
        )
    return parsed


def _non_negative_float(value: str) -> float:
    """Parse a non-negative finite float CLI argument."""
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"expected a non-negative number, got '{value}'"
        ) from exc
    if not math.isfinite(parsed) or parsed < 0:
        raise argparse.ArgumentTypeError(
            f"expected a finite non-negative number (>= 0), got '{value}'"
        )
    return parsed


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sort files in a Google Drive folder using priority rules and Gemini."
    )
    parser.add_argument(
        "--config",
        required=True,
        help="Path to YAML file defining priority-ordered sorting rules.",
    )
    parser.add_argument(
        "--source-folder-id",
        default=os.environ.get("SOURCE_FOLDER_ID", ""),
        help="Google Drive folder ID to scan (defaults to SOURCE_FOLDER_ID env var).",
    )
    parser.add_argument(
        "--tax-year",
        default="",
        help=(
            "Override year subfolder name for current_year rules "
            "(defaults to current ET year)."
        ),
    )
    default_models_csv = ",".join(DEFAULT_GEMINI_MODELS)
    parser.add_argument(
        "--gemini-models",
        default=os.environ.get("GEMINI_MODELS", default_models_csv),
        help=(
            "Ordered comma-separated Gemini model IDs (1st is primary; subsequent "
            "entries are fallbacks on HTTP 429/404 or persistent 503; defaults to "
            f"GEMINI_MODELS env var or '{default_models_csv}')."
        ),
    )
    raw_timeout = os.environ.get("GEMINI_TIMEOUT_SEC")
    default_timeout = (
        raw_timeout.strip()
        if raw_timeout is not None and raw_timeout.strip() != ""
        else DEFAULT_GEMINI_TIMEOUT_SEC
    )
    parser.add_argument(
        "--gemini-timeout",
        type=_positive_float,
        default=default_timeout,
        help=(
            "Per-request Gemini HTTP timeout in seconds (defaults to "
            f"GEMINI_TIMEOUT_SEC env var or {DEFAULT_GEMINI_TIMEOUT_SEC})."
        ),
    )
    raw_interval = os.environ.get("GEMINI_REQUEST_INTERVAL_SEC")
    default_interval = (
        raw_interval.strip()
        if raw_interval is not None and raw_interval.strip() != ""
        else DEFAULT_GEMINI_REQUEST_INTERVAL_SEC
    )
    parser.add_argument(
        "--gemini-request-interval",
        type=_non_negative_float,
        default=default_interval,
        help=(
            "Minimum seconds between consecutive Gemini requests (defaults to "
            "GEMINI_REQUEST_INTERVAL_SEC env var or "
            f"{DEFAULT_GEMINI_REQUEST_INTERVAL_SEC}; pass 0 to disable)."
        ),
    )
    parser.add_argument(
        "--report-issue-url",
        default=os.environ.get("REPORT_ISSUE_URL", ""),
        help="Optional GitHub issue URL where the run summary comment is posted.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate rules and log decisions without moving files or creating folders.",
    )
    parser.add_argument(
        "--post-report-on-dry-run",
        action="store_true",
        help="Also post the GitHub summary comment when --dry-run is active.",
    )
    parser.add_argument(
        "--max-files",
        type=_positive_int,
        default=None,
        help="Optional maximum number of files to process in a single run.",
    )
    parser.add_argument(
        "--unmatched-folder-id",
        default=os.environ.get("UNMATCHED_FOLDER_ID", ""),
        help=(
            "Optional Google Drive folder ID where successfully screened files "
            "matching no rule are moved (defaults to UNMATCHED_FOLDER_ID env var)."
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )
    if os.environ.get("GEMINI_MODEL", "").strip() and not os.environ.get(
        "GEMINI_MODELS", ""
    ).strip():
        LOGGER.warning(
            "GEMINI_MODEL is no longer supported and is ignored; set GEMINI_MODELS "
            "(or pass --gemini-models) instead."
        )
    args = build_arg_parser().parse_args(argv)

    source_folder_id = args.source_folder_id.strip()
    if not source_folder_id:
        LOGGER.error("SOURCE_FOLDER_ID (or --source-folder-id) is required.")
        return 2

    sa_key = os.environ.get("GDRIVE_SERVICE_ACCOUNT_KEY", "").strip()
    if not sa_key:
        LOGGER.error("GDRIVE_SERVICE_ACCOUNT_KEY environment variable is required.")
        return 2

    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    rules = load_rules(args.config)
    needs_gemini = any(r.rule_type in {"llm_classifier", "hybrid_match"} for r in rules)
    if needs_gemini and not gemini_key:
        LOGGER.error(
            "GEMINI_API_KEY environment variable is required for configured rules."
        )
        return 2

    gemini_models = parse_model_list(args.gemini_models)
    if gemini_key and not gemini_models:
        LOGGER.error(
            "GEMINI_MODELS (or --gemini-models) must contain at least one model ID."
        )
        return 2

    drive = GoogleDriveAdapter.from_env(sa_key)
    classifier = (
        GeminiAdapter(
            gemini_key,
            models=gemini_models,
            timeout_seconds=args.gemini_timeout,
            request_interval_seconds=args.gemini_request_interval,
        )
        if gemini_key
        else None
    )

    started_at = datetime.now(EASTERN_TZ)
    tax_year = args.tax_year.strip() or str(started_at.year)

    decisions = process_files(
        drive=drive,
        classifier=classifier,
        source_folder_id=source_folder_id,
        rules=rules,
        tax_year=tax_year,
        dry_run=args.dry_run,
        max_files=args.max_files,
        unmatched_folder_id=args.unmatched_folder_id.strip() or None,
    )
    ended_at = datetime.now(EASTERN_TZ)

    report = format_report_markdown(
        decisions,
        started_at=started_at,
        ended_at=ended_at,
        dry_run=args.dry_run,
    )
    print("\n--- RUN REPORT ---\n" + report)

    report_url = args.report_issue_url.strip()
    if report_url and (not args.dry_run or args.post_report_on_dry_run):
        gh_token = (
            os.environ.get("REPORT_GITHUB_TOKEN", "").strip()
            or os.environ.get("GITHUB_TOKEN", "").strip()
        )
        if not gh_token:
            LOGGER.error(
                "REPORT_ISSUE_URL is set, but neither REPORT_GITHUB_TOKEN "
                "nor GITHUB_TOKEN is set."
            )
            return 1
        comment_url = post_github_issue_comment(report_url, gh_token, report)
        LOGGER.info("Posted summary comment: %s", comment_url)

    errors = [d for d in decisions if d.error]
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
