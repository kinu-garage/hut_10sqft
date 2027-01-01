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

"""Unit tests for hut_10sqft_lib.issue_log_summary."""

from __future__ import annotations

import builtins
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

import yaml

from hut_10sqft_lib import issue_log_summary as mod


def _sample_config_dict() -> dict:
    return {
        "title": "Synthetic Log Summary",
        "metric_label": "Logged Items",
        "tickets": [
            {"year": 2024, "repo": "example-org/tracker", "issue": 101},
            {"year": 2025, "url": "https://github.com/example-org/tracker/issues/202"},
        ],
        "people": [
            {"id": "A", "aliases": ["Alice", "@alice_u"], "color": "#4285F4"},
            {"id": "B", "aliases": ["Bob", "ボブ"], "color": "#EA4335"},
            {"id": "C", "aliases": ["Charlie"], "color": "#34A853"},
        ],
        "fetch": {
            "include_sub_issues": True,
            "include_timeline_refs": True,
            "exclude_title_patterns": ["annual checkup"],
            "exclude_body_patterns": ["routine note"],
            "dedup_window_days": 2,
            "timezone": "America/New_York",
        },
        "baselines": {2022: 12, 2023: 10},
    }


class FakeGitHubClient:
    """In-memory GitHubClient for unit tests."""

    def __init__(self, issues, comments=None, sub_issues=None, timelines=None):
        self.issues = issues
        self.comments = comments or {}
        self.sub_issues = sub_issues or {}
        self.timelines = timelines or {}
        self.calls = []

    def get_issue(self, repo: str, issue_number: int) -> dict:
        self.calls.append(("get_issue", repo, issue_number))
        key = (repo, issue_number)
        if key not in self.issues:
            raise mod.GitHubApiError(f"Not found: {repo}#{issue_number}", status_code=404)
        return self.issues[key]

    def list_issue_comments(self, repo: str, issue_number: int) -> list[dict]:
        self.calls.append(("list_issue_comments", repo, issue_number))
        return list(self.comments.get((repo, issue_number), []))

    def list_sub_issues(self, repo: str, issue_number: int) -> list[dict]:
        self.calls.append(("list_sub_issues", repo, issue_number))
        val = self.sub_issues.get((repo, issue_number), [])
        if isinstance(val, Exception):
            raise val
        return list(val)

    def list_timeline_events(self, repo: str, issue_number: int) -> list[dict]:
        self.calls.append(("list_timeline_events", repo, issue_number))
        val = self.timelines.get((repo, issue_number), [])
        if isinstance(val, Exception):
            raise val
        return list(val)


class TestIssueLogSummary(unittest.TestCase):
    """Tests covering config loading, fetching, extraction, rendering, and CLI."""

    def _write_config(self, tmpdir: Path, data: dict | None = None) -> Path:
        cfg_path = tmpdir / "config.yaml"
        cfg_path.write_text(yaml.safe_dump(data or _sample_config_dict()), encoding="utf-8")
        return cfg_path

    def test_load_config_repo_url_and_env_expansion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = _sample_config_dict()
            data["tickets"][0]["repo"] = "${TEST_ISSUE_REPO}"
            cfg_path = self._write_config(Path(tmp), data)
            with patch.dict("os.environ", {"TEST_ISSUE_REPO": "example-org/env-repo"}):
                cfg = mod.load_config(cfg_path)
            self.assertEqual(cfg.tickets[0], mod.TicketSource(2024, "example-org/env-repo", 101))
            self.assertEqual(cfg.tickets[1], mod.TicketSource(2025, "example-org/tracker", 202))
            self.assertEqual(cfg.years, [2024, 2025])
            self.assertEqual(cfg.person_ids, ["A", "B", "C"])
            self.assertEqual(cfg.baselines, {2022: 12, 2023: 10})

    def test_load_config_invalid_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = self._write_config(Path(tmp), {"title": "Missing required"})
            with self.assertRaises(mod.ConfigError):
                mod.load_config(cfg_path)

            missing_env = _sample_config_dict()
            missing_env["tickets"][0]["repo"] = "${UNSET_TEST_VAR_XYZ}"
            cfg_path2 = self._write_config(Path(tmp), missing_env)
            with patch.dict("os.environ", {}, clear=True):
                with self.assertRaises(mod.ConfigError):
                    mod.load_config(cfg_path2)

    def test_match_people_boundaries_handles_and_non_ascii(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = mod.load_config(self._write_config(Path(tmp)))
        pats = mod.compile_alias_patterns(cfg.people)
        self.assertEqual(mod.match_people("Alice felt tired", pats), ["A"])
        self.assertEqual(mod.match_people("CC @alice_u and ボブ", pats), ["A", "B"])
        self.assertEqual(mod.match_people("malice bobbin charcoal", pats), [])
        self.assertEqual(mod.match_people("Charlie and Alice", pats), ["A", "C"])

    def test_parse_issue_ref_cross_repo_and_skip_pr(self) -> None:
        same = {"number": 12}
        self.assertEqual(mod.parse_issue_ref(same, "org/parent"), ("org/parent", 12))

        cross_html = {
            "number": 99,
            "html_url": "https://github.com/org/other/issues/99",
        }
        self.assertEqual(mod.parse_issue_ref(cross_html, "org/parent"), ("org/other", 99))

        cross_api = {
            "number": 77,
            "repository_url": "https://api.github.com/repos/org/side",
        }
        self.assertEqual(mod.parse_issue_ref(cross_api, "org/parent"), ("org/side", 77))

        pr_item = {
            "number": 55,
            "html_url": "https://github.com/org/parent/issues/55",
            "pull_request": {"url": "https://api.github.com/repos/org/parent/pulls/55"},
        }
        self.assertIsNone(mod.parse_issue_ref(pr_item, "org/parent"))

    def test_fetch_and_extract_cross_repo_dedup_timezone_and_exclusions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = mod.load_config(self._write_config(Path(tmp)))

        parent_repo = "example-org/tracker"
        side_repo = "example-org/side-notes"
        client = FakeGitHubClient(
            issues={
                (parent_repo, 101): {
                    "number": 101,
                    "title": "2024 Log",
                    "body": "- 2024-01-05 Alice headache\n- routine note Bob ignored",
                    "created_at": "2024-01-01T12:00:00Z",
                },
                (side_repo, 50): {
                    "number": 50,
                    "title": "Bob fever in side repo",
                    "body": "Started overnight",
                    "created_at": "2024-03-01T02:30:00Z",  # 2024-02-29 in America/New_York
                },
                (parent_repo, 120): {
                    "number": 120,
                    "title": "Charlie cough",
                    "body": "Mentioned in parent comment",
                    "created_at": "2024-04-10T10:00:00Z",
                },
                (parent_repo, 130): {
                    "number": 130,
                    "title": "Alice annual checkup",
                    "body": "Scheduled visit",
                    "created_at": "2024-05-01T10:00:00Z",
                },
            },
            comments={
                (parent_repo, 101): [
                    {"body": "Alice mild fever", "created_at": "2024-02-10T15:00:00Z"},
                    {"body": "Alice still recovering", "created_at": "2024-02-11T15:00:00Z"},
                    {"body": "Charlie cough tracked in #120", "created_at": "2024-04-10T14:00:00Z"},
                ],
            },
            sub_issues={
                (parent_repo, 101): [
                    {"number": 50, "repository_url": f"https://api.github.com/repos/{side_repo}"},
                    {"number": 130, "html_url": f"https://github.com/{parent_repo}/issues/130"},
                ],
            },
            timelines={
                (parent_repo, 101): [
                    {
                        "event": "cross-referenced",
                        "source": {
                            "issue": {
                                "number": 120,
                                "html_url": f"https://github.com/{parent_repo}/issues/120",
                            }
                        },
                    }
                ],
            },
        )
        bundle = mod.fetch_ticket_bundle(client, cfg.tickets[0], cfg.fetch)
        # Ensure side-repo sub-issue was fetched from side_repo, not parent_repo.
        self.assertIn(("get_issue", side_repo, 50), client.calls)
        self.assertNotIn(("get_issue", parent_repo, 50), client.calls)

        events = mod.extract_events([bundle], cfg)
        by_ref = {(e["person"], e["date"]): e for e in events}
        self.assertIn(("A", "2024-01-05"), by_ref)
        # Consecutive Alice comments on Feb 10 & 11 collapsed into one event.
        self.assertIn(("A", "2024-02-10"), by_ref)
        self.assertNotIn(("A", "2024-02-11"), by_ref)
        self.assertIn("#101-c1/#101-c2", by_ref[("A", "2024-02-10")]["source_ref"])
        # Side repo timestamp converted to America/New_York date (2024-02-29).
        self.assertIn(("B", "2024-02-29"), by_ref)
        self.assertEqual(by_ref[("B", "2024-02-29")]["source_ref"], f"{side_repo}#50 (sub_issue)")
        # Issue #120 already referenced in comment c3, so not duplicated.
        self.assertEqual(sum(1 for e in events if e["person"] == "C"), 1)
        # Excluded checkup and routine note omitted.
        self.assertEqual(len(events), 4)

    def test_optional_endpoint_404_handled_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = mod.load_config(self._write_config(Path(tmp)))
        client = FakeGitHubClient(
            issues={("example-org/tracker", 101): {"number": 101, "body": "", "created_at": "2024-01-01T00:00:00Z"}},
            sub_issues={("example-org/tracker", 101): mod.GitHubApiError("Not Found", status_code=404)},
            timelines={("example-org/tracker", 101): mod.GitHubApiError("Gone", status_code=410)},
        )
        bundle = mod.fetch_ticket_bundle(client, cfg.tickets[0], cfg.fetch)
        self.assertEqual(bundle["linked_issues"], [])

    def test_csv_roundtrip_aggregate_markdown_and_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = mod.load_config(self._write_config(tmp_path))
            events = [
                {
                    "year": 2024, "month": 1, "date": "2024-01-02",
                    "person": "Alice", "category": "Cold", "summary": "s1", "source_ref": "#1",
                },
                {
                    "year": 2024, "month": 2, "date": "2024-02-03",
                    "person": "B", "category": "GI", "summary": "s2", "source_ref": "#2",
                },
                {
                    "year": 2025, "month": 1, "date": "2025-01-04",
                    "person": "C", "category": "Cold", "summary": "s3", "source_ref": "#3",
                },
            ]
            csv_path = mod.write_events_csv(events, tmp_path / "events.csv")
            loaded = mod.load_events_csv(csv_path, cfg)
            self.assertEqual(loaded[0]["person"], "A")
            agg = mod.aggregate_events(loaded, cfg)
            self.assertEqual(agg["y"][2024], 2)
            self.assertEqual(agg["y"][2025], 1)
            self.assertEqual(agg["p"]["A"], 1)

            fake_png = tmp_path / "2024_per_person.png"
            fake_png.write_bytes(b"\x89PNG\r\n\x1a\n")
            chart_paths = {"2024_per_person": fake_png}
            md = mod.render_markdown_summary(agg, cfg, chart_paths=chart_paths)
            self.assertIn("Historical Baselines", md)
            self.assertIn("![2024 Logged Items per Person](charts/2024_per_person.png)", md)
            self.assertIn("Breakdown by Category", md)

            bundle_path = mod.create_portable_bundle(md, chart_paths, tmp_path / "bundle.tar.gz")
            with tarfile.open(bundle_path, "r:gz") as tar:
                names = sorted(tar.getnames())
            self.assertEqual(names, ["charts/2024_per_person.png", "summary.md"])

    def test_generate_charts_or_graceful_missing_dep_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = mod.load_config(self._write_config(tmp_path))
            events = [
                {"year": 2024, "month": 1, "date": "2024-01-02", "person": "A", "category": "X"},
                {"year": 2024, "month": 6, "date": "2024-06-02", "person": "B", "category": "Y"},
                {"year": 2025, "month": 1, "date": "2025-01-05", "person": "C", "category": "X"},
            ]
            agg = mod.aggregate_events(events, cfg)

            real_import = builtins.__import__

            def _block_mpl(name, *args, **kwargs):
                if name == "matplotlib" or name.startswith("matplotlib."):
                    raise ImportError("blocked matplotlib")
                return real_import(name, *args, **kwargs)

            with patch("builtins.__import__", side_effect=_block_mpl):
                with self.assertRaises(RuntimeError) as ctx:
                    mod.generate_charts(agg, cfg, tmp_path / "no_charts")
            self.assertIn("hut_10sqft_lib[charts]", str(ctx.exception))

            if importlib.util.find_spec("matplotlib") and importlib.util.find_spec("numpy"):
                paths = mod.generate_charts(agg, cfg, tmp_path / "charts")
                self.assertEqual(len(paths), 7)  # 2 years * 2 + 3 multi-year
                for path in paths.values():
                    self.assertTrue(path.is_file())
                    self.assertTrue(path.read_bytes().startswith(b"\x89PNG"))

    def test_cli_fetch_render_and_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = self._write_config(tmp_path)
            fake_client = FakeGitHubClient(
                issues={
                    ("example-org/tracker", 101): {
                        "number": 101,
                        "body": "2024-03-01 Alice event",
                        "created_at": "2024-01-01T00:00:00Z",
                    },
                    ("example-org/tracker", 202): {
                        "number": 202,
                        "body": "2025-04-01 Bob event",
                        "created_at": "2025-01-01T00:00:00Z",
                    },
                }
            )
            csv_out = tmp_path / "draft.csv"
            raw_out = tmp_path / "raw.json"
            md_out = tmp_path / "summary.md"
            with patch.object(mod, "create_default_github_client", return_value=fake_client):
                rc_fetch = mod.main([
                    "fetch", "--config", str(cfg_path),
                    "--csv-out", str(csv_out), "--raw-out", str(raw_out),
                ])
                self.assertEqual(rc_fetch, 0)
                self.assertTrue(csv_out.is_file())
                self.assertEqual(len(json.loads(raw_out.read_text(encoding="utf-8"))), 2)

                rc_render = mod.main([
                    "render", "--config", str(cfg_path), "--csv", str(csv_out),
                    "--out-dir", str(tmp_path / "charts"), "--markdown-out", str(md_out),
                    "--no-charts",
                ])
                self.assertEqual(rc_render, 0)
                self.assertIn("Summary per Year per Person", md_out.read_text(encoding="utf-8"))

                rc_run = mod.main([
                    "run", "--config", str(cfg_path),
                    "--out-dir", str(tmp_path / "charts"),
                    "--csv-out", str(tmp_path / "run.csv"),
                    "--markdown-out", str(tmp_path / "run.md"),
                    "--no-charts",
                ])
                self.assertEqual(rc_run, 0)
                self.assertTrue((tmp_path / "run.md").is_file())

    def test_load_config_boolean_strings_and_duplicate_yaml_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            data = _sample_config_dict()
            data["fetch"]["include_sub_issues"] = "${SUB_FLAG}"
            data["fetch"]["include_timeline_refs"] = "${TL_FLAG}"
            cfg_path = self._write_config(tmp_path, data)

            with patch.dict("os.environ", {"SUB_FLAG": "false", "TL_FLAG": "0"}):
                cfg = mod.load_config(cfg_path)
            self.assertFalse(cfg.fetch.include_sub_issues)
            self.assertFalse(cfg.fetch.include_timeline_refs)

            with patch.dict("os.environ", {"SUB_FLAG": "true", "TL_FLAG": "yes"}):
                cfg = mod.load_config(cfg_path)
            self.assertTrue(cfg.fetch.include_sub_issues)
            self.assertTrue(cfg.fetch.include_timeline_refs)

            with patch.dict("os.environ", {"SUB_FLAG": "maybe", "TL_FLAG": "true"}):
                with self.assertRaises(mod.ConfigError):
                    mod.load_config(cfg_path)

            dup_path = tmp_path / "dup.yaml"
            dup_path.write_text(
                "title: Dup\n"
                "tickets:\n  - year: 2024\n    repo: org/r\n    issue: 1\n"
                "tickets:\n  - year: 2025\n    repo: org/r\n    issue: 2\n"
                "people:\n  - id: A\n",
                encoding="utf-8",
            )
            with self.assertRaises(mod.ConfigError):
                mod.load_config(dup_path)

    def test_qualified_reference_masking_in_shorthand_scan(self) -> None:
        comments = [{"body": "Related to org/other-#50 and https://github.com/org/alt/issues/60"}]
        mentioned = mod._collect_mentioned_issue_refs(comments, "org/parent")
        self.assertNotIn(("org/parent", 50), mentioned)
        self.assertNotIn(("org/parent", 60), mentioned)
        self.assertIn(("org/other-", 50), mentioned)
        self.assertIn(("org/alt", 60), mentioned)

        mixed = [{"body": "See org/other-#50 and local #70"}]
        mentioned_mixed = mod._collect_mentioned_issue_refs(mixed, "org/parent")
        self.assertNotIn(("org/parent", 50), mentioned_mixed)
        self.assertIn(("org/parent", 70), mentioned_mixed)

    def test_followup_collapsing_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = _sample_config_dict()
            data["tickets"] = [
                {"year": 2024, "repo": "org/parent", "issue": 101},
                {"year": 2024, "repo": "org/other", "issue": 202},
            ]
            cfg = mod.load_config(self._write_config(Path(tmp), data))

        # 1. Two parent tickets in the same year do not merge comments.
        b1 = {
            "year": 2024, "repo": "org/parent", "issue_number": 101,
            "issue": {"body": "", "created_at": "2024-01-01T00:00:00Z"},
            "comments": [{"body": "Alice note", "created_at": "2024-02-10T15:00:00Z"}],
            "linked_issues": [],
        }
        b2 = {
            "year": 2024, "repo": "org/other", "issue_number": 202,
            "issue": {"body": "", "created_at": "2024-01-01T00:00:00Z"},
            "comments": [{"body": "Alice note", "created_at": "2024-02-10T16:00:00Z"}],
            "linked_issues": [],
        }
        events_multi = mod.extract_events([b1, b2], cfg)
        self.assertEqual(len(events_multi), 2)
        self.assertEqual({e["source_ref"] for e in events_multi}, {"#101-c1", "#202-c1"})

        # 2. Intervening linked issue does not interrupt comment collapsing.
        b_interleaved = {
            "year": 2024, "repo": "org/parent", "issue_number": 101,
            "issue": {"body": "", "created_at": "2024-01-01T00:00:00Z"},
            "comments": [
                {"body": "Alice start", "created_at": "2024-02-10T15:00:00Z"},
                {"body": "Alice follow-up", "created_at": "2024-02-11T15:00:00Z"},
            ],
            "linked_issues": [
                {
                    "repo": "org/parent", "number": 300, "link_type": "sub_issue",
                    "issue": {"title": "Alice linked", "body": "", "created_at": "2024-02-10T18:00:00Z"},
                }
            ],
        }
        events_interleaved = mod.extract_events([b_interleaved], cfg)
        self.assertEqual(len(events_interleaved), 2)
        refs = {e["source_ref"] for e in events_interleaved}
        self.assertIn("#101-c1/#101-c2", refs)
        self.assertIn("#300 (sub_issue)", refs)

        # 3. Complete source_ref comparison keeps both #101-c10 and #101-c1.
        comments_ten = [
            {"body": "2024-05-02 Alice c1", "created_at": "2024-05-02T12:00:00Z"}
        ] + [
            {"body": "skip", "created_at": "2024-05-02T12:00:00Z"} for _ in range(8)
        ] + [
            {"body": "2024-05-01 Alice c10", "created_at": "2024-05-03T12:00:00Z"}
        ]
        b_ten = {
            "year": 2024, "repo": "org/parent", "issue_number": 101,
            "issue": {"body": "", "created_at": "2024-01-01T00:00:00Z"},
            "comments": comments_ten,
            "linked_issues": [],
        }
        events_ten = mod.extract_events([b_ten], cfg)
        self.assertEqual(len(events_ten), 1)
        self.assertEqual(events_ten[0]["source_ref"], "#101-c10/#101-c1")

    def test_render_uses_relative_chart_links_and_bundle_charts_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = self._write_config(tmp_path)
            csv_path = mod.write_events_csv(
                [{
                    "year": 2024, "month": 1, "date": "2024-01-02",
                    "person": "A", "category": "Cold", "summary": "s", "source_ref": "#1",
                }],
                tmp_path / "events.csv",
            )
            images_dir = tmp_path / "images"
            images_dir.mkdir()
            fake_png = images_dir / "2024_per_person.png"
            fake_png.write_bytes(b"\x89PNG\r\n\x1a\n")
            md_out = tmp_path / "reports" / "summary.md"
            bundle_out = tmp_path / "bundle.tar.gz"

            with patch.object(mod, "generate_charts", return_value={"2024_per_person": fake_png}):
                rc = mod.main([
                    "render", "--config", str(cfg_path), "--csv", str(csv_path),
                    "--out-dir", str(images_dir),
                    "--markdown-out", str(md_out),
                    "--bundle-out", str(bundle_out),
                ])
            self.assertEqual(rc, 0)
            self.assertIn("(../images/2024_per_person.png)", md_out.read_text(encoding="utf-8"))
            with tarfile.open(bundle_out, "r:gz") as tar:
                bundled_md = tar.extractfile("summary.md").read().decode("utf-8")
            self.assertIn("(charts/2024_per_person.png)", bundled_md)

    def test_urllib_and_gh_transports(self) -> None:
        class _FakeResp:
            def __init__(self, payload, headers=None):
                self._payload = json.dumps(payload).encode("utf-8")
                self.headers = headers or {}

            def read(self):
                return self._payload

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        # Urllib pagination + transient 503 retry + 404 propagation
        urllib_client = mod.create_default_github_client(token="synthetic-token")
        page1_headers = {
            "Link": '<https://api.github.com/repos/org/r/issues/1/comments?page=2>; rel="next"'
        }
        err_503 = urllib.error.HTTPError(
            "https://api.github.com/repos/org/r/issues/1", 503, "Service Unavailable", {}, io.BytesIO(b"busy")
        )
        err_404 = urllib.error.HTTPError(
            "https://api.github.com/repos/org/r/issues/2", 404, "Not Found", {}, io.BytesIO(b"missing")
        )
        with patch.object(
            mod.urllib.request,
            "urlopen",
            side_effect=[
                err_503,
                _FakeResp([{"id": 1}], headers=page1_headers),
                _FakeResp([{"id": 2}]),
                err_404,
            ],
        ), patch.object(mod.time, "sleep") as mock_sleep:
            comments = urllib_client.list_issue_comments("org/r", 1)
            self.assertEqual([c["id"] for c in comments], [1, 2])
            mock_sleep.assert_called_once()
            with self.assertRaises(mod.GitHubApiError) as ctx_urllib:
                urllib_client.get_issue("org/r", 2)
            self.assertEqual(ctx_urllib.exception.status_code, 404)

        # Gh CLI slurped-page decoding + HTTP error status propagation
        with patch.dict("os.environ", {}, clear=True), patch.object(
            mod.shutil, "which", return_value="/usr/bin/gh"
        ):
            gh_client = mod.create_default_github_client()
        ok_proc = subprocess.CompletedProcess(
            args=["gh"], returncode=0, stdout=json.dumps([[{"id": 10}], [{"id": 20}]]), stderr=""
        )
        fail_proc = subprocess.CompletedProcess(
            args=["gh"], returncode=1, stdout="", stderr="gh: Not Found (HTTP 404)"
        )
        with patch.object(mod.subprocess, "run", side_effect=[ok_proc, fail_proc]):
            gh_comments = gh_client.list_issue_comments("org/r", 1)
            self.assertEqual([c["id"] for c in gh_comments], [10, 20])
            with self.assertRaises(mod.GitHubApiError) as ctx_gh:
                gh_client.get_issue("org/r", 2)
            self.assertEqual(ctx_gh.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
