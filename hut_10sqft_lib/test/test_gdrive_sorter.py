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

"""Unit tests for hut_10sqft_lib.gdrive_sorter."""

from __future__ import annotations

from datetime import datetime
import logging
import os
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
import warnings
from zoneinfo import ZoneInfo

from hut_10sqft_lib import gdrive_sorter


class FakeDrive:
    """In-memory fake Drive client recording write operations."""

    def __init__(self, files, folders=None, contents=None):
        self._files = files
        self._folders = folders or {}
        self._contents = contents or {}
        self.created_subfolders = []
        self.moves = []
        self.next_sub_id = 1

    def list_files(self, folder_id: str):
        return [f for f in self._files if folder_id in f.get("parents", [])]

    def download_bytes(self, file_id: str) -> bytes:
        return self._contents.get(file_id, b"")

    def export_text(self, file_id: str, mime_type: str) -> str:
        val = self._contents.get(file_id, b"")
        return val.decode("utf-8") if isinstance(val, bytes) else str(val)

    def get_folder_metadata(self, folder_id: str):
        return self._folders.get(
            folder_id,
            {
                "id": folder_id,
                "name": folder_id,
                "webViewLink": f"https://drive.google.com/drive/folders/{folder_id}",
            },
        )

    def find_subfolder(self, parent_id: str, name: str):
        for meta in self._folders.values():
            if parent_id in meta.get("parents", []) and meta.get("name") == name:
                return meta
        return None

    def create_subfolder(self, parent_id: str, name: str):
        new_id = f"sub_{self.next_sub_id}"
        self.next_sub_id += 1
        meta = {
            "id": new_id,
            "name": name,
            "parents": [parent_id],
            "webViewLink": f"https://drive.google.com/drive/folders/{new_id}",
        }
        self._folders[new_id] = meta
        self.created_subfolders.append((parent_id, name, new_id))
        return meta

    def move_file(self, file_id: str, add_parent_id: str, remove_parent_ids):
        self.moves.append((file_id, add_parent_id, list(remove_parent_ids)))
        return {"id": file_id, "parents": [add_parent_id]}


class FakeClassifier:
    """Deterministic fake Gemini classifier + OCR extractor."""

    def __init__(self, action_keywords=None, tax_keywords=None, ocr_map=None):
        self.action_keywords = [
            k.lower() for k in (action_keywords or ["bill due", "signature required"])
        ]
        self.tax_keywords = [
            k.lower() for k in (tax_keywords or ["annual tax return"])
        ]
        self.ocr_map = ocr_map or {}
        self.classify_calls = []

    def extract_text_from_bytes(
        self, data: bytes, mime_type: str, filename: str
    ) -> str:
        return self.ocr_map.get(filename, "")

    def classify(
        self, *, filename: str, text: str, prompt: str, raw_bytes=None, mime_type=None
    ):
        self.classify_calls.append((filename, prompt[:30]))
        combined = f"{filename}\n{text}".lower()
        prompt_lower = prompt.lower()
        if "action" in prompt_lower:
            for kw in self.action_keywords:
                if kw in combined:
                    return True, f"detected {kw}"
            return False, "informational only"
        if "tax" in prompt_lower:
            for kw in self.tax_keywords:
                if kw in combined:
                    return True, f"detected {kw}"
            return False, "not tax related"
        return False, "no match"


def make_test_rules():
    return [
        gdrive_sorter.Rule(
            rule_id="rule-1",
            rule_type="llm_classifier",
            target_folder_id="fld_action",
            target_folder_name="Action Required",
            report_section="action_required",
            prompt="Classify mail requiring action.",
        ),
        gdrive_sorter.Rule(
            rule_id="subrule-1",
            rule_type="text_match",
            target_folder_id="fld_parents",
            target_folder_name="Parent Mail",
            report_section="other_parties",
            patterns=["Recipient Alpha", "Recipient Beta"],
        ),
        gdrive_sorter.Rule(
            rule_id="subrule-2",
            rule_type="text_match",
            target_folder_id="fld_broker",
            target_folder_name="Brokerage",
            report_section="filed",
            patterns=["AcmeWealth"],
        ),
        gdrive_sorter.Rule(
            rule_id="subrule-3",
            rule_type="hybrid_match",
            target_folder_id="fld_tax_root",
            target_folder_name="Taxation",
            report_section="filed",
            subfolder_mode="current_year",
            regex_patterns=[
                r"(?<![a-z0-9])form[-_ ]?1095(?:[-_ ]?[abc])?(?![a-z0-9])",
                r"(?<![a-z0-9])w-?2(?![a-z0-9])",
            ],
            prompt="Classify tax documents.",
        ),
    ]


class TestGdriveSorter(unittest.TestCase):
    def _folders(self):
        return {
            "fld_action": {
                "id": "fld_action",
                "name": "Action Required",
                "webViewLink": "https://drive.google.com/drive/folders/fld_action",
            },
            "fld_parents": {
                "id": "fld_parents",
                "name": "Parent Mail",
                "webViewLink": "https://drive.google.com/drive/folders/fld_parents",
            },
            "fld_broker": {
                "id": "fld_broker",
                "name": "Brokerage",
                "webViewLink": "https://drive.google.com/drive/folders/fld_broker",
            },
            "fld_tax_root": {
                "id": "fld_tax_root",
                "name": "Taxation",
                "webViewLink": "https://drive.google.com/drive/folders/fld_tax_root",
            },
        }

    def test_priority_order_and_tax_year_subfolder_creation(self):
        files = [
            {
                "id": "f1",
                "name": "utility_notice.txt",
                "mimeType": "text/plain",
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/f1/view",
            },
            {
                "id": "f2",
                "name": "statement_dual_match.txt",
                "mimeType": "text/plain",
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/f2/view",
            },
            {
                "id": "f3",
                "name": "acme_only.txt",
                "mimeType": "text/plain",
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/f3/view",
            },
            {
                "id": "f4",
                "name": "Form-1095C_2026.txt",
                "mimeType": "text/plain",
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/f4/view",
            },
            {
                "id": "f5",
                "name": "misc_newsletter.txt",
                "mimeType": "text/plain",
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/f5/view",
            },
        ]
        contents = {
            # Matches rule-1 AND subrule-1 AND subrule-2 -> must route to rule-1
            "f1": b"Dear Recipient Alpha, AcmeWealth bill due on Friday.",
            # Skips rule-1, matches subrule-1 AND subrule-2 -> must route to subrule-1
            "f2": b"Monthly informational report for recipient alpha via AcmeWealth.",
            # Matches subrule-2 only
            "f3": b"Your quarterly AcmeWealth summary is ready.",
            # Matches subrule-3 deterministically via Form-1095*
            "f4": b"Employer-Provided Health Insurance Offer and Coverage.",
            # Matches nothing
            "f5": b"Community picnic schedule for August.",
        }
        drive = FakeDrive(files, folders=self._folders(), contents=contents)
        classifier = FakeClassifier()
        rules = make_test_rules()

        decisions = gdrive_sorter.process_files(
            drive=drive,
            classifier=classifier,
            source_folder_id="fld_src",
            rules=rules,
            tax_year="2026",
            dry_run=False,
        )

        by_id = {d.file_id: d for d in decisions}
        self.assertEqual(by_id["f1"].matched_rule.rule_id, "rule-1")
        self.assertEqual(by_id["f1"].destination_folder_id, "fld_action")

        self.assertEqual(by_id["f2"].matched_rule.rule_id, "subrule-1")
        self.assertEqual(by_id["f2"].destination_folder_id, "fld_parents")

        self.assertEqual(by_id["f3"].matched_rule.rule_id, "subrule-2")
        self.assertEqual(by_id["f3"].destination_folder_id, "fld_broker")

        self.assertEqual(by_id["f4"].matched_rule.rule_id, "subrule-3")
        self.assertEqual(by_id["f4"].destination_folder_name, "Taxation/2026")
        self.assertEqual(len(drive.created_subfolders), 1)
        self.assertEqual(drive.created_subfolders[0][:2], ("fld_tax_root", "2026"))

        self.assertIsNone(by_id["f5"].matched_rule)
        self.assertFalse(by_id["f5"].moved)
        self.assertEqual(len(drive.moves), 4)

    def test_existing_tax_year_subfolder_reused(self):
        folders = self._folders()
        folders["fld_tax_2026"] = {
            "id": "fld_tax_2026",
            "name": "2026",
            "parents": ["fld_tax_root"],
            "webViewLink": "https://drive.google.com/drive/folders/fld_tax_2026",
        }
        files = [
            {
                "id": "f_tax",
                "name": "summary.gdoc",
                "mimeType": gdrive_sorter.GDOC_MIME,
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/f_tax/view",
            }
        ]
        contents = {"f_tax": b"Consolidated Annual Tax Return document."}
        drive = FakeDrive(files, folders=folders, contents=contents)
        classifier = FakeClassifier()

        decisions = gdrive_sorter.process_files(
            drive=drive,
            classifier=classifier,
            source_folder_id="fld_src",
            rules=make_test_rules(),
            tax_year="2026",
            dry_run=False,
        )

        self.assertEqual(decisions[0].destination_folder_id, "fld_tax_2026")
        self.assertEqual(drive.created_subfolders, [])

    def test_dry_run_makes_zero_drive_writes_and_scanned_pdf_uses_ocr(self):
        files = [
            {
                "id": "f_scan",
                "name": "scanned_mail.pdf",
                "mimeType": gdrive_sorter.PDF_MIME,
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/f_scan/view",
            },
            {
                "id": "f_1095",
                "name": "Form-1095A.txt",
                "mimeType": "text/plain",
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/f_1095/view",
            },
        ]
        contents = {
            "f_scan": b"%PDF-1.4 scanned-image-without-embedded-text",
            "f_1095": b"Health insurance marketplace statement.",
        }
        drive = FakeDrive(files, folders=self._folders(), contents=contents)
        classifier = FakeClassifier(
            ocr_map={
                "scanned_mail.pdf": "Addressed to Recipient Beta. Informational copy."
            }
        )

        with patch.object(gdrive_sorter, "extract_pdf_text", return_value=""):
            decisions = gdrive_sorter.process_files(
                drive=drive,
                classifier=classifier,
                source_folder_id="fld_src",
                rules=make_test_rules(),
                tax_year="2026",
                dry_run=True,
            )

        self.assertEqual(decisions[0].matched_rule.rule_id, "subrule-1")
        self.assertEqual(decisions[1].matched_rule.rule_id, "subrule-3")
        self.assertEqual(drive.moves, [])
        self.assertEqual(drive.created_subfolders, [])
        self.assertFalse(any(d.moved for d in decisions))

    def test_report_markdown_formatting_and_no_text_leak_in_logs(self):
        tz = ZoneInfo("America/New_York")
        started = datetime(2026, 12, 20, 3, 0, tzinfo=tz)
        ended = datetime(2026, 12, 20, 3, 1, tzinfo=tz)
        secret_body = "SECRET_SSN_123_45_6789 Recipient Alpha"

        files = [
            {
                "id": "fa",
                "name": "file-name-a",
                "mimeType": "text/plain",
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/fa/view",
            },
            {
                "id": "fc",
                "name": "file-name-c",
                "mimeType": "text/plain",
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/fc/view",
            },
        ]
        drive = FakeDrive(
            files,
            folders=self._folders(),
            contents={
                "fa": b"Bill due immediately.",
                "fc": secret_body.encode("utf-8"),
            },
        )
        classifier = FakeClassifier()

        with self.assertLogs("drive_sorter", level="INFO") as logs:
            decisions = gdrive_sorter.process_files(
                drive=drive,
                classifier=classifier,
                source_folder_id="fld_src",
                rules=make_test_rules(),
                tax_year="2026",
                dry_run=False,
            )

        joined_logs = "\n".join(logs.output)
        self.assertNotIn("SECRET_SSN_123_45_6789", joined_logs)

        report = gdrive_sorter.format_report_markdown(
            decisions, started_at=started, ended_at=ended, dry_run=False
        )
        self.assertIn(
            "Scanned Google Drive: started on 2026/12/20 03:00 ET, ended on 2026/12/20 03:01 ET",
            report,
        )
        self.assertIn("1. Files requires action", report)
        self.assertIn(
            "- [file-name-a](https://drive.google.com/file/d/fa/view)", report
        )
        self.assertIn("2. Mails in need of attention from other parties", report)
        self.assertIn(
            "- [file-name-c](https://drive.google.com/file/d/fc/view)  (moved to the "
            "[Parent Mail](https://drive.google.com/drive/folders/fld_parents))",
            report,
        )

    def test_load_rules_expands_env_and_parse_issue_url(self):
        cfg = """
rules:
  - id: r1
    type: text_match
    target_folder_id: "${TEST_DEST_ID}"
    patterns: ["hello"]
"""
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as tf:
            tf.write(cfg)
            path = tf.name
        try:
            with patch.dict(os.environ, {"TEST_DEST_ID": "abc123"}, clear=False):
                loaded = gdrive_sorter.load_rules(path)
            self.assertEqual(loaded[0].target_folder_id, "abc123")
        finally:
            os.unlink(path)

        owner, repo, num = gdrive_sorter.parse_github_issue_url(
            "https://github.com/org-name/repo-name/issues/609"
        )
        self.assertEqual((owner, repo, num), ("org-name", "repo-name", 609))

    def test_parse_classifier_response_strict_validation(self):
        self.assertEqual(
            gdrive_sorter.parse_classifier_response('{"match": true, "reason": "bill"}'),
            (True, "bill"),
        )
        self.assertEqual(
            gdrive_sorter.parse_classifier_response('{"match": false, "reason": "ok"}'),
            (False, "ok"),
        )

        invalid_payloads = [
            None,
            "",
            "   ",
            "not json SECRET_PAYLOAD",
            '{"match": "false", "reason": "string bool"}',
            '{"reason": "missing match"}',
            "[true]",
        ]
        for payload in invalid_payloads:
            with self.assertRaises(gdrive_sorter.ClassificationError) as ctx:
                gdrive_sorter.parse_classifier_response(payload)
            self.assertNotIn("SECRET_PAYLOAD", str(ctx.exception))

    def test_classifier_error_fails_closed_without_falling_through(self):
        class FailingClassifier:
            def extract_text_from_bytes(self, data, mime_type, filename):
                return ""

            def classify(self, **kwargs):
                return gdrive_sorter.parse_classifier_response('{"match": "false"}')

        files = [
            {
                "id": "f_dual",
                "name": "doc.txt",
                "mimeType": "text/plain",
                "parents": ["fld_src"],
            }
        ]
        drive = FakeDrive(
            files,
            folders=self._folders(),
            contents={"f_dual": b"Recipient Alpha routine summary."},
        )
        decisions = gdrive_sorter.process_files(
            drive=drive,
            classifier=FailingClassifier(),
            source_folder_id="fld_src",
            rules=make_test_rules(),
            tax_year="2026",
            dry_run=False,
        )
        self.assertEqual(len(decisions), 1)
        self.assertIsNone(decisions[0].matched_rule)
        self.assertFalse(decisions[0].moved)
        self.assertTrue(
            decisions[0].error.startswith("ClassificationError:")
        )
        self.assertEqual(drive.moves, [])

    def test_load_rules_rejects_scalar_patterns_and_regex_patterns(self):
        bad_configs = [
            """
rules:
  - id: bad-scalar-patterns
    type: text_match
    target_folder_id: "fld_1"
    patterns: W-2
""",
            """
rules:
  - id: bad-scalar-regex
    type: hybrid_match
    target_folder_id: "fld_2"
    regex_patterns: "form-1095"
""",
            """
rules:
  - id: bad-element-type
    type: text_match
    target_folder_id: "fld_3"
    patterns: [123]
""",
        ]
        for cfg in bad_configs:
            with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as tf:
                tf.write(cfg)
                path = tf.name
            try:
                with self.assertRaises(ValueError) as ctx:
                    gdrive_sorter.load_rules(path)
                self.assertIn("bad-", str(ctx.exception))
            finally:
                os.unlink(path)

    def test_malformed_pdf_error_sanitized_in_logs_and_report(self):
        tz = ZoneInfo("America/New_York")
        started = datetime(2026, 12, 20, 3, 0, tzinfo=tz)
        ended = datetime(2026, 12, 20, 3, 1, tzinfo=tz)
        files = [
            {
                "id": "f_bad_pdf",
                "name": "corrupt.pdf",
                "mimeType": gdrive_sorter.PDF_MIME,
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/f_bad_pdf/view",
            }
        ]
        drive = FakeDrive(
            files,
            folders=self._folders(),
            contents={"f_bad_pdf": b"%PDF-1.4\nBT (SECRET42) Tj @ ET"},
        )

        class FakePdfReadError(Exception):
            pass

        class FakePdfReader:
            def __init__(self, stream):
                raise FakePdfReadError("Unexpected token SECRET42 in stream")

        fake_pypdf = types.SimpleNamespace(PdfReader=FakePdfReader)
        captured_records: list[logging.LogRecord] = []

        class CaptureHandler(logging.Handler):
            def emit(self, record):
                captured_records.append(record)

        root_logger = logging.getLogger()
        handler = CaptureHandler(level=logging.WARNING)
        root_logger.addHandler(handler)
        try:
            with patch.dict(sys.modules, {"pypdf": fake_pypdf}):
                decisions = gdrive_sorter.process_files(
                    drive=drive,
                    classifier=FakeClassifier(),
                    source_folder_id="fld_src",
                    rules=make_test_rules(),
                    tax_year="2026",
                    dry_run=False,
                )
        finally:
            root_logger.removeHandler(handler)

        self.assertEqual(len(decisions), 1)
        self.assertFalse(decisions[0].moved)
        self.assertEqual(
            decisions[0].error, "ContentExtractionError: PDF text extraction failed"
        )
        self.assertNotIn("SECRET42", decisions[0].error)
        self.assertTrue(captured_records)
        for rec in captured_records:
            self.assertNotIn("SECRET42", rec.getMessage())

        report = gdrive_sorter.format_report_markdown(
            decisions, started_at=started, ended_at=ended, dry_run=False
        )
        self.assertIn("ContentExtractionError: PDF text extraction failed", report)
        self.assertNotIn("SECRET42", report)
        self.assertEqual(drive.moves, [])

    def test_pypdf_warnings_do_not_leak_document_text(self):
        files = [
            {
                "id": "f_warn_pdf",
                "name": "warn.pdf",
                "mimeType": gdrive_sorter.PDF_MIME,
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/f_warn_pdf/view",
            }
        ]
        drive = FakeDrive(
            files,
            folders=self._folders(),
            contents={"f_warn_pdf": b"%PDF-1.4\nBT (SECRET42) Tj @ ET"},
        )
        pypdf_page_logger = logging.getLogger("pypdf._page")

        class FakePage:
            def extract_text(self):
                pypdf_page_logger.warning("Stream error BT (SECRET42) Tj @ ET")
                warnings.warn("SECRET42 warning", UserWarning)
                return ""

        class FakePdfReader:
            def __init__(self, stream):
                logging.getLogger("pypdf").warning("Header SECRET42")
                self.pages = [FakePage()]

        fake_pypdf = types.SimpleNamespace(PdfReader=FakePdfReader)
        captured_records: list[logging.LogRecord] = []

        class CaptureHandler(logging.Handler):
            def emit(self, record):
                captured_records.append(record)

        root_logger = logging.getLogger()
        pypdf_root = logging.getLogger("pypdf")
        prev_level = root_logger.level
        prev_pypdf_prop = pypdf_root.propagate
        handler = CaptureHandler(level=logging.DEBUG)
        root_logger.addHandler(handler)
        root_logger.setLevel(logging.DEBUG)
        classifier = FakeClassifier(
            ocr_map={"warn.pdf": "Recipient Alpha routine notice."}
        )
        try:
            with (
                patch.dict(sys.modules, {"pypdf": fake_pypdf}),
                warnings.catch_warnings(record=True) as caught_warnings,
            ):
                warnings.simplefilter("always")
                decisions = gdrive_sorter.process_files(
                    drive=drive,
                    classifier=classifier,
                    source_folder_id="fld_src",
                    rules=make_test_rules(),
                    tax_year="2026",
                    dry_run=False,
                )
        finally:
            root_logger.removeHandler(handler)
            root_logger.setLevel(prev_level)

        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0].error, "")
        self.assertEqual(decisions[0].matched_rule.rule_id, "subrule-1")
        for rec in captured_records:
            self.assertNotIn("SECRET42", rec.getMessage())
        for w in caught_warnings:
            self.assertNotIn("SECRET42", str(w.message))
        self.assertEqual(pypdf_root.propagate, prev_pypdf_prop)
        self.assertFalse(pypdf_root.disabled)

    def test_default_model_and_cli_max_files_arg(self):
        self.assertEqual(
            gdrive_sorter.DEFAULT_GEMINI_MODELS,
            ("gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"),
        )
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEMINI_MODELS", None)
            parser = gdrive_sorter.build_arg_parser()
            parsed_default = parser.parse_args(["--config", "c.yaml"])
            self.assertEqual(
                parsed_default.gemini_models,
                "gemini-3.8-flash,gemini-3.6-flash,gemini-3.5-flash-lite",
            )
            self.assertIsNone(parsed_default.max_files)

        with patch.dict(os.environ, {"GEMINI_MODELS": "m1, m2, m1"}, clear=False):
            parser_env = gdrive_sorter.build_arg_parser()
            parsed_env = parser_env.parse_args(["--config", "c.yaml"])
            self.assertEqual(
                gdrive_sorter.parse_model_list(parsed_env.gemini_models),
                ["m1", "m2"],
            )

        parsed_single = parser.parse_args(
            ["--config", "c.yaml", "--gemini-models", "gemini-3.5-flash-lite"]
        )
        self.assertEqual(
            gdrive_sorter.parse_model_list(parsed_single.gemini_models),
            ["gemini-3.5-flash-lite"],
        )

        parsed_max = parser.parse_args(["--config", "c.yaml", "--max-files", "5"])
        self.assertEqual(parsed_max.max_files, 5)

        for bad_val in ("0", "-2", "abc"):
            with self.assertRaises(SystemExit) as ctx:
                parser.parse_args(["--config", "c.yaml", "--max-files", bad_val])
            self.assertEqual(ctx.exception.code, 2)

        fake_genai = types.SimpleNamespace(Client=lambda api_key: object())
        with patch.dict(
            sys.modules,
            {"google": types.SimpleNamespace(genai=fake_genai), "google.genai": fake_genai},
        ):
            for empty_models in ([], ""):
                with self.assertRaises(ValueError):
                    gdrive_sorter.GeminiAdapter("k", models=empty_models)

    def test_gemini_adapter_http_error_classification_and_sanitization(self):
        class FakeApiError(Exception):
            def __init__(self, code: int, message: str) -> None:
                super().__init__(message)
                self.code = code

        def make_fake_genai(exc_to_raise: Exception):
            class FakeModels:
                def generate_content(self, **kwargs):
                    raise exc_to_raise

            class FakeClient:
                def __init__(self, api_key: str, http_options=None) -> None:
                    self.http_options = http_options
                    self.models = FakeModels()

            class FakeHttpOptions:
                def __init__(self, *, timeout=None) -> None:
                    self.timeout = timeout

            class FakeGenerateContentConfig:
                def __init__(self, **kwargs) -> None:
                    pass

            class FakePart:
                @staticmethod
                def from_bytes(*, data: bytes, mime_type: str):
                    return {"data": data, "mime_type": mime_type}

            fake_types = types.SimpleNamespace(
                GenerateContentConfig=FakeGenerateContentConfig,
                HttpOptions=FakeHttpOptions,
                Part=FakePart,
            )
            fake_genai = types.SimpleNamespace(Client=FakeClient, types=fake_types)
            fake_google = types.SimpleNamespace(genai=fake_genai)
            return {
                "google": fake_google,
                "google.genai": fake_genai,
                "google.genai.types": fake_types,
            }

        for fatal_code in (401, 403, 404, 429):
            err = FakeApiError(fatal_code, f"SECRET_API_DETAIL code {fatal_code}")
            with patch.dict(sys.modules, make_fake_genai(err)):
                adapter = gdrive_sorter.GeminiAdapter(
                    "k",
                    models=["gemini-3.8-flash"],
                    retry_backoff_seconds=0.0,
                    request_interval_seconds=0.0,
                )
                with self.assertRaises(gdrive_sorter.FatalClassifierError) as ctx_cls:
                    adapter.classify(
                        filename="doc.txt",
                        text="hello",
                        prompt="Classify",
                    )
                self.assertIn(f"HTTP {fatal_code}", str(ctx_cls.exception))
                self.assertIn("gemini-3.8-flash", str(ctx_cls.exception))
                self.assertNotIn("SECRET_API_DETAIL", str(ctx_cls.exception))

                with self.assertRaises(gdrive_sorter.FatalClassifierError) as ctx_ocr:
                    adapter.extract_text_from_bytes(
                        b"pdfbytes", "application/pdf", "scan.pdf"
                    )
                self.assertIn(f"HTTP {fatal_code}", str(ctx_ocr.exception))
                self.assertIn("gemini-3.8-flash", str(ctx_ocr.exception))
                self.assertNotIn("SECRET_API_DETAIL", str(ctx_ocr.exception))

        transient_err = FakeApiError(503, "SECRET_API_DETAIL service unavailable")
        with patch.dict(sys.modules, make_fake_genai(transient_err)):
            adapter = gdrive_sorter.GeminiAdapter(
                "k",
                models=["gemini-3.8-flash"],
                retry_backoff_seconds=0.0,
                request_interval_seconds=0.0,
            )
            with self.assertRaises(gdrive_sorter.ClassificationError) as ctx_trans_cls:
                adapter.classify(filename="doc.txt", text="hello", prompt="Classify")
            self.assertNotIsInstance(
                ctx_trans_cls.exception, gdrive_sorter.FatalClassifierError
            )
            self.assertIn("HTTP 503", str(ctx_trans_cls.exception))
            self.assertNotIn("SECRET_API_DETAIL", str(ctx_trans_cls.exception))

            with self.assertRaises(gdrive_sorter.ClassificationError) as ctx_trans_ocr:
                adapter.extract_text_from_bytes(
                    b"imgbytes", "image/png", "scan.png"
                )
            self.assertNotIsInstance(
                ctx_trans_ocr.exception, gdrive_sorter.FatalClassifierError
            )
            self.assertIn("HTTP 503", str(ctx_trans_ocr.exception))
            self.assertNotIn("SECRET_API_DETAIL", str(ctx_trans_ocr.exception))

    def test_gemini_adapter_fallback_on_429_and_404_and_exhaustion(self):
        class FakeApiError(Exception):
            def __init__(self, code: int, message: str) -> None:
                super().__init__(message)
                self.code = code

        def make_fake_genai(behavior):
            called_models: list[str] = []

            class FakeModels:
                def generate_content(self, *, model: str, **kwargs):
                    called_models.append(model)
                    outcome = behavior(model)
                    if isinstance(outcome, Exception):
                        raise outcome
                    return types.SimpleNamespace(text=outcome)

            class FakeClient:
                def __init__(self, api_key: str, http_options=None) -> None:
                    self.http_options = http_options
                    self.models = FakeModels()

            class FakeHttpOptions:
                def __init__(self, *, timeout=None) -> None:
                    self.timeout = timeout

            class FakeGenerateContentConfig:
                def __init__(self, **kwargs) -> None:
                    pass

            class FakePart:
                @staticmethod
                def from_bytes(*, data: bytes, mime_type: str):
                    return {"data": data, "mime_type": mime_type}

            fake_types = types.SimpleNamespace(
                GenerateContentConfig=FakeGenerateContentConfig,
                HttpOptions=FakeHttpOptions,
                Part=FakePart,
            )
            fake_genai = types.SimpleNamespace(Client=FakeClient, types=fake_types)
            fake_google = types.SimpleNamespace(genai=fake_genai)
            modules = {
                "google": fake_google,
                "google.genai": fake_genai,
                "google.genai.types": fake_types,
            }
            return modules, called_models

        # Scenario 1: 3.8 hits 429 -> 3.6 hits 404 -> 3.5-lite succeeds and stays sticky
        def chain_behavior(model: str):
            if model == "gemini-3.8-flash":
                return FakeApiError(429, "SECRET_QUOTA")
            if model == "gemini-3.6-flash":
                return FakeApiError(404, "SECRET_NOT_FOUND")
            return '{"match": true, "reason": "ok"}'

        mods, calls = make_fake_genai(chain_behavior)
        with patch.dict(sys.modules, mods):
            adapter = gdrive_sorter.GeminiAdapter(
                "k",
                models="gemini-3.8-flash, gemini-3.6-flash, gemini-3.5-flash-lite",
                retry_backoff_seconds=0.0,
                request_interval_seconds=0.0,
            )
            matched, reason = adapter.classify(
                filename="a.txt", text="hello", prompt="Classify"
            )
            self.assertTrue(matched)
            self.assertEqual(reason, "ok")
            self.assertEqual(adapter.active_model, "gemini-3.5-flash-lite")
            self.assertEqual(
                calls,
                ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"],
            )

            # Next call must go straight to active fallback model
            adapter.classify(filename="b.txt", text="world", prompt="Classify")
            self.assertEqual(
                calls,
                [
                    "gemini-3.8-flash",
                    "gemini-3.6-flash",
                    "gemini-3.5-flash-lite",
                    "gemini-3.5-flash-lite",
                ],
            )

        # Scenario 2: Sticky fallback also works via extract_text_from_bytes OCR
        mods_ocr, calls_ocr = make_fake_genai(
            lambda m: FakeApiError(429, "quota")
            if m == "gemini-3.8-flash"
            else "extracted ocr text"
        )
        with patch.dict(sys.modules, mods_ocr):
            adapter = gdrive_sorter.GeminiAdapter(
                "k",
                models=["gemini-3.8-flash", "gemini-3.6-flash"],
                retry_backoff_seconds=0.0,
                request_interval_seconds=0.0,
            )
            text = adapter.extract_text_from_bytes(b"img", "image/png", "scan.png")
            self.assertEqual(text, "extracted ocr text")
            self.assertEqual(adapter.active_model, "gemini-3.6-flash")
            self.assertEqual(calls_ocr, ["gemini-3.8-flash", "gemini-3.6-flash"])

        # Scenario 3: Auth errors (401/403) do NOT try fallback models
        for auth_code in (401, 403):
            mods_auth, calls_auth = make_fake_genai(
                lambda m, c=auth_code: FakeApiError(c, "SECRET_AUTH")
            )
            with patch.dict(sys.modules, mods_auth):
                adapter = gdrive_sorter.GeminiAdapter(
                    "k",
                    models=["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"],
                    retry_backoff_seconds=0.0,
                    request_interval_seconds=0.0,
                )
                with self.assertRaises(gdrive_sorter.FatalClassifierError):
                    adapter.classify(filename="a.txt", text="hi", prompt="Classify")
                self.assertEqual(calls_auth, ["gemini-3.8-flash"])

        # Scenario 4: All models return 429 -> FatalClassifierError listing all models
        mods_all, calls_all = make_fake_genai(
            lambda m: FakeApiError(429, f"SECRET_429_{m}")
        )
        with patch.dict(sys.modules, mods_all):
            adapter = gdrive_sorter.GeminiAdapter(
                "k",
                models=["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"],
                retry_backoff_seconds=0.0,
                request_interval_seconds=0.0,
            )
            with self.assertRaises(gdrive_sorter.FatalClassifierError) as ctx_all:
                adapter.classify(filename="a.txt", text="hi", prompt="Classify")
            msg = str(ctx_all.exception)
            self.assertIn("HTTP 429", msg)
            for m in ("gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"):
                self.assertIn(m, msg)
            self.assertNotIn("SECRET_429", msg)
            self.assertEqual(
                calls_all,
                ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"],
            )

        # Scenario 5: Duplicate models are tried only once
        mods_dup, calls_dup = make_fake_genai(
            lambda m: FakeApiError(429, "quota")
            if m == "gemini-3.6-flash"
            else '{"match": false, "reason": "ok"}'
        )
        with patch.dict(sys.modules, mods_dup):
            adapter = gdrive_sorter.GeminiAdapter(
                "k",
                models=["gemini-3.6-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"],
                retry_backoff_seconds=0.0,
                request_interval_seconds=0.0,
            )
            matched, _ = adapter.classify(filename="a.txt", text="hi", prompt="Classify")
            self.assertFalse(matched)
            self.assertEqual(calls_dup, ["gemini-3.6-flash", "gemini-3.5-flash-lite"])

    def test_process_files_aborts_immediately_on_fatal_classifier_error(self):
        class FatalOnFirstClassifyClassifier(FakeClassifier):
            def classify(
                self,
                *,
                filename: str,
                text: str,
                prompt: str,
                raw_bytes=None,
                mime_type=None,
            ):
                self.classify_calls.append((filename, prompt[:20]))
                raise gdrive_sorter.FatalClassifierError(
                    "Gemini API returned HTTP 404 for model 'gemini-3.8-flash'"
                )

        class FatalOnOcrClassifier(FakeClassifier):
            def extract_text_from_bytes(
                self, data: bytes, mime_type: str, filename: str
            ) -> str:
                self.classify_calls.append(("ocr:" + filename, ""))
                raise gdrive_sorter.FatalClassifierError(
                    "Gemini API returned HTTP 401 for model 'gemini-3.8-flash'"
                )

        files = [
            {
                "id": "f1",
                "name": "first.png",
                "mimeType": "image/png",
                "parents": ["fld_src"],
            },
            {
                "id": "f2",
                "name": "second.txt",
                "mimeType": "text/plain",
                "parents": ["fld_src"],
            },
        ]
        contents = {
            "f1": b"fake-image-bytes",
            "f2": b"Recipient Alpha informational update.",
        }

        for cls_factory in (FatalOnFirstClassifyClassifier, FatalOnOcrClassifier):
            if cls_factory is FatalOnFirstClassifyClassifier:
                test_files = [
                    {
                        "id": "f1",
                        "name": "first.txt",
                        "mimeType": "text/plain",
                        "parents": ["fld_src"],
                    },
                    files[1],
                ]
                test_contents = {"f1": b"Some mail", "f2": contents["f2"]}
            else:
                test_files = files
                test_contents = contents

            drive = FakeDrive(
                test_files, folders=self._folders(), contents=test_contents
            )
            classifier = cls_factory()
            decisions = gdrive_sorter.process_files(
                drive=drive,
                classifier=classifier,
                source_folder_id="fld_src",
                rules=make_test_rules(),
                tax_year="2026",
                dry_run=True,
            )
            self.assertEqual(len(decisions), 1)
            self.assertEqual(decisions[0].file_id, "f1")
            self.assertTrue(decisions[0].error.startswith("FatalClassifierError:"))
            self.assertEqual(len(classifier.classify_calls), 1)

    def test_process_files_continues_on_non_fatal_classification_error(self):
        class FlakyFirstClassifier(FakeClassifier):
            def classify(
                self,
                *,
                filename: str,
                text: str,
                prompt: str,
                raw_bytes=None,
                mime_type=None,
            ):
                self.classify_calls.append((filename, prompt[:20]))
                if filename == "first.txt":
                    raise gdrive_sorter.ClassificationError("HTTP 429 transient")
                return super().classify(
                    filename=filename,
                    text=text,
                    prompt=prompt,
                    raw_bytes=raw_bytes,
                    mime_type=mime_type,
                )

        files = [
            {
                "id": "f1",
                "name": "first.txt",
                "mimeType": "text/plain",
                "parents": ["fld_src"],
            },
            {
                "id": "f2",
                "name": "second.txt",
                "mimeType": "text/plain",
                "parents": ["fld_src"],
            },
        ]
        drive = FakeDrive(
            files,
            folders=self._folders(),
            contents={
                "f1": b"First file",
                "f2": b"Recipient Alpha bill due notice.",
            },
        )
        decisions = gdrive_sorter.process_files(
            drive=drive,
            classifier=FlakyFirstClassifier(),
            source_folder_id="fld_src",
            rules=make_test_rules(),
            tax_year="2026",
            dry_run=True,
        )
        self.assertEqual(len(decisions), 2)
        self.assertTrue(decisions[0].error.startswith("ClassificationError:"))
        self.assertEqual(decisions[1].error, "")
        self.assertEqual(decisions[1].matched_rule.rule_id, "rule-1")

    def test_process_files_max_files_limit_and_validation(self):
        files = [
            {
                "id": f"f{i}",
                "name": f"doc{i}.txt",
                "mimeType": "text/plain",
                "parents": ["fld_src"],
            }
            for i in range(1, 5)
        ]
        contents = {f"f{i}": b"Recipient Alpha informational." for i in range(1, 5)}
        drive = FakeDrive(files, folders=self._folders(), contents=contents)
        decisions = gdrive_sorter.process_files(
            drive=drive,
            classifier=FakeClassifier(),
            source_folder_id="fld_src",
            rules=make_test_rules(),
            tax_year="2026",
            dry_run=True,
            max_files=2,
        )
        self.assertEqual([d.file_id for d in decisions], ["f1", "f2"])

        with self.assertRaises(ValueError):
            gdrive_sorter.process_files(
                drive=drive,
                classifier=FakeClassifier(),
                source_folder_id="fld_src",
                rules=make_test_rules(),
                tax_year="2026",
                dry_run=True,
                max_files=0,
            )

    def test_unmatched_folder_id_moves_screened_files_and_keeps_errors(self):
        tz = ZoneInfo("America/New_York")
        started = datetime(2026, 12, 22, 3, 0, tzinfo=tz)
        ended = datetime(2026, 12, 22, 3, 1, tzinfo=tz)
        folders = self._folders()
        folders["fld_screened"] = {
            "id": "fld_screened",
            "name": "_screened",
            "webViewLink": "https://drive.google.com/drive/folders/fld_screened",
        }

        class ErrorOnSecondClassifier(FakeClassifier):
            def classify(
                self,
                *,
                filename: str,
                text: str,
                prompt: str,
                raw_bytes=None,
                mime_type=None,
            ):
                if filename == "errored.txt":
                    raise gdrive_sorter.ClassificationError("transient failure")
                return super().classify(
                    filename=filename,
                    text=text,
                    prompt=prompt,
                    raw_bytes=raw_bytes,
                    mime_type=mime_type,
                )

        files = [
            {
                "id": "f_match",
                "name": "parent.txt",
                "mimeType": "text/plain",
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/f_match/view",
            },
            {
                "id": "f_err",
                "name": "errored.txt",
                "mimeType": "text/plain",
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/f_err/view",
            },
            {
                "id": "f_unmatched",
                "name": "newsletter.txt",
                "mimeType": "text/plain",
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/f_unmatched/view",
            },
        ]
        contents = {
            "f_match": b"Informational notice for Recipient Alpha.",
            "f_err": b"Unreadable failure case.",
            "f_unmatched": b"Community picnic schedule for August.",
        }

        # Real run: matched goes to Parent Mail, errored stays in source, unmatched goes to _screened
        drive_real = FakeDrive(files, folders=folders, contents=contents)
        decisions_real = gdrive_sorter.process_files(
            drive=drive_real,
            classifier=ErrorOnSecondClassifier(),
            source_folder_id="fld_src",
            rules=make_test_rules(),
            tax_year="2026",
            dry_run=False,
            unmatched_folder_id="fld_screened",
        )
        by_id = {d.file_id: d for d in decisions_real}
        self.assertEqual(
            drive_real.moves,
            [
                ("f_match", "fld_parents", ["fld_src"]),
                ("f_unmatched", "fld_screened", ["fld_src"]),
            ],
        )
        self.assertTrue(by_id["f_unmatched"].moved)
        self.assertIsNone(by_id["f_unmatched"].matched_rule)
        self.assertEqual(by_id["f_unmatched"].destination_folder_id, "fld_screened")
        self.assertFalse(by_id["f_err"].moved)
        self.assertEqual(by_id["f_err"].destination_folder_id, "")
        self.assertTrue(by_id["f_err"].error.startswith("ClassificationError:"))

        report_real = gdrive_sorter.format_report_markdown(
            decisions_real, started_at=started, ended_at=ended, dry_run=False
        )
        self.assertIn(
            "(unmatched -> [_screened](https://drive.google.com/drive/folders/fld_screened))",
            report_real,
        )

        # Dry run: no Drive writes, report still previews _screened destination
        drive_dry = FakeDrive(files[:3], folders=folders, contents=contents)
        decisions_dry = gdrive_sorter.process_files(
            drive=drive_dry,
            classifier=ErrorOnSecondClassifier(),
            source_folder_id="fld_src",
            rules=make_test_rules(),
            tax_year="2026",
            dry_run=True,
            unmatched_folder_id="fld_screened",
        )
        self.assertEqual(drive_dry.moves, [])
        dry_unmatched = next(d for d in decisions_dry if d.file_id == "f_unmatched")
        self.assertFalse(dry_unmatched.moved)
        self.assertEqual(dry_unmatched.destination_folder_id, "fld_screened")

        # Same source and unmatched folder ID is rejected
        with self.assertRaises(ValueError):
            gdrive_sorter.process_files(
                drive=drive_dry,
                classifier=FakeClassifier(),
                source_folder_id="fld_src",
                rules=make_test_rules(),
                tax_year="2026",
                dry_run=True,
                unmatched_folder_id="fld_src",
            )

    def test_cli_unmatched_folder_id_arg_and_env_default(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("UNMATCHED_FOLDER_ID", None)
            parser = gdrive_sorter.build_arg_parser()
            self.assertEqual(parser.parse_args(["--config", "c.yaml"]).unmatched_folder_id, "")
            self.assertEqual(
                parser.parse_args(
                    ["--config", "c.yaml", "--unmatched-folder-id", "fld_scr"]
                ).unmatched_folder_id,
                "fld_scr",
            )
        with patch.dict(os.environ, {"UNMATCHED_FOLDER_ID": "fld_env_scr"}, clear=False):
            parser_env = gdrive_sorter.build_arg_parser()
            self.assertEqual(
                parser_env.parse_args(["--config", "c.yaml"]).unmatched_folder_id,
                "fld_env_scr",
            )

    def test_unsupported_mime_types_skipped_without_unmatched_move(self):
        tz = ZoneInfo("America/New_York")
        started = datetime(2026, 12, 23, 3, 0, tzinfo=tz)
        ended = datetime(2026, 12, 23, 3, 1, tzinfo=tz)
        folders = self._folders()
        folders["fld_screened"] = {
            "id": "fld_screened",
            "name": "_screened",
            "webViewLink": "https://drive.google.com/drive/folders/fld_screened",
        }
        files = [
            {
                "id": "f_bin",
                "name": "archive.bin",
                "mimeType": "application/octet-stream",
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/f_bin/view",
            },
            {
                "id": "f_zip",
                "name": "archive.zip",
                "mimeType": "application/zip",
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/f_zip/view",
            },
            {
                "id": "f_txt",
                "name": "newsletter.txt",
                "mimeType": "text/plain",
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/f_txt/view",
            },
        ]
        drive = FakeDrive(
            files,
            folders=folders,
            contents={"f_txt": b"Routine neighborhood newsletter."},
        )
        decisions = gdrive_sorter.process_files(
            drive=drive,
            classifier=FakeClassifier(),
            source_folder_id="fld_src",
            rules=make_test_rules(),
            tax_year="2026",
            dry_run=False,
            unmatched_folder_id="fld_screened",
        )
        self.assertEqual(drive.moves, [("f_txt", "fld_screened", ["fld_src"])])
        by_id = {d.file_id: d for d in decisions}
        for unsupported_id, expected_mime in (
            ("f_bin", "application/octet-stream"),
            ("f_zip", "application/zip"),
        ):
            dec = by_id[unsupported_id]
            self.assertFalse(dec.moved)
            self.assertEqual(dec.destination_folder_id, "")
            self.assertIn("unsupported MIME type", dec.reason)
            self.assertIn(expected_mime, dec.reason)
            self.assertIn("content not examined", dec.reason)

        report = gdrive_sorter.format_report_markdown(
            decisions, started_at=started, ended_at=ended, dry_run=False
        )
        self.assertIn(
            "(skipped: unsupported MIME type 'application/octet-stream' (content not examined))",
            report,
        )
        self.assertIn(
            "(skipped: unsupported MIME type 'application/zip' (content not examined))",
            report,
        )
        self.assertIn(
            "(unmatched -> [_screened](https://drive.google.com/drive/folders/fld_screened))",
            report,
        )

    def test_main_warns_when_legacy_gemini_model_env_set(self):
        with patch.dict(
            os.environ, {"GEMINI_MODEL": "gemini-2.5-flash"}, clear=False
        ):
            os.environ.pop("GEMINI_MODELS", None)
            os.environ.pop("SOURCE_FOLDER_ID", None)
            with patch.object(gdrive_sorter.LOGGER, "warning") as mock_warn:
                ret = gdrive_sorter.main(["--config", "unused.yaml"])
            self.assertEqual(ret, 2)
            mock_warn.assert_called_once()
            warn_msg = mock_warn.call_args[0][0]
            self.assertIn("GEMINI_MODEL", warn_msg)
            self.assertIn("GEMINI_MODELS", warn_msg)

        with patch.dict(
            os.environ,
            {"GEMINI_MODEL": "gemini-2.5-flash", "GEMINI_MODELS": "gemini-3.8-flash"},
            clear=False,
        ):
            os.environ.pop("SOURCE_FOLDER_ID", None)
            with patch.object(gdrive_sorter.LOGGER, "warning") as mock_warn:
                ret = gdrive_sorter.main(["--config", "unused.yaml"])
            self.assertEqual(ret, 2)
            mock_warn.assert_not_called()

    def test_google_drive_adapter_list_files_excludes_folders_and_shortcuts(self):
        captured_queries: list[str] = []

        class FakeRequest:
            def execute(self):
                return {"files": []}

        class FakeFilesResource:
            def list(self, *, q: str, **kwargs):
                captured_queries.append(q)
                return FakeRequest()

        class FakeService:
            def files(self):
                return FakeFilesResource()

        adapter = gdrive_sorter.GoogleDriveAdapter(FakeService())
        self.assertEqual(adapter.list_files("fld_src"), [])
        self.assertEqual(len(captured_queries), 1)
        query = captured_queries[0]
        self.assertIn(f"mimeType != '{gdrive_sorter.FOLDER_MIME}'", query)
        self.assertIn(f"mimeType != '{gdrive_sorter.SHORTCUT_MIME}'", query)

    def test_process_files_ignores_shortcuts_even_with_unmatched_folder_and_max_files(self):
        folders = self._folders()
        folders["fld_screened"] = {
            "id": "fld_screened",
            "name": "_screened",
            "webViewLink": "https://drive.google.com/drive/folders/fld_screened",
        }
        files = [
            {
                "id": "f_shortcut",
                "name": "Bills",
                "mimeType": gdrive_sorter.SHORTCUT_MIME,
                "parents": ["fld_src"],
            },
            {
                "id": "f_folder",
                "name": "Subfolder",
                "mimeType": gdrive_sorter.FOLDER_MIME,
                "parents": ["fld_src"],
            },
            {
                "id": "f_doc1",
                "name": "newsletter.txt",
                "mimeType": "text/plain",
                "parents": ["fld_src"],
            },
            {
                "id": "f_doc2",
                "name": "second.txt",
                "mimeType": "text/plain",
                "parents": ["fld_src"],
            },
        ]
        contents = {
            "f_doc1": b"Community picnic schedule for August.",
            "f_doc2": b"Another routine update.",
        }
        drive = FakeDrive(files, folders=folders, contents=contents)
        classifier = FakeClassifier()
        decisions = gdrive_sorter.process_files(
            drive=drive,
            classifier=classifier,
            source_folder_id="fld_src",
            rules=make_test_rules(),
            tax_year="2026",
            dry_run=False,
            max_files=1,
            unmatched_folder_id="fld_screened",
        )
        self.assertEqual([d.file_id for d in decisions], ["f_doc1"])
        self.assertEqual(drive.moves, [("f_doc1", "fld_screened", ["fld_src"])])
        classified_names = [name for name, _ in classifier.classify_calls]
        self.assertEqual(classified_names, ["newsletter.txt", "newsletter.txt"])

    def test_gemini_adapter_http_timeout_configured_in_milliseconds(self):
        captured_kwargs: list[dict] = []

        class FakeClient:
            def __init__(self, **kwargs) -> None:
                captured_kwargs.append(kwargs)
                self.models = types.SimpleNamespace(generate_content=lambda **_: None)

        class FakeHttpOptions:
            def __init__(self, *, timeout=None) -> None:
                self.timeout = timeout

        fake_types = types.SimpleNamespace(HttpOptions=FakeHttpOptions)
        fake_genai = types.SimpleNamespace(Client=FakeClient, types=fake_types)
        fake_google = types.SimpleNamespace(genai=fake_genai)
        mods = {
            "google": fake_google,
            "google.genai": fake_genai,
            "google.genai.types": fake_types,
        }

        with patch.dict(sys.modules, mods):
            gdrive_sorter.GeminiAdapter("k")
            self.assertEqual(captured_kwargs[-1]["http_options"].timeout, 90000)

            gdrive_sorter.GeminiAdapter("k", timeout_seconds=30.5)
            self.assertEqual(captured_kwargs[-1]["http_options"].timeout, 30500)

            gdrive_sorter.GeminiAdapter("k", timeout_seconds=None)
            self.assertNotIn("http_options", captured_kwargs[-1])

            for bad_timeout in (0, -5.0, float("nan"), float("inf"), float("-inf")):
                with self.assertRaises(ValueError):
                    gdrive_sorter.GeminiAdapter("k", timeout_seconds=bad_timeout)

            for bad_float in (float("nan"), float("inf"), float("-inf")):
                with self.assertRaises(ValueError):
                    gdrive_sorter.GeminiAdapter("k", retry_backoff_seconds=bad_float)
                with self.assertRaises(ValueError):
                    gdrive_sorter.GeminiAdapter("k", request_interval_seconds=bad_float)

            # Zero remains valid for disabled backoff/pacing
            gdrive_sorter.GeminiAdapter(
                "k", retry_backoff_seconds=0.0, request_interval_seconds=0.0
            )

    def test_gemini_adapter_503_retry_backoff_and_fallback(self):
        class FakeApiError(Exception):
            def __init__(self, code: int, message: str) -> None:
                super().__init__(message)
                self.code = code

        def make_fake_genai(behavior):
            called_models: list[str] = []

            class FakeModels:
                def generate_content(self, *, model: str, **kwargs):
                    called_models.append(model)
                    outcome = behavior(model, len(called_models))
                    if isinstance(outcome, Exception):
                        raise outcome
                    return types.SimpleNamespace(text=outcome)

            class FakeClient:
                def __init__(self, api_key: str, http_options=None) -> None:
                    self.models = FakeModels()

            class FakeHttpOptions:
                def __init__(self, *, timeout=None) -> None:
                    self.timeout = timeout

            class FakeGenerateContentConfig:
                def __init__(self, **kwargs) -> None:
                    pass

            fake_types = types.SimpleNamespace(
                GenerateContentConfig=FakeGenerateContentConfig,
                HttpOptions=FakeHttpOptions,
            )
            fake_genai = types.SimpleNamespace(Client=FakeClient, types=fake_types)
            fake_google = types.SimpleNamespace(genai=fake_genai)
            return {
                "google": fake_google,
                "google.genai": fake_genai,
                "google.genai.types": fake_types,
            }, called_models

        # 1. Recovery on retry: two 503s then 200, stays on primary model
        sleeps_recover: list[float] = []
        mods_rec, calls_rec = make_fake_genai(
            lambda m, n: FakeApiError(503, "overload")
            if n <= 2
            else '{"match": true, "reason": "recovered"}'
        )
        with patch.dict(sys.modules, mods_rec):
            adapter = gdrive_sorter.GeminiAdapter(
                "k",
                models=["gemini-3.8-flash", "gemini-3.6-flash"],
                max_transient_retries=2,
                retry_backoff_seconds=2.0,
                request_interval_seconds=0.0,
                sleep_fn=sleeps_recover.append,
            )
            matched, reason = adapter.classify(
                filename="a.txt", text="hi", prompt="Classify"
            )
            self.assertTrue(matched)
            self.assertEqual(reason, "recovered")
            self.assertEqual(adapter.active_model, "gemini-3.8-flash")
            self.assertEqual(sleeps_recover, [2.0, 4.0])
            self.assertEqual(calls_rec, ["gemini-3.8-flash"] * 3)

        # 2. Fallback after retries exhausted: sticky switch to gemini-3.6-flash
        sleeps_fb: list[float] = []
        mods_fb, calls_fb = make_fake_genai(
            lambda m, n: FakeApiError(503, "SECRET_503")
            if m == "gemini-3.8-flash"
            else '{"match": false, "reason": "ok"}'
        )
        with patch.dict(sys.modules, mods_fb):
            adapter = gdrive_sorter.GeminiAdapter(
                "k",
                models=["gemini-3.8-flash", "gemini-3.6-flash"],
                max_transient_retries=2,
                retry_backoff_seconds=2.0,
                request_interval_seconds=0.0,
                sleep_fn=sleeps_fb.append,
            )
            matched, _ = adapter.classify(filename="a.txt", text="hi", prompt="Classify")
            self.assertFalse(matched)
            self.assertEqual(adapter.active_model, "gemini-3.6-flash")
            self.assertEqual(sleeps_fb, [2.0, 4.0])
            self.assertEqual(
                calls_fb,
                [
                    "gemini-3.8-flash",
                    "gemini-3.8-flash",
                    "gemini-3.8-flash",
                    "gemini-3.6-flash",
                ],
            )
            # Next request goes straight to sticky fallback model
            adapter.classify(filename="b.txt", text="hi", prompt="Classify")
            self.assertEqual(calls_fb[-1], "gemini-3.6-flash")

        # 3. All models return 503: exhausts retries per model, raises sanitized ClassificationError
        sleeps_all: list[float] = []
        mods_all, calls_all = make_fake_genai(
            lambda m, n: FakeApiError(503, f"SECRET_503_{m}")
        )
        with patch.dict(sys.modules, mods_all):
            adapter = gdrive_sorter.GeminiAdapter(
                "k",
                models=["gemini-3.8-flash", "gemini-3.6-flash"],
                max_transient_retries=2,
                retry_backoff_seconds=1.0,
                request_interval_seconds=0.0,
                sleep_fn=sleeps_all.append,
            )
            with self.assertRaises(gdrive_sorter.ClassificationError) as ctx:
                adapter.classify(filename="a.txt", text="hi", prompt="Classify")
            self.assertNotIsInstance(ctx.exception, gdrive_sorter.FatalClassifierError)
            self.assertIn("HTTP 503", str(ctx.exception))
            self.assertIn("gemini-3.6-flash", str(ctx.exception))
            self.assertNotIn("SECRET_503", str(ctx.exception))
            self.assertEqual(
                calls_all,
                ["gemini-3.8-flash"] * 3 + ["gemini-3.6-flash"] * 3,
            )
            self.assertEqual(sleeps_all, [1.0, 2.0, 1.0, 2.0])

    def test_gemini_adapter_request_pacing_and_cli_timeout_interval_args(self):
        class FakeModels:
            def generate_content(self, **kwargs):
                return types.SimpleNamespace(text='{"match": false, "reason": "ok"}')

        class FakeClient:
            def __init__(self, api_key: str, http_options=None) -> None:
                self.models = FakeModels()

        class FakeHttpOptions:
            def __init__(self, *, timeout=None) -> None:
                self.timeout = timeout

        class FakeGenerateContentConfig:
            def __init__(self, **kwargs) -> None:
                pass

        fake_types = types.SimpleNamespace(
            GenerateContentConfig=FakeGenerateContentConfig,
            HttpOptions=FakeHttpOptions,
        )
        fake_genai = types.SimpleNamespace(Client=FakeClient, types=fake_types)
        fake_google = types.SimpleNamespace(genai=fake_genai)
        mods = {
            "google": fake_google,
            "google.genai": fake_genai,
            "google.genai.types": fake_types,
        }

        sleeps: list[float] = []
        clock_values = iter([10.0, 10.2, 11.0])
        with (
            patch.dict(sys.modules, mods),
            patch.object(gdrive_sorter.time, "monotonic", side_effect=lambda: next(clock_values)),
        ):
            adapter = gdrive_sorter.GeminiAdapter(
                "k",
                request_interval_seconds=1.0,
                sleep_fn=sleeps.append,
            )
            adapter.classify(filename="a.txt", text="hi", prompt="Classify")
            adapter.classify(filename="b.txt", text="hi", prompt="Classify")
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 0.8, places=6)

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEMINI_TIMEOUT_SEC", None)
            os.environ.pop("GEMINI_REQUEST_INTERVAL_SEC", None)
            parser = gdrive_sorter.build_arg_parser()
            parsed = parser.parse_args(["--config", "c.yaml"])
            self.assertEqual(parsed.gemini_timeout, 90.0)
            self.assertEqual(parsed.gemini_request_interval, 1.0)

        with patch.dict(
            os.environ,
            {"GEMINI_TIMEOUT_SEC": "45", "GEMINI_REQUEST_INTERVAL_SEC": "0"},
            clear=False,
        ):
            parser_env = gdrive_sorter.build_arg_parser()
            parsed_env = parser_env.parse_args(["--config", "c.yaml"])
            self.assertEqual(parsed_env.gemini_timeout, 45.0)
            self.assertEqual(parsed_env.gemini_request_interval, 0.0)

        for flag, bad_val in (
            ("--gemini-timeout", "0"),
            ("--gemini-timeout", "-1"),
            ("--gemini-timeout", "nan"),
            ("--gemini-timeout", "inf"),
            ("--gemini-request-interval", "-0.5"),
            ("--gemini-request-interval", "nan"),
            ("--gemini-request-interval", "inf"),
        ):
            with self.assertRaises(SystemExit) as ctx:
                parser.parse_args(["--config", "c.yaml", flag, bad_val])
            self.assertEqual(ctx.exception.code, 2)

    def test_oversized_image_and_scanned_pdf_not_moved_to_unmatched_folder(self):
        tz = ZoneInfo("America/New_York")
        started = datetime(2026, 12, 23, 3, 0, tzinfo=tz)
        ended = datetime(2026, 12, 23, 3, 1, tzinfo=tz)
        folders = self._folders()
        folders["fld_screened"] = {
            "id": "fld_screened",
            "name": "_screened",
            "webViewLink": "https://drive.google.com/drive/folders/fld_screened",
        }
        text_match_rules = [
            gdrive_sorter.Rule(
                rule_id="subrule-1",
                rule_type="text_match",
                target_folder_id="fld_parents",
                target_folder_name="Parent Mail",
                report_section="other_parties",
                patterns=["Recipient Alpha"],
            )
        ]
        big_bytes = b"X" * 32
        long_pdf_text = "A" * 50

        files = [
            {
                "id": "f_big_img",
                "name": "huge_photo.png",
                "mimeType": "image/png",
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/f_big_img/view",
            },
            {
                "id": "f_big_scan",
                "name": "huge_scan.pdf",
                "mimeType": gdrive_sorter.PDF_MIME,
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/f_big_scan/view",
            },
            {
                "id": "f_big_img_match",
                "name": "Recipient Alpha_scan.jpg",
                "mimeType": "image/jpeg",
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/f_big_img_match/view",
            },
            {
                "id": "f_big_text_pdf",
                "name": "huge_text.pdf",
                "mimeType": gdrive_sorter.PDF_MIME,
                "parents": ["fld_src"],
                "webViewLink": "https://drive.google.com/file/d/f_big_text_pdf/view",
            },
        ]
        contents = {
            "f_big_img": big_bytes,
            "f_big_scan": b"PDF_SCAN_" + big_bytes,
            "f_big_img_match": big_bytes,
            "f_big_text_pdf": b"PDF_TEXT_" + big_bytes,
        }

        def fake_extract_pdf_text(data: bytes) -> str:
            return long_pdf_text if data.startswith(b"PDF_TEXT_") else ""

        drive = FakeDrive(files, folders=folders, contents=contents)
        classifier = FakeClassifier()
        with (
            patch.object(gdrive_sorter, "MAX_MULTIMODAL_BYTES", 16),
            patch.object(
                gdrive_sorter, "extract_pdf_text", side_effect=fake_extract_pdf_text
            ),
        ):
            decisions = gdrive_sorter.process_files(
                drive=drive,
                classifier=classifier,
                source_folder_id="fld_src",
                rules=text_match_rules,
                tax_year="2026",
                dry_run=False,
                unmatched_folder_id="fld_screened",
            )

        by_id = {d.file_id: d for d in decisions}
        self.assertEqual(
            drive.moves,
            [
                ("f_big_img_match", "fld_parents", ["fld_src"]),
                ("f_big_text_pdf", "fld_screened", ["fld_src"]),
            ],
        )
        for unexamined_id in ("f_big_img", "f_big_scan"):
            dec = by_id[unexamined_id]
            self.assertFalse(dec.moved)
            self.assertEqual(dec.destination_folder_id, "")
            self.assertIn("content not examined", dec.reason)
        self.assertTrue(by_id["f_big_img_match"].moved)
        self.assertEqual(by_id["f_big_img_match"].destination_folder_id, "fld_parents")
        self.assertTrue(by_id["f_big_text_pdf"].moved)
        self.assertEqual(by_id["f_big_text_pdf"].destination_folder_id, "fld_screened")

        report = gdrive_sorter.format_report_markdown(
            decisions, started_at=started, ended_at=ended, dry_run=False
        )
        self.assertIn("huge_photo.png", report)
        self.assertIn("huge_scan.pdf", report)
        self.assertIn("(skipped: image 'image/png' exceeds multimodal size limit (content not examined))", report)
        self.assertIn("(skipped: PDF exceeds multimodal size limit for OCR (content not examined))", report)

        # Without a Gemini classifier, images and image-only PDFs are also retained
        # unless a deterministic filename rule matches.
        small_files = [
            {
                "id": "f_img_nocls",
                "name": "photo.png",
                "mimeType": "image/png",
                "parents": ["fld_src"],
            },
            {
                "id": "f_scan_nocls",
                "name": "scan.pdf",
                "mimeType": gdrive_sorter.PDF_MIME,
                "parents": ["fld_src"],
            },
            {
                "id": "f_scan_match_nocls",
                "name": "Recipient Alpha_notice.pdf",
                "mimeType": gdrive_sorter.PDF_MIME,
                "parents": ["fld_src"],
            },
        ]
        small_contents = {
            "f_img_nocls": b"img",
            "f_scan_nocls": b"PDF_SCAN_small",
            "f_scan_match_nocls": b"PDF_SCAN_small",
        }
        drive_nocls = FakeDrive(small_files, folders=folders, contents=small_contents)
        with patch.object(
            gdrive_sorter, "extract_pdf_text", side_effect=fake_extract_pdf_text
        ):
            decisions_nocls = gdrive_sorter.process_files(
                drive=drive_nocls,
                classifier=None,
                source_folder_id="fld_src",
                rules=text_match_rules,
                tax_year="2026",
                dry_run=False,
                unmatched_folder_id="fld_screened",
            )
        by_id_nocls = {d.file_id: d for d in decisions_nocls}
        self.assertEqual(
            drive_nocls.moves,
            [("f_scan_match_nocls", "fld_parents", ["fld_src"])],
        )
        for unexamined_id in ("f_img_nocls", "f_scan_nocls"):
            self.assertFalse(by_id_nocls[unexamined_id].moved)
            self.assertEqual(by_id_nocls[unexamined_id].destination_folder_id, "")
            self.assertIn("content not examined", by_id_nocls[unexamined_id].reason)

    def test_sparse_text_pdf_retained_when_ocr_cannot_run(self):
        """A scan with only a page number extracted is not treated as screened."""
        folders = self._folders()
        folders["fld_screened"] = {"id": "fld_screened", "name": "_screened"}
        rules = [
            gdrive_sorter.Rule(
                rule_id="subrule-1",
                rule_type="text_match",
                target_folder_id="fld_parents",
                target_folder_name="Parent Mail",
                report_section="other_parties",
                patterns=["Recipient Alpha"],
            )
        ]
        min_chars = gdrive_sorter.MIN_PDF_TEXT_CHARS
        pdfs = {
            "f_page_number": ("scan.pdf", "1"),
            "f_below_limit": ("short.pdf", "A " * (min_chars - 1)),
            "f_at_limit": ("text.pdf", "A " * min_chars),
            "f_name_match": ("Recipient Alpha_notice.pdf", "1"),
            "f_text_match": ("notice.pdf", "Recipient Alpha"),
        }
        files = [
            {
                "id": file_id,
                "name": name,
                "mimeType": gdrive_sorter.PDF_MIME,
                "parents": ["fld_src"],
            }
            for file_id, (name, _) in pdfs.items()
        ]
        contents = {file_id: file_id.encode() for file_id in pdfs}

        cases = [
            ("no classifier", None, gdrive_sorter.MAX_MULTIMODAL_BYTES, "requires"),
            ("oversized", FakeClassifier(), 1, "exceeds multimodal size limit"),
        ]
        for label, classifier, max_bytes, expected_reason in cases:
            with self.subTest(label):
                drive = FakeDrive(files, folders=folders, contents=contents)
                with (
                    patch.object(gdrive_sorter, "MAX_MULTIMODAL_BYTES", max_bytes),
                    patch.object(
                        gdrive_sorter,
                        "extract_pdf_text",
                        side_effect=lambda data: pdfs[data.decode()][1],
                    ),
                ):
                    decisions = gdrive_sorter.process_files(
                        drive=drive,
                        classifier=classifier,
                        source_folder_id="fld_src",
                        rules=rules,
                        tax_year="2026",
                        dry_run=False,
                        unmatched_folder_id="fld_screened",
                    )

                self.assertEqual(
                    drive.moves,
                    [
                        ("f_at_limit", "fld_screened", ["fld_src"]),
                        ("f_name_match", "fld_parents", ["fld_src"]),
                        ("f_text_match", "fld_parents", ["fld_src"]),
                    ],
                )
                by_id = {d.file_id: d for d in decisions}
                for file_id in ("f_page_number", "f_below_limit"):
                    self.assertFalse(by_id[file_id].moved)
                    self.assertIn(expected_reason, by_id[file_id].reason)
                    self.assertIn("content not examined", by_id[file_id].reason)

    def test_sparse_text_pdf_moves_to_unmatched_when_ocr_succeeds(self):
        """Sparse PDFs within size limits route normally when OCR returns text."""
        folders = self._folders()
        folders["fld_screened"] = {"id": "fld_screened", "name": "_screened"}
        rules = [
            gdrive_sorter.Rule(
                rule_id="subrule-1",
                rule_type="text_match",
                target_folder_id="fld_parents",
                target_folder_name="Parent Mail",
                report_section="other_parties",
                patterns=["Recipient Alpha"],
            )
        ]
        min_chars = gdrive_sorter.MIN_PDF_TEXT_CHARS
        pdfs = {
            "f_page_number": ("scan.pdf", "1"),
            "f_below_limit": ("short.pdf", "A " * (min_chars - 1)),
            "f_empty_ocr": ("blank_scan.pdf", "1"),
        }
        files = [
            {
                "id": file_id,
                "name": name,
                "mimeType": gdrive_sorter.PDF_MIME,
                "parents": ["fld_src"],
            }
            for file_id, (name, _) in pdfs.items()
        ]
        contents = {file_id: file_id.encode() for file_id in pdfs}
        classifier = FakeClassifier(
            ocr_map={
                "scan.pdf": "Unrelated routine notice.",
                "short.pdf": "Unrelated routine notice.",
                "blank_scan.pdf": "",
            }
        )
        drive = FakeDrive(files, folders=folders, contents=contents)
        with patch.object(
            gdrive_sorter,
            "extract_pdf_text",
            side_effect=lambda data: pdfs[data.decode()][1],
        ):
            decisions = gdrive_sorter.process_files(
                drive=drive,
                classifier=classifier,
                source_folder_id="fld_src",
                rules=rules,
                tax_year="2026",
                dry_run=False,
                unmatched_folder_id="fld_screened",
            )

        self.assertEqual(
            drive.moves,
            [
                ("f_page_number", "fld_screened", ["fld_src"]),
                ("f_below_limit", "fld_screened", ["fld_src"]),
            ],
        )
        by_id = {d.file_id: d for d in decisions}
        self.assertFalse(by_id["f_empty_ocr"].moved)
        self.assertEqual(by_id["f_empty_ocr"].destination_folder_id, "")
        self.assertIn("no readable text", by_id["f_empty_ocr"].reason)
        self.assertIn("content not examined", by_id["f_empty_ocr"].reason)

    def test_empty_or_whitespace_ocr_retained_for_pdf_and_image(self):
        """Empty or whitespace-only OCR output is treated as unexamined."""
        folders = self._folders()
        folders["fld_screened"] = {"id": "fld_screened", "name": "_screened"}
        rules = [
            gdrive_sorter.Rule(
                rule_id="subrule-1",
                rule_type="text_match",
                target_folder_id="fld_parents",
                target_folder_name="Parent Mail",
                report_section="other_parties",
                patterns=["Recipient Alpha"],
            )
        ]
        pdf_texts = {
            "f_pdf_empty": "1",
            "f_pdf_ws": "2",
            "f_pdf_name_match": "1",
            "f_pdf_sparse_match": "Recipient Alpha",
        }
        files = [
            {
                "id": "f_pdf_empty",
                "name": "empty_scan.pdf",
                "mimeType": gdrive_sorter.PDF_MIME,
                "parents": ["fld_src"],
            },
            {
                "id": "f_pdf_ws",
                "name": "ws_scan.pdf",
                "mimeType": gdrive_sorter.PDF_MIME,
                "parents": ["fld_src"],
            },
            {
                "id": "f_pdf_name_match",
                "name": "Recipient Alpha_scan.pdf",
                "mimeType": gdrive_sorter.PDF_MIME,
                "parents": ["fld_src"],
            },
            {
                "id": "f_pdf_sparse_match",
                "name": "sparse_notice.pdf",
                "mimeType": gdrive_sorter.PDF_MIME,
                "parents": ["fld_src"],
            },
            {
                "id": "f_img_empty",
                "name": "empty_photo.png",
                "mimeType": "image/png",
                "parents": ["fld_src"],
            },
            {
                "id": "f_img_ws",
                "name": "ws_photo.jpg",
                "mimeType": "image/jpeg",
                "parents": ["fld_src"],
            },
            {
                "id": "f_img_name_match",
                "name": "Recipient Alpha_photo.png",
                "mimeType": "image/png",
                "parents": ["fld_src"],
            },
            {
                "id": "f_img_ocr_unmatched",
                "name": "receipt.png",
                "mimeType": "image/png",
                "parents": ["fld_src"],
            },
        ]
        contents = {f["id"]: f["id"].encode() for f in files}
        classifier = FakeClassifier(
            ocr_map={
                "empty_scan.pdf": "",
                "ws_scan.pdf": "   \n\t ",
                "Recipient Alpha_scan.pdf": "",
                "sparse_notice.pdf": "",
                "empty_photo.png": "",
                "ws_photo.jpg": " \n\t ",
                "Recipient Alpha_photo.png": "",
                "receipt.png": "Unrelated receipt note.",
            }
        )
        drive = FakeDrive(files, folders=folders, contents=contents)
        with patch.object(
            gdrive_sorter,
            "extract_pdf_text",
            side_effect=lambda data: pdf_texts[data.decode()],
        ):
            decisions = gdrive_sorter.process_files(
                drive=drive,
                classifier=classifier,
                source_folder_id="fld_src",
                rules=rules,
                tax_year="2026",
                dry_run=False,
                unmatched_folder_id="fld_screened",
            )

        self.assertEqual(
            drive.moves,
            [
                ("f_pdf_name_match", "fld_parents", ["fld_src"]),
                ("f_pdf_sparse_match", "fld_parents", ["fld_src"]),
                ("f_img_name_match", "fld_parents", ["fld_src"]),
                ("f_img_ocr_unmatched", "fld_screened", ["fld_src"]),
            ],
        )
        by_id = {d.file_id: d for d in decisions}
        for unexamined_id in ("f_pdf_empty", "f_pdf_ws", "f_img_empty", "f_img_ws"):
            dec = by_id[unexamined_id]
            self.assertFalse(dec.moved)
            self.assertEqual(dec.destination_folder_id, "")
            self.assertIn("no readable text", dec.reason)
            self.assertIn("content not examined", dec.reason)


if __name__ == "__main__":
    unittest.main()
