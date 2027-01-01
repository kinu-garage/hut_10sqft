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

"""Generic GitHub issue log summarizer and multi-year chart generator."""

from __future__ import annotations

import argparse
from collections import defaultdict
import csv
from dataclasses import dataclass, field
from datetime import date, datetime
import io
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import time
from typing import Any, Protocol, Sequence
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

import yaml

LOGGER = logging.getLogger("issue_log_summary")

GITHUB_API_BASE = "https://api.github.com"
GITHUB_API_VERSION = "2022-11-28"
TRANSIENT_HTTP_CODES = frozenset({429, 500, 502, 503, 504})
OPTIONAL_ENDPOINT_HTTP_CODES = frozenset({404, 410})

MONTHS: tuple[int, ...] = tuple(range(1, 13))
MONTH_LABELS: tuple[str, ...] = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)
CSV_FIELDNAMES: tuple[str, ...] = (
    "year", "month", "date", "person", "category", "summary", "source_ref",
)

DEFAULT_PERSON_COLORS: tuple[str, ...] = (
    "#4285F4", "#EA4335", "#FBBC04", "#34A853", "#FF6D01",
    "#8E44AD", "#17A2B8", "#E91E63", "#795548", "#607D8B",
)
DEFAULT_YEAR_COLORS: tuple[str, ...] = (
    "#4E79A7", "#59A14F", "#F28E2B", "#E15759", "#76B7B2",
    "#EDC948", "#B07AA1", "#FF9DA7",
)

_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_GITHUB_ISSUE_URL_RE = re.compile(
    r"^https?://github\.com/([^/]+/[^/]+)/issues/(\d+)(?:[/?#].*)?$"
)
_GITHUB_API_REPO_RE = re.compile(r"/repos/([^/]+/[^/]+?)(?:/.*)?$")
_ISO_DATE_RE = re.compile(r"(?<!\d)(20\d{2})[-/](\d{1,2})[-/](\d{1,2})(?!\d)")
_LINK_NEXT_RE = re.compile(r'<([^>]+)>;\s*rel="next"')
_ISSUE_SHORT_REF_RE = re.compile(r"(?<![A-Za-z0-9_])#(\d+)(?!\d)")
_ISSUE_REPO_REF_RE = re.compile(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)")
_ISSUE_URL_REF_RE = re.compile(r"github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(\d+)")


class ConfigError(ValueError):
    """Raised when the YAML configuration is missing fields or invalid."""


class GitHubApiError(RuntimeError):
    """Raised on GitHub API failures."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class TicketSource:
    """A parent GitHub issue representing a single year's log."""

    year: int
    repo: str
    issue: int


@dataclass(frozen=True)
class PersonSpec:
    """Canonical identifier, aliases, and styling for a tracked subject."""

    person_id: str
    aliases: tuple[str, ...]
    color: str
    display_name: str = ""


@dataclass(frozen=True)
class FetchConfig:
    """Options controlling GitHub fetching and candidate extraction."""

    include_sub_issues: bool = True
    include_timeline_refs: bool = True
    exclude_title_patterns: tuple[str, ...] = ()
    exclude_body_patterns: tuple[str, ...] = ()
    dedup_window_days: int = 2
    timezone: str = "UTC"


@dataclass(frozen=True)
class ChartConfig:
    """Styling options for rendered PNG charts."""

    dpi: int = 200
    year_colors: dict[int, str] = field(default_factory=dict)
    y_max_person_pad: int = 4
    y_max_month_pad: int = 3


@dataclass(frozen=True)
class SummaryConfig:
    """Top-level configuration loaded from YAML."""

    title: str
    metric_label: str
    tickets: tuple[TicketSource, ...]
    people: tuple[PersonSpec, ...]
    fetch: FetchConfig = field(default_factory=FetchConfig)
    baselines: dict[int, int] = field(default_factory=dict)
    charts: ChartConfig = field(default_factory=ChartConfig)

    @property
    def years(self) -> list[int]:
        return sorted({t.year for t in self.tickets})

    @property
    def person_ids(self) -> list[str]:
        return [p.person_id for p in self.people]

    @property
    def person_colors(self) -> dict[str, str]:
        return {p.person_id: p.color for p in self.people}

    @property
    def year_color_map(self) -> dict[int, str]:
        result: dict[int, str] = {}
        for idx, year in enumerate(self.years):
            if year in self.charts.year_colors:
                result[year] = self.charts.year_colors[year]
            else:
                result[year] = DEFAULT_YEAR_COLORS[idx % len(DEFAULT_YEAR_COLORS)]
        return result


class GitHubClient(Protocol):
    """Minimal GitHub REST operations used to gather issue logs."""

    def get_issue(self, repo: str, issue_number: int) -> dict[str, Any]: ...

    def list_issue_comments(self, repo: str, issue_number: int) -> list[dict[str, Any]]: ...

    def list_sub_issues(self, repo: str, issue_number: int) -> list[dict[str, Any]]: ...

    def list_timeline_events(self, repo: str, issue_number: int) -> list[dict[str, Any]]: ...


def _expand_env_value(value: Any) -> Any:
    """Recursively expand ${ENV_VAR} placeholders in strings."""
    if isinstance(value, str):
        def _replace(match: re.Match[str]) -> str:
            var_name = match.group(1)
            if var_name not in os.environ:
                raise ConfigError(f"Environment variable '{var_name}' is not set")
            return os.environ[var_name]
        return _ENV_VAR_RE.sub(_replace, value)
    if isinstance(value, list):
        return [_expand_env_value(item) for item in value]
    if isinstance(value, dict):
        return {k: _expand_env_value(v) for k, v in value.items()}
    return value


def _parse_ticket_source(entry: dict[str, Any]) -> TicketSource:
    if not isinstance(entry, dict):
        raise ConfigError(f"Each ticket entry must be a mapping, got {type(entry).__name__}")
    if "year" not in entry:
        raise ConfigError("Each ticket entry must specify 'year'")
    year = int(entry["year"])
    if "url" in entry and entry["url"]:
        match = _GITHUB_ISSUE_URL_RE.match(str(entry["url"]).strip())
        if not match:
            raise ConfigError(f"Invalid GitHub issue URL: {entry['url']!r}")
        return TicketSource(year=year, repo=match.group(1), issue=int(match.group(2)))
    repo = entry.get("repo")
    issue = entry.get("issue")
    if not repo or issue is None:
        raise ConfigError(
            f"Ticket for year {year} must specify either 'url' or both 'repo' and 'issue'"
        )
    return TicketSource(year=year, repo=str(repo).strip(), issue=int(issue))


def _parse_person_spec(entry: dict[str, Any], index: int) -> PersonSpec:
    if not isinstance(entry, dict):
        raise ConfigError(f"Each person entry must be a mapping, got {type(entry).__name__}")
    person_id = str(entry.get("id") or "").strip()
    if not person_id:
        raise ConfigError("Each person entry must specify a non-empty 'id'")
    raw_aliases = entry.get("aliases") or []
    if not isinstance(raw_aliases, list):
        raise ConfigError(f"'aliases' for person '{person_id}' must be a list")
    aliases = tuple(str(a).strip() for a in raw_aliases if str(a).strip())
    color = str(entry.get("color") or DEFAULT_PERSON_COLORS[index % len(DEFAULT_PERSON_COLORS)])
    display_name = str(entry.get("display_name") or person_id)
    return PersonSpec(person_id=person_id, aliases=aliases, color=color, display_name=display_name)


_TRUE_BOOL_STRINGS = frozenset({"true", "1", "yes", "on"})
_FALSE_BOOL_STRINGS = frozenset({"false", "0", "no", "off"})


class _UniqueKeySafeLoader(yaml.SafeLoader):
    """YAML SafeLoader that rejects duplicate explicit mapping keys."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in mapping:
                raise ConfigError(f"Duplicate YAML mapping key: {key!r}")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def _parse_bool(value: Any, field_name: str, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in _TRUE_BOOL_STRINGS:
            return True
        if lowered in _FALSE_BOOL_STRINGS:
            return False
    raise ConfigError(f"'{field_name}' must be a boolean, got {value!r}")


def _parse_fetch_config(raw: dict[str, Any] | None) -> FetchConfig:
    data = raw or {}
    if not isinstance(data, dict):
        raise ConfigError("'fetch' must be a mapping")
    tz_name = str(data.get("timezone", "UTC"))
    # Validate timezone immediately.
    ZoneInfo(tz_name)
    return FetchConfig(
        include_sub_issues=_parse_bool(data.get("include_sub_issues"), "fetch.include_sub_issues", True),
        include_timeline_refs=_parse_bool(data.get("include_timeline_refs"), "fetch.include_timeline_refs", True),
        exclude_title_patterns=tuple(str(p) for p in data.get("exclude_title_patterns", [])),
        exclude_body_patterns=tuple(str(p) for p in data.get("exclude_body_patterns", [])),
        dedup_window_days=max(0, int(data.get("dedup_window_days", 2))),
        timezone=tz_name,
    )


def _parse_chart_config(raw: dict[str, Any] | None) -> ChartConfig:
    data = raw or {}
    if not isinstance(data, dict):
        raise ConfigError("'charts' must be a mapping")
    raw_year_colors = data.get("year_colors") or {}
    if not isinstance(raw_year_colors, dict):
        raise ConfigError("'charts.year_colors' must be a mapping")
    year_colors = {int(k): str(v) for k, v in raw_year_colors.items()}
    return ChartConfig(
        dpi=int(data.get("dpi", 200)),
        year_colors=year_colors,
        y_max_person_pad=int(data.get("y_max_person_pad", 4)),
        y_max_month_pad=int(data.get("y_max_month_pad", 3)),
    )


def _validate_unique_people(people: Sequence[PersonSpec]) -> None:
    seen_ids: set[str] = set()
    for person in people:
        if person.person_id in seen_ids:
            raise ConfigError(f"Duplicate person id: {person.person_id!r}")
        seen_ids.add(person.person_id)


def _require_non_empty_list(data: dict[str, Any], key: str) -> list[Any]:
    value = data.get(key)
    if not value or not isinstance(value, list):
        raise ConfigError(f"Configuration must include a non-empty '{key}' list")
    return value


def _parse_baselines(raw_baselines: Any) -> dict[int, int]:
    if not raw_baselines:
        return {}
    if not isinstance(raw_baselines, dict):
        raise ConfigError("'baselines' must be a mapping of year -> integer count")
    return {int(k): int(v) for k, v in raw_baselines.items()}


def load_config(path: str | Path) -> SummaryConfig:
    """Load and validate a summary YAML configuration file."""
    cfg_path = Path(path)
    if not cfg_path.is_file():
        raise ConfigError(f"Configuration file not found: {cfg_path}")
    with cfg_path.open("r", encoding="utf-8") as fh:
        raw = yaml.load(fh, Loader=_UniqueKeySafeLoader)
    if not isinstance(raw, dict):
        raise ConfigError(f"Configuration must be a YAML mapping: {cfg_path}")
    data = _expand_env_value(raw)

    tickets = tuple(_parse_ticket_source(entry) for entry in _require_non_empty_list(data, "tickets"))
    people = tuple(_parse_person_spec(entry, idx) for idx, entry in enumerate(_require_non_empty_list(data, "people")))
    _validate_unique_people(people)

    return SummaryConfig(
        title=str(data.get("title") or "GitHub Issue Log Summary"),
        metric_label=str(data.get("metric_label") or "Logged Events"),
        tickets=tickets,
        people=people,
        fetch=_parse_fetch_config(data.get("fetch")),
        baselines=_parse_baselines(data.get("baselines")),
        charts=_parse_chart_config(data.get("charts")),
    )


def _retry_sleep_seconds(headers: Any, attempt: int, backoff_factor: float) -> float:
    retry_after = headers.get("Retry-After") if headers and hasattr(headers, "get") else None
    if retry_after is not None:
        try:
            return max(0.0, float(retry_after))
        except (TypeError, ValueError):
            pass
    return backoff_factor * (2 ** (attempt - 1))


def _flatten_slurped_pages(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, list):
        return []
    items: list[dict[str, Any]] = []
    for entry in payload:
        if isinstance(entry, list):
            items.extend(x for x in entry if isinstance(x, dict))
        elif isinstance(entry, dict):
            items.append(entry)
    return items


def _parse_http_status_from_text(text: str) -> int | None:
    match = re.search(r"HTTP\s+(\d{3})", text)
    return int(match.group(1)) if match else None


class UrllibGitHubClient:
    """GitHub REST API client built on urllib with retries and pagination."""

    def __init__(
        self,
        token: str,
        api_base: str = GITHUB_API_BASE,
        timeout: float = 30.0,
        retries: int = 3,
        backoff_factor: float = 1.0,
    ) -> None:
        self._token = token
        self._api_base = api_base.rstrip("/")
        self._timeout = timeout
        self._retries = retries
        self._backoff_factor = backoff_factor

    def _request_json(self, url: str) -> tuple[Any, dict[str, str]]:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "User-Agent": "Hut10sqftIssueLogSummary",
        }
        req = urllib.request.Request(url, headers=headers)
        attempt = 0
        while True:
            try:
                with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                    body = resp.read().decode("utf-8")
                    resp_headers = {k: v for k, v in resp.headers.items()}
                    return json.loads(body), resp_headers
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
                if exc.code in TRANSIENT_HTTP_CODES and attempt < self._retries:
                    attempt += 1
                    sleep_sec = _retry_sleep_seconds(exc.headers, attempt, self._backoff_factor)
                    LOGGER.warning("Transient HTTP %d from %s; retrying in %.1fs", exc.code, url, sleep_sec)
                    time.sleep(sleep_sec)
                    continue
                raise GitHubApiError(
                    f"GitHub API HTTP {exc.code} for {url}: {err_body}",
                    status_code=exc.code,
                ) from exc
            except (urllib.error.URLError, TimeoutError) as exc:
                if attempt < self._retries:
                    attempt += 1
                    sleep_sec = self._backoff_factor * (2 ** (attempt - 1))
                    LOGGER.warning("Network error for %s (%s); retrying in %.1fs", url, exc, sleep_sec)
                    time.sleep(sleep_sec)
                    continue
                raise GitHubApiError(f"Network error for {url}: {exc}") from exc

    def _get_paginated(self, path: str) -> list[dict[str, Any]]:
        url: str | None = f"{self._api_base}/{path.lstrip('/')}"
        results: list[dict[str, Any]] = []
        while url:
            sep = "&" if "?" in url else "?"
            page_url = url if "per_page=" in url else f"{url}{sep}per_page=100"
            data, resp_headers = self._request_json(page_url)
            if isinstance(data, list):
                results.extend(item for item in data if isinstance(item, dict))
            link_hdr = resp_headers.get("Link") or resp_headers.get("link") or ""
            next_match = _LINK_NEXT_RE.search(link_hdr)
            url = next_match.group(1) if next_match else None
        return results

    def get_issue(self, repo: str, issue_number: int) -> dict[str, Any]:
        data, _ = self._request_json(f"{self._api_base}/repos/{repo}/issues/{issue_number}")
        if not isinstance(data, dict):
            raise GitHubApiError(f"Unexpected non-object response for {repo}#{issue_number}")
        return data

    def list_issue_comments(self, repo: str, issue_number: int) -> list[dict[str, Any]]:
        return self._get_paginated(f"repos/{repo}/issues/{issue_number}/comments")

    def list_sub_issues(self, repo: str, issue_number: int) -> list[dict[str, Any]]:
        return self._get_paginated(f"repos/{repo}/issues/{issue_number}/sub_issues")

    def list_timeline_events(self, repo: str, issue_number: int) -> list[dict[str, Any]]:
        return self._get_paginated(f"repos/{repo}/issues/{issue_number}/timeline")


class GhCliGitHubClient:
    """GitHub REST client delegating to the authenticated `gh api` CLI."""

    def __init__(self, gh_bin: str = "gh", timeout: float = 60.0) -> None:
        self._gh_bin = gh_bin
        self._timeout = timeout

    def _run_api(self, endpoint: str, paginate: bool = False) -> Any:
        cmd = [self._gh_bin, "api", "-H", f"X-GitHub-Api-Version: {GITHUB_API_VERSION}"]
        if paginate:
            cmd.extend(["--paginate", "--slurp"])
        cmd.append(endpoint)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self._timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise GitHubApiError(f"Failed executing gh api for {endpoint}: {exc}") from exc
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            raise GitHubApiError(
                f"gh api failed for {endpoint}: {err}",
                status_code=_parse_http_status_from_text(err),
            )
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise GitHubApiError(f"Invalid JSON from gh api for {endpoint}: {exc}") from exc

    def get_issue(self, repo: str, issue_number: int) -> dict[str, Any]:
        data = self._run_api(f"repos/{repo}/issues/{issue_number}", paginate=False)
        if not isinstance(data, dict):
            raise GitHubApiError(f"Unexpected non-object response for {repo}#{issue_number}")
        return data

    def list_issue_comments(self, repo: str, issue_number: int) -> list[dict[str, Any]]:
        payload = self._run_api(f"repos/{repo}/issues/{issue_number}/comments", paginate=True)
        return _flatten_slurped_pages(payload)

    def list_sub_issues(self, repo: str, issue_number: int) -> list[dict[str, Any]]:
        payload = self._run_api(f"repos/{repo}/issues/{issue_number}/sub_issues", paginate=True)
        return _flatten_slurped_pages(payload)

    def list_timeline_events(self, repo: str, issue_number: int) -> list[dict[str, Any]]:
        payload = self._run_api(f"repos/{repo}/issues/{issue_number}/timeline", paginate=True)
        return _flatten_slurped_pages(payload)


def create_default_github_client(token: str | None = None) -> GitHubClient:
    """Create a GitHub client from an explicit/env token or fall back to `gh`."""
    resolved_token = token or os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    if resolved_token:
        return UrllibGitHubClient(token=resolved_token)
    gh_path = shutil.which("gh")
    if gh_path:
        LOGGER.info("Using authenticated gh CLI (%s) for GitHub API requests", gh_path)
        return GhCliGitHubClient(gh_bin=gh_path)
    raise RuntimeError(
        "No GitHub authentication found. Set GITHUB_TOKEN/GH_TOKEN or install/authenticate the gh CLI."
    )


def _extract_repo_name(item: dict[str, Any]) -> str | None:
    repo_url = item.get("repository_url")
    if isinstance(repo_url, str):
        match = _GITHUB_API_REPO_RE.search(repo_url.strip())
        if match:
            return match.group(1)
    repo_obj = item.get("repository")
    if isinstance(repo_obj, dict) and repo_obj.get("full_name"):
        return str(repo_obj["full_name"]).strip()
    return None


def parse_issue_ref(item: dict[str, Any], default_repo: str) -> tuple[str, int] | None:
    """Resolve (owner/repo, issue_number) for same-repo or cross-repo issues."""
    if not isinstance(item, dict) or item.get("pull_request"):
        return None
    html_url = item.get("html_url")
    if isinstance(html_url, str):
        match = _GITHUB_ISSUE_URL_RE.match(html_url.strip())
        if match:
            return match.group(1), int(match.group(2))
    number = item.get("number")
    if number is None:
        return None
    return (_extract_repo_name(item) or default_repo), int(number)


def _safe_fetch_optional(
    func: Any,
    label: str,
    repo: str,
    issue_number: int,
) -> list[dict[str, Any]]:
    try:
        return list(func(repo, issue_number))
    except GitHubApiError as exc:
        if exc.status_code in OPTIONAL_ENDPOINT_HTTP_CODES:
            LOGGER.warning("Optional endpoint '%s' unavailable for %s#%d (%s)", label, repo, issue_number, exc)
            return []
        raise


def _record_linked_ref(
    item: dict[str, Any],
    default_repo: str,
    link_type: str,
    seen: set[tuple[str, int]],
    refs: list[tuple[str, int, str]],
    cached: dict[tuple[str, int], dict[str, Any]],
) -> None:
    parsed = parse_issue_ref(item, default_repo)
    if not parsed or parsed in seen:
        return
    seen.add(parsed)
    refs.append((parsed[0], parsed[1], link_type))
    if item.get("title") or item.get("body") is not None:
        cached[parsed] = dict(item)


def _collect_linked_refs(
    sub_issues: Sequence[dict[str, Any]],
    timeline_events: Sequence[dict[str, Any]],
    parent_ref: tuple[str, int],
) -> tuple[list[tuple[str, int, str]], dict[tuple[str, int], dict[str, Any]]]:
    """Collect unique linked issue refs preserving cross-repo identities."""
    seen: set[tuple[str, int]] = {parent_ref}
    refs: list[tuple[str, int, str]] = []
    cached: dict[tuple[str, int], dict[str, Any]] = {}
    default_repo = parent_ref[0]

    for item in sub_issues:
        _record_linked_ref(item, default_repo, "sub_issue", seen, refs, cached)

    for event in timeline_events:
        if event.get("event") != "cross-referenced":
            continue
        source_issue = (event.get("source") or {}).get("issue")
        if isinstance(source_issue, dict):
            _record_linked_ref(source_issue, default_repo, "cross_referenced", seen, refs, cached)
    return refs, cached


def _fetch_linked_issue_details(
    client: GitHubClient,
    refs: Sequence[tuple[str, int, str]],
    cached: dict[tuple[str, int], dict[str, Any]],
) -> list[dict[str, Any]]:
    details: list[dict[str, Any]] = []
    for repo, number, link_type in refs:
        issue_data = cached.get((repo, number))
        if not issue_data or "created_at" not in issue_data:
            try:
                issue_data = client.get_issue(repo, number)
            except GitHubApiError as exc:
                LOGGER.warning("Skipping inaccessible linked issue %s#%d (%s)", repo, number, exc)
                continue
        comments = _safe_fetch_optional(client.list_issue_comments, "comments", repo, number)
        details.append({
            "repo": repo,
            "number": number,
            "link_type": link_type,
            "issue": issue_data,
            "comments": comments,
        })
    return details


def fetch_ticket_bundle(
    client: GitHubClient,
    ticket: TicketSource,
    fetch_cfg: FetchConfig,
) -> dict[str, Any]:
    """Fetch a parent ticket, its comments, sub-issues, and timeline cross-refs."""
    parent_issue = client.get_issue(ticket.repo, ticket.issue)
    parent_comments = client.list_issue_comments(ticket.repo, ticket.issue)
    sub_issues = (
        _safe_fetch_optional(client.list_sub_issues, "sub_issues", ticket.repo, ticket.issue)
        if fetch_cfg.include_sub_issues
        else []
    )
    timeline = (
        _safe_fetch_optional(client.list_timeline_events, "timeline", ticket.repo, ticket.issue)
        if fetch_cfg.include_timeline_refs
        else []
    )
    refs, cached = _collect_linked_refs(sub_issues, timeline, (ticket.repo, ticket.issue))
    linked_issues = _fetch_linked_issue_details(client, refs, cached)
    LOGGER.info(
        "Fetched %s#%d (year=%d): %d comments, %d linked issues",
        ticket.repo,
        ticket.issue,
        ticket.year,
        len(parent_comments),
        len(linked_issues),
    )
    return {
        "year": ticket.year,
        "repo": ticket.repo,
        "issue_number": ticket.issue,
        "issue": parent_issue,
        "comments": parent_comments,
        "linked_issues": linked_issues,
    }


def _compile_single_alias(alias: str) -> re.Pattern[str]:
    stripped = alias.strip()
    if stripped.startswith("@"):
        return re.compile(rf"(?<![A-Za-z0-9_]){re.escape(stripped)}(?![A-Za-z0-9_])", re.IGNORECASE)
    if stripped.isascii():
        return re.compile(rf"(?<![A-Za-z0-9_]){re.escape(stripped)}(?![A-Za-z0-9_])", re.IGNORECASE)
    return re.compile(re.escape(stripped))


def compile_alias_patterns(people: Sequence[PersonSpec]) -> dict[str, list[re.Pattern[str]]]:
    """Compile matching regex patterns for each configured person and their aliases."""
    compiled: dict[str, list[re.Pattern[str]]] = {}
    for person in people:
        candidates = [person.person_id, *person.aliases]
        seen: set[str] = set()
        patterns: list[re.Pattern[str]] = []
        for cand in candidates:
            key = cand.lower()
            if key in seen:
                continue
            seen.add(key)
            patterns.append(_compile_single_alias(cand))
        compiled[person.person_id] = patterns
    return compiled


def match_people(
    text: str,
    compiled_patterns: dict[str, list[re.Pattern[str]]],
) -> list[str]:
    """Return canonical person IDs matched in text, preserving configured order."""
    if not text:
        return []
    matched: list[str] = []
    for person_id, patterns in compiled_patterns.items():
        if any(pattern.search(text) for pattern in patterns):
            matched.append(person_id)
    return matched


def _parse_iso_to_local_date(timestamp: str | None, tz: ZoneInfo) -> date | None:
    if not timestamp:
        return None
    normalized = timestamp.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.date()
    return dt.astimezone(tz).date()


def _extract_inline_date(text: str, fallback: date | None) -> date | None:
    match = _ISO_DATE_RE.search(text)
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return fallback
    return fallback


def _is_excluded(title: str, body: str, title_pats: Sequence[re.Pattern[str]], body_pats: Sequence[re.Pattern[str]]) -> bool:
    if title and any(p.search(title) for p in title_pats):
        return True
    if body and any(p.search(body) for p in body_pats):
        return True
    return False


def _clean_summary_text(text: str, max_len: int = 120) -> str:
    collapsed = re.sub(r"\s+", " ", text or "").strip(" -*\t")
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 3].rstrip() + "..."


def _mask_spans(text: str, spans: Sequence[tuple[int, int]]) -> str:
    if not spans:
        return text
    chars = list(text)
    for start, end in spans:
        for idx in range(start, end):
            chars[idx] = " "
    return "".join(chars)


def _collect_mentioned_issue_refs(comments: Sequence[dict[str, Any]], parent_repo: str) -> set[tuple[str, int]]:
    mentioned: set[tuple[str, int]] = set()
    for comment in comments:
        body = comment.get("body") or ""
        masked_spans: list[tuple[int, int]] = []
        for match in _ISSUE_URL_REF_RE.finditer(body):
            mentioned.add((match.group(1), int(match.group(2))))
            masked_spans.append(match.span())
        for match in _ISSUE_REPO_REF_RE.finditer(body):
            mentioned.add((match.group(1), int(match.group(2))))
            masked_spans.append(match.span())
        masked_body = _mask_spans(body, masked_spans)
        for num in _ISSUE_SHORT_REF_RE.findall(masked_body):
            mentioned.add((parent_repo, int(num)))
    return mentioned


def _extract_parent_body_candidates(
    bundle: dict[str, Any],
    compiled_aliases: dict[str, list[re.Pattern[str]]],
    body_pats: Sequence[re.Pattern[str]],
    tz: ZoneInfo,
) -> list[dict[str, Any]]:
    issue = bundle.get("issue") or {}
    body = issue.get("body") or ""
    default_date = _parse_iso_to_local_date(issue.get("created_at"), tz)
    year = int(bundle["year"])
    ref = f"#{bundle['issue_number']}-body"
    candidates: list[dict[str, Any]] = []
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or _is_excluded("", stripped, (), body_pats):
            continue
        people = match_people(stripped, compiled_aliases)
        if not people:
            continue
        ev_date = _extract_inline_date(stripped, default_date)
        if ev_date is None:
            continue
        for person_id in people:
            candidates.append({
                "year": year,
                "month": ev_date.month,
                "date": ev_date.isoformat(),
                "person": person_id,
                "category": "Uncategorized",
                "summary": _clean_summary_text(stripped),
                "source_ref": ref,
                "_origin": "parent_body",
            })
    return candidates


def _extract_comment_candidates(
    bundle: dict[str, Any],
    compiled_aliases: dict[str, list[re.Pattern[str]]],
    body_pats: Sequence[re.Pattern[str]],
    tz: ZoneInfo,
) -> list[dict[str, Any]]:
    year = int(bundle["year"])
    issue_num = bundle["issue_number"]
    candidates: list[dict[str, Any]] = []
    for idx, comment in enumerate(bundle.get("comments") or [], start=1):
        body = comment.get("body") or ""
        if not body.strip() or _is_excluded("", body, (), body_pats):
            continue
        people = match_people(body, compiled_aliases)
        if not people:
            continue
        created_date = _parse_iso_to_local_date(comment.get("created_at"), tz)
        ev_date = _extract_inline_date(body, created_date)
        if ev_date is None:
            continue
        ref = f"#{issue_num}-c{idx}"
        parent_ref = (str(bundle["repo"]), int(issue_num))
        for person_id in people:
            candidates.append({
                "year": year,
                "month": ev_date.month,
                "date": ev_date.isoformat(),
                "person": person_id,
                "category": "Uncategorized",
                "summary": _clean_summary_text(body),
                "source_ref": ref,
                "_origin": "parent_comment",
                "_parent_ref": parent_ref,
            })
    return candidates


def _linked_issue_to_candidates(
    linked: dict[str, Any],
    year: int,
    parent_repo: str,
    mentioned: set[tuple[str, int]],
    compiled_aliases: dict[str, list[re.Pattern[str]]],
    title_pats: Sequence[re.Pattern[str]],
    body_pats: Sequence[re.Pattern[str]],
    tz: ZoneInfo,
) -> list[dict[str, Any]]:
    repo = str(linked["repo"])
    num = int(linked["number"])
    if (repo, num) in mentioned:
        return []
    issue = linked.get("issue") or {}
    title = issue.get("title") or ""
    body = issue.get("body") or ""
    if _is_excluded(title, body, title_pats, body_pats):
        return []
    ev_date = _parse_iso_to_local_date(issue.get("created_at"), tz)
    if ev_date is None:
        return []
    ref_prefix = f"#{num}" if repo == parent_repo else f"{repo}#{num}"
    link_tag = linked.get("link_type", "linked")
    summary = _clean_summary_text(title or body)
    return [
        {
            "year": year,
            "month": ev_date.month,
            "date": ev_date.isoformat(),
            "person": person_id,
            "category": "Uncategorized",
            "summary": summary,
            "source_ref": f"{ref_prefix} ({link_tag})",
            "_origin": "linked_issue",
        }
        for person_id in match_people(f"{title}\n{body}", compiled_aliases)
    ]


def _extract_linked_candidates(
    bundle: dict[str, Any],
    compiled_aliases: dict[str, list[re.Pattern[str]]],
    title_pats: Sequence[re.Pattern[str]],
    body_pats: Sequence[re.Pattern[str]],
    tz: ZoneInfo,
) -> list[dict[str, Any]]:
    year = int(bundle["year"])
    parent_repo = str(bundle["repo"])
    mentioned = _collect_mentioned_issue_refs(bundle.get("comments") or [], parent_repo)
    candidates: list[dict[str, Any]] = []
    for linked in bundle.get("linked_issues") or []:
        candidates.extend(
            _linked_issue_to_candidates(
                linked, year, parent_repo, mentioned, compiled_aliases, title_pats, body_pats, tz
            )
        )
    return candidates


def _can_merge_followup(
    prev: dict[str, Any],
    row: dict[str, Any],
    window_days: int,
) -> bool:
    if window_days <= 0:
        return False
    if prev["year"] != row["year"] or prev["person"] != row["person"]:
        return False
    if prev.get("_parent_ref") != row.get("_parent_ref"):
        return False
    day_gap = (date.fromisoformat(row["date"]) - date.fromisoformat(prev["date"])).days
    return day_gap <= window_days


def _finalize_collapsed_event(row: dict[str, Any]) -> dict[str, Any]:
    cleaned = {k: v for k, v in row.items() if not k.startswith("_")}
    if "_source_refs" in row:
        cleaned["source_ref"] = "/".join(row["_source_refs"])
    return cleaned


def _collapse_followup_events(
    candidates: Sequence[dict[str, Any]],
    window_days: int,
) -> list[dict[str, Any]]:
    """Collapse consecutive parent-comment follow-ups within window_days."""
    if not candidates:
        return []
    ordered = sorted(candidates, key=lambda r: (r["year"], r["person"], r["date"], r["source_ref"]))
    merged: list[dict[str, Any]] = []
    last_comment: dict[tuple[int, str, Any], dict[str, Any]] = {}
    for item in ordered:
        if item.get("_origin") != "parent_comment":
            merged.append(dict(item))
            continue
        key = (item["year"], item["person"], item.get("_parent_ref"))
        prev = last_comment.get(key)
        if prev is not None and _can_merge_followup(prev, item, window_days):
            if item["source_ref"] not in prev["_source_refs"]:
                prev["_source_refs"].append(item["source_ref"])
            continue
        row = dict(item)
        row["_source_refs"] = [item["source_ref"]]
        merged.append(row)
        last_comment[key] = row

    cleaned = [_finalize_collapsed_event(r) for r in merged]
    return sorted(cleaned, key=lambda r: (r["year"], r["month"], r["date"], r["person"], r["source_ref"]))


def extract_events(
    bundles: Sequence[dict[str, Any]],
    config: SummaryConfig,
) -> list[dict[str, Any]]:
    """Extract normalized candidate events from fetched ticket bundles."""
    compiled_aliases = compile_alias_patterns(config.people)
    title_pats = [re.compile(p, re.IGNORECASE) for p in config.fetch.exclude_title_patterns]
    body_pats = [re.compile(p, re.IGNORECASE) for p in config.fetch.exclude_body_patterns]
    tz = ZoneInfo(config.fetch.timezone)

    candidates: list[dict[str, Any]] = []
    for bundle in bundles:
        candidates.extend(_extract_parent_body_candidates(bundle, compiled_aliases, body_pats, tz))
        candidates.extend(_extract_comment_candidates(bundle, compiled_aliases, body_pats, tz))
        candidates.extend(_extract_linked_candidates(bundle, compiled_aliases, title_pats, body_pats, tz))

    return _collapse_followup_events(candidates, config.fetch.dedup_window_days)


def write_events_csv(events: Sequence[dict[str, Any]], path: str | Path) -> Path:
    """Write events to a UTF-8 CSV file using the standard schema."""
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDNAMES)
        writer.writeheader()
        for row in events:
            writer.writerow({field: row.get(field, "") for field in CSV_FIELDNAMES})
    return out_path


def _resolve_person_id(
    raw_person: str,
    valid_ids: set[str],
    compiled_aliases: dict[str, list[re.Pattern[str]]],
) -> str:
    candidate = raw_person.strip()
    if candidate in valid_ids:
        return candidate
    matched = match_people(candidate, compiled_aliases)
    if len(matched) == 1:
        return matched[0]
    raise ConfigError(f"Unknown or ambiguous person value in CSV: {raw_person!r}")


def load_events_csv(path: str | Path, config: SummaryConfig) -> list[dict[str, Any]]:
    """Load and validate an events CSV against the configured years and people."""
    csv_path = Path(path)
    if not csv_path.is_file():
        raise FileNotFoundError(f"Events CSV not found: {csv_path}")
    valid_years = set(config.years)
    valid_ids = set(config.person_ids)
    compiled_aliases = compile_alias_patterns(config.people)
    events: list[dict[str, Any]] = []
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for line_no, raw in enumerate(reader, start=2):
            year = int(raw["year"])
            month = int(raw["month"])
            if year not in valid_years:
                raise ConfigError(f"CSV line {line_no}: year {year} not in configured years {sorted(valid_years)}")
            if month not in MONTHS:
                raise ConfigError(f"CSV line {line_no}: invalid month {month}")
            person = _resolve_person_id(raw["person"], valid_ids, compiled_aliases)
            events.append({
                "year": year,
                "month": month,
                "date": raw.get("date", ""),
                "person": person,
                "category": (raw.get("category") or "Uncategorized").strip() or "Uncategorized",
                "summary": raw.get("summary", ""),
                "source_ref": raw.get("source_ref", ""),
            })
    return events


def aggregate_events(events: Sequence[dict[str, Any]], config: SummaryConfig) -> dict[str, Any]:
    """Compute per-year, per-month, per-person, and per-category aggregates."""
    by_year_person: dict[tuple[int, str], int] = defaultdict(int)
    by_year_month_person: dict[tuple[int, int, str], int] = defaultdict(int)
    by_month_person: dict[tuple[int, str], int] = defaultdict(int)
    by_person: dict[str, int] = defaultdict(int)
    by_year: dict[int, int] = defaultdict(int)
    by_year_cat: dict[tuple[int, str], int] = defaultdict(int)

    for event in events:
        y = int(event["year"])
        m = int(event["month"])
        p = str(event["person"])
        cat = str(event.get("category") or "Uncategorized")
        by_year_person[(y, p)] += 1
        by_year_month_person[(y, m, p)] += 1
        by_month_person[(m, p)] += 1
        by_person[p] += 1
        by_year[y] += 1
        by_year_cat[(y, cat)] += 1

    return {
        "yp": by_year_person,
        "ymp": by_year_month_person,
        "mp": by_month_person,
        "p": by_person,
        "y": by_year,
        "yc": by_year_cat,
        "years": config.years,
        "people": config.person_ids,
    }


def _import_plot_libs() -> tuple[Any, Any, Any]:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import matplotlib.ticker as mticker
        import numpy as np
    except ImportError as exc:
        raise RuntimeError(
            "Chart generation requires optional dependencies. "
            "Install them with: pip install 'hut_10sqft_lib[charts]'"
        ) from exc
    return plt, mticker, np


def _style_2d_axes(ax: Any, mticker: Any, y_max: float) -> None:
    ax.set_ylim(0, max(1, y_max))
    ax.yaxis.set_major_locator(mticker.MaxNLocator(integer=True))
    ax.grid(axis="y", color="#D8D8D8", linewidth=0.8, zorder=0)
    ax.set_axisbelow(True)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.spines["left"].set_color("#888888")
    ax.spines["bottom"].set_color("#333333")


def _plot_yearly_per_person(
    plt: Any,
    mticker: Any,
    np: Any,
    agg: dict[str, Any],
    config: SummaryConfig,
    year: int,
    y_max: int,
    out_dir: Path,
) -> Path:
    people = config.person_ids
    colors = config.person_colors
    vals = [agg["yp"][(year, p)] for p in people]
    total = sum(vals)
    x = np.arange(len(people))

    fig, ax = plt.subplots(figsize=(6.8, 4.6))
    bars = ax.bar(
        x, vals, width=0.58,
        color=[colors[p] for p in people],
        edgecolor="white", linewidth=0.6, zorder=3,
    )
    for bar, val in zip(bars, vals):
        if val > 0:
            ax.text(
                bar.get_x() + bar.get_width() / 2, val + 0.55, str(val),
                ha="center", va="bottom", fontsize=11, fontweight="bold", color="#222222",
            )
    ax.set_xticks(x)
    ax.set_xticklabels(people, fontsize=11.5, fontweight="bold")
    ax.set_xlabel("Person", labelpad=8)
    ax.set_ylabel("Occurrences", labelpad=8)
    ax.set_title(f"{year} {config.metric_label} per Person (Total: {total})", pad=14)
    _style_2d_axes(ax, mticker, y_max)
    fig.tight_layout()
    out_path = out_dir / f"{year}_per_person.png"
    fig.savefig(out_path, dpi=config.charts.dpi, bbox_inches="tight")
    plt.close(fig)
    return out_path


def _plot_yearly_monthly(
    plt: Any,
    mticker: Any,
    np: Any,
    agg: dict[str, Any],
    config: SummaryConfig,
    year: int,
    y_max: int,
    out_dir: Path,
) -> Path:
    people = config.person_ids
    colors = config.person_colors
    x = np.arange(len(MONTHS))
    bottom = np.zeros(len(MONTHS))
    total = agg["y"][year]

    fig, ax = plt.subplots(figsize=(8.8, 4.9))
    for p in people:
        vals = np.array([agg["ymp"][(year, m, p)] for m in MONTHS], dtype=float)
        ax.bar(
            x, vals, bottom=bottom, width=0.66, color=colors[p],
            label=p, edgecolor="white", linewidth=0.4, zorder=3,
        )
        bottom += vals
    for idx, tot in enumerate(bottom):
        if tot > 0:
            ax.text(
                idx, tot + 0.35, str(int(tot)),
                ha="center", va="bottom", fontsize=9.5, fontweight="bold", color="#222222",
            )
    ax.set_xticks(x)
    ax.set_xticklabels(MONTH_LABELS)
    ax.set_xlabel("Month", labelpad=8)
    ax.set_ylabel("Occurrences", labelpad=8)
    ax.set_title(f"{year} {config.metric_label} per Month per Person (Total: {total})", pad=30)
    ax.legend(
        ncol=min(len(people), 6), loc="upper center", bbox_to_anchor=(0.5, 1.11),
        frameon=False, fontsize=10.5, handlelength=1.4,
    )
    _style_2d_axes(ax, mticker, y_max)
    fig.tight_layout()
    out_path = out_dir / f"{year}_per_month_per_person.png"
    fig.savefig(out_path, dpi=config.charts.dpi, bbox_inches="tight")
    plt.close(fig)
    return out_path


def _plot_multi_year_per_person_2d(
    plt: Any,
    mticker: Any,
    np: Any,
    agg: dict[str, Any],
    config: SummaryConfig,
    out_dir: Path,
) -> Path:
    years = config.years
    people = config.person_ids
    colors = config.person_colors
    year_colors = config.year_color_map
    span = f"{len(years)}yr"
    label_span = f"{years[0]}–{years[-1]}" if len(years) > 1 else str(years[0])
    width = min(0.75 / max(len(years), 1), 0.30)
    center = (len(years) - 1) / 2.0
    x = np.arange(len(people))
    total_all = sum(agg["y"].values())
    max_single = max((agg["yp"][(y, p)] for y in years for p in people), default=0)

    fig, ax = plt.subplots(figsize=(8.6, 5.2))
    for i, y in enumerate(years):
        vals = [agg["yp"][(y, p)] for p in people]
        offset = (i - center) * width
        bars = ax.bar(
            x + offset, vals, width=width, color=year_colors[y],
            label=f"{y} (n={agg['y'][y]})", edgecolor="white", linewidth=0.6, zorder=3,
        )
        for bar, val in zip(bars, vals):
            ax.text(
                bar.get_x() + bar.get_width() / 2, val + 0.45, str(val),
                ha="center", va="bottom", fontsize=9, color="#222222",
            )
    for idx, p in enumerate(people):
        cluster_top = max((agg["yp"][(y, p)] for y in years), default=0)
        ax.text(
            idx, cluster_top + 3.0, f"{len(years)}-yr:\n{agg['p'][p]}",
            ha="center", va="bottom", fontsize=9.2, fontweight="bold", color="#222222",
            bbox=dict(boxstyle="round,pad=0.22", facecolor="#FAFAFA", edgecolor=colors[p], linewidth=1.3),
        )
    ax.set_xticks(x)
    ax.set_xticklabels(people, fontsize=12, fontweight="bold")
    ax.set_xlabel("Person", labelpad=8)
    ax.set_ylabel("Occurrences", labelpad=8)
    ax.set_title(f"{label_span} {config.metric_label} per Person (Total: {total_all})", pad=30)
    ax.legend(ncol=min(len(years), 5), loc="upper center", bbox_to_anchor=(0.5, 1.11), frameon=False, fontsize=10.5)
    _style_2d_axes(ax, mticker, max_single + 8)
    fig.tight_layout()
    out_path = out_dir / f"{span}_per_person_2d.png"
    fig.savefig(out_path, dpi=config.charts.dpi, bbox_inches="tight")
    plt.close(fig)
    return out_path


def _plot_multi_year_monthly_2d(
    plt: Any,
    mticker: Any,
    np: Any,
    agg: dict[str, Any],
    config: SummaryConfig,
    out_dir: Path,
) -> Path:
    years = config.years
    people = config.person_ids
    colors = config.person_colors
    span = f"{len(years)}yr"
    label_span = f"{years[0]}–{years[-1]}" if len(years) > 1 else str(years[0])
    x = np.arange(len(MONTHS))
    bottom = np.zeros(len(MONTHS))
    total_all = sum(agg["y"].values())

    fig, ax = plt.subplots(figsize=(9.2, 5.2))
    for p in people:
        vals = np.array([agg["mp"][(m, p)] for m in MONTHS], dtype=float)
        ax.bar(
            x, vals, bottom=bottom, width=0.66, color=colors[p],
            label=p, edgecolor="white", linewidth=0.45, zorder=3,
        )
        bottom += vals
    for idx, tot in enumerate(bottom):
        if tot > 0:
            ax.text(
                idx, tot + 0.45, str(int(tot)),
                ha="center", va="bottom", fontsize=9.5, fontweight="bold", color="#222222",
            )
    ax.set_xticks(x)
    ax.set_xticklabels(MONTH_LABELS)
    ax.set_xlabel("Month", labelpad=8)
    ax.set_ylabel(f"Occurrences ({label_span} Combined)", labelpad=8)
    ax.set_title(
        f"{label_span} Combined {config.metric_label} per Month per Person (Total: {total_all})",
        pad=30,
    )
    ax.legend(
        ncol=min(len(people), 6), loc="upper center", bbox_to_anchor=(0.5, 1.11),
        frameon=False, fontsize=10.5, handlelength=1.4,
    )
    _style_2d_axes(ax, mticker, int(np.max(bottom)) + 4)
    fig.tight_layout()
    out_path = out_dir / f"{span}_per_month_per_person_2d.png"
    fig.savefig(out_path, dpi=config.charts.dpi, bbox_inches="tight")
    plt.close(fig)
    return out_path


def _plot_multi_year_monthly_3d(
    plt: Any,
    mticker: Any,
    agg: dict[str, Any],
    config: SummaryConfig,
    out_dir: Path,
) -> Path:
    years = config.years
    people = config.person_ids
    colors = config.person_colors
    span = f"{len(years)}yr"
    label_span = f"{years[0]}–{years[-1]}" if len(years) > 1 else str(years[0])
    total_all = sum(agg["y"].values())
    # Place newest year in front so earlier/taller years remain visible.
    years_order = list(reversed(years))
    dx, dy = 0.62, 0.46
    z_max = 0.0

    fig = plt.figure(figsize=(12.2, 7.6))
    ax = fig.add_subplot(111, projection="3d")
    for y_idx, y in enumerate(years_order):
        for m_idx, m in enumerate(MONTHS):
            z_bottom = 0.0
            for p in people:
                dz = float(agg["ymp"][(y, m, p)])
                if dz <= 0:
                    continue
                ax.bar3d(
                    m_idx + 1 - dx / 2, y_idx - dy / 2, z_bottom, dx, dy, dz,
                    color=colors[p], edgecolor="white", linewidth=0.35, alpha=0.95, shade=True,
                )
                z_bottom += dz
            z_max = max(z_max, z_bottom)

    handles = [plt.Rectangle((0, 0), 1, 1, facecolor=colors[p], edgecolor="white") for p in people]
    ax.legend(
        handles, people, ncol=min(len(people), 6), loc="upper center",
        bbox_to_anchor=(0.5, 0.96), frameon=False, fontsize=11, handlelength=1.4,
    )
    ax.set_xticks(MONTHS)
    ax.set_xticklabels(MONTH_LABELS, fontsize=9.5)
    ax.set_yticks(range(len(years_order)))
    ax.set_yticklabels([str(y) for y in years_order], fontsize=10.5, fontweight="bold")
    ax.set_zlim(0, max(1, int(z_max) + 2))
    ax.zaxis.set_major_locator(mticker.MaxNLocator(integer=True))
    ax.set_xlabel("Month", labelpad=11, fontsize=11, fontweight="bold")
    ax.set_ylabel("Year", labelpad=11, fontsize=11, fontweight="bold")
    ax.set_zlabel("Occurrences", labelpad=8, fontsize=11, fontweight="bold")
    ax.set_box_aspect((1.9, 1.0, 0.95))
    ax.view_init(elev=26, azim=-58)
    for axis in (ax.xaxis, ax.yaxis, ax.zaxis):
        axis.pane.fill = True
        axis.pane.set_facecolor((0.97, 0.97, 0.98, 1.0))
        axis.pane.set_edgecolor("#CCCCCC")
        axis._axinfo["grid"]["color"] = (0.82, 0.82, 0.82, 0.8)

    fig.suptitle(
        f"{label_span} {config.metric_label} per Month per Person — 3D View (Total: {total_all})",
        fontsize=14, fontweight="bold", y=0.98,
    )
    fig.subplots_adjust(left=0.04, right=0.94, bottom=0.06, top=0.90)
    out_path = out_dir / f"{span}_per_month_per_person_3d.png"
    fig.savefig(out_path, dpi=config.charts.dpi, bbox_inches="tight")
    plt.close(fig)
    return out_path


def generate_charts(
    agg: dict[str, Any],
    config: SummaryConfig,
    out_dir: str | Path,
) -> dict[str, Path]:
    """Generate per-year and multi-year 2D/3D PNG charts into out_dir."""
    plt, mticker, np = _import_plot_libs()
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    plt.rcParams.update({
        "font.family": "DejaVu Sans",
        "font.size": 10.5,
        "axes.titlesize": 13.5,
        "axes.titleweight": "bold",
        "axes.labelsize": 11,
        "figure.facecolor": "white",
        "axes.facecolor": "white",
    })

    years = config.years
    people = config.person_ids
    max_yp = max((agg["yp"][(y, p)] for y in years for p in people), default=0)
    max_ym = max(
        (sum(agg["ymp"][(y, m, p)] for p in people) for y in years for m in MONTHS),
        default=0,
    )
    y_max_person = max_yp + config.charts.y_max_person_pad
    y_max_month = max_ym + config.charts.y_max_month_pad

    paths: dict[str, Path] = {}
    for year in years:
        paths[f"{year}_per_person"] = _plot_yearly_per_person(
            plt, mticker, np, agg, config, year, y_max_person, target_dir
        )
        paths[f"{year}_per_month_per_person"] = _plot_yearly_monthly(
            plt, mticker, np, agg, config, year, y_max_month, target_dir
        )

    span = f"{len(years)}yr"
    paths[f"{span}_per_person_2d"] = _plot_multi_year_per_person_2d(
        plt, mticker, np, agg, config, target_dir
    )
    paths[f"{span}_per_month_per_person_2d"] = _plot_multi_year_monthly_2d(
        plt, mticker, np, agg, config, target_dir
    )
    paths[f"{span}_per_month_per_person_3d"] = _plot_multi_year_monthly_3d(
        plt, mticker, agg, config, target_dir
    )
    return paths


def _format_summary_table(agg: dict[str, Any], config: SummaryConfig) -> list[str]:
    people = config.person_ids
    years = config.years
    lines = [
        "| Year | " + " | ".join(people) + " | Total |",
        "| --- | " + " | ".join("---:" for _ in people) + " | ---: |",
    ]
    for year in years:
        vals = [agg["yp"][(year, p)] for p in people]
        lines.append(f"| {year} | " + " | ".join(str(v) for v in vals) + f" | **{sum(vals)}** |")
    totals = [agg["p"][p] for p in people]
    lines.append(
        f"| **Total ({len(years)}-yr)** | "
        + " | ".join(f"**{v}**" for v in totals)
        + f" | **{sum(totals)}** |"
    )
    return lines


def _format_monthly_table(
    people: Sequence[str],
    lookup: dict[tuple[int, str], int],
) -> list[str]:
    lines = [
        "| Month | " + " | ".join(people) + " | Total |",
        "| --- | " + " | ".join("---:" for _ in people) + " | ---: |",
    ]
    for m in MONTHS:
        vals = [lookup.get((m, p), 0) for p in people]
        lines.append(f"| {MONTH_LABELS[m - 1]} | " + " | ".join(str(v) for v in vals) + f" | **{sum(vals)}** |")
    return lines


def _append_chart_images(
    lines: list[str],
    charts: dict[str, Path],
    items: Sequence[tuple[str, str]],
    prefix: str,
) -> None:
    for key, alt in items:
        if key in charts:
            link = f"{prefix}/{charts[key].name}" if prefix else charts[key].name
            lines.extend([f"![{alt}]({link})", ""])


def _format_category_section(agg: dict[str, Any], years: Sequence[int]) -> list[str]:
    cats = sorted({cat for (_, cat) in agg["yc"].keys()})
    if not cats:
        return []
    lines = [
        "## Breakdown by Category",
        "",
        "| Category | " + " | ".join(str(y) for y in years) + " | Total |",
        "| --- | " + " | ".join("---:" for _ in years) + " | ---: |",
    ]
    for cat in cats:
        vals = [agg["yc"][(y, cat)] for y in years]
        lines.append(f"| {cat} | " + " | ".join(str(v) for v in vals) + f" | **{sum(vals)}** |")
    lines.append("")
    return lines


def _format_baselines_section(baselines: dict[int, int]) -> list[str]:
    if not baselines:
        return []
    lines = ["## Historical Baselines", "", "| Year | Total |", "| --- | ---: |"]
    for year in sorted(baselines):
        lines.append(f"| {year} | {baselines[year]} |")
    lines.append("")
    return lines


def render_markdown_summary(
    agg: dict[str, Any],
    config: SummaryConfig,
    chart_paths: dict[str, Path] | None = None,
    relative_chart_prefix: str = "charts",
) -> str:
    """Render a complete Markdown report with tables and optional chart links."""
    years = config.years
    people = config.person_ids
    span = f"{len(years)}yr"
    charts = chart_paths or {}
    lines: list[str] = [f"# {config.title}", ""]
    lines.extend(_format_baselines_section(config.baselines))
    lines.extend(["## Summary per Year per Person", ""])
    lines.extend(_format_summary_table(agg, config))
    lines.append("")

    for year in years:
        lines.extend([f"## {year}", ""])
        _append_chart_images(
            lines,
            charts,
            (
                (f"{year}_per_person", f"{year} {config.metric_label} per Person"),
                (f"{year}_per_month_per_person", f"{year} {config.metric_label} per Month per Person"),
            ),
            relative_chart_prefix,
        )
        lookup = {(m, p): agg["ymp"][(year, m, p)] for m in MONTHS for p in people}
        lines.extend(_format_monthly_table(people, lookup))
        lines.append("")

    label_span = f"{years[0]}–{years[-1]}" if len(years) > 1 else str(years[0])
    lines.extend([f"## Combined {label_span} Overview", ""])
    _append_chart_images(
        lines,
        charts,
        (
            (f"{span}_per_person_2d", f"{label_span} {config.metric_label} per Person (2D)"),
            (f"{span}_per_month_per_person_2d", f"{label_span} {config.metric_label} per Month per Person (2D)"),
            (f"{span}_per_month_per_person_3d", f"{label_span} {config.metric_label} per Month per Person (3D)"),
        ),
        relative_chart_prefix,
    )
    lines.extend(_format_monthly_table(people, dict(agg["mp"])))
    lines.append("")
    lines.extend(_format_category_section(agg, years))

    return "\n".join(lines).rstrip() + "\n"


def create_portable_bundle(
    markdown_content: str,
    chart_paths: dict[str, Path],
    bundle_path: str | Path,
    markdown_filename: str = "summary.md",
) -> Path:
    """Create a .tar.gz containing the Markdown summary and relative charts/ PNGs."""
    out_path = Path(bundle_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    md_bytes = markdown_content.encode("utf-8")

    with tarfile.open(out_path, mode="w:gz") as tar:
        md_info = tarfile.TarInfo(name=markdown_filename)
        md_info.size = len(md_bytes)
        md_info.mtime = int(time.time())
        tar.addfile(md_info, io.BytesIO(md_bytes))
        for chart_file in sorted(chart_paths.values(), key=lambda p: p.name):
            tar.add(chart_file, arcname=f"charts/{chart_file.name}")
    return out_path


def _add_render_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--markdown-out", default=None, help="Output path for Markdown summary")
    parser.add_argument("--bundle-out", default=None, help="Output path for portable .tar.gz bundle")
    parser.add_argument("--no-charts", action="store_true", help="Skip chart PNG generation")


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="issue-log-summary",
        description="Fetch GitHub issue logs and generate multi-year summary charts and reports.",
    )
    parser.add_argument("--log-level", default="INFO", help="Logging level (default: INFO)")
    subparsers = parser.add_subparsers(dest="command", required=True)

    fetch_parser = subparsers.add_parser("fetch", help="Fetch GitHub tickets and write a draft CSV")
    fetch_parser.add_argument("--config", required=True, help="Path to YAML configuration file")
    fetch_parser.add_argument("--csv-out", required=True, help="Output path for draft events CSV")
    fetch_parser.add_argument("--raw-out", default=None, help="Optional path to dump raw fetched JSON")
    fetch_parser.add_argument("--token", default=None, help="GitHub token (defaults to env or gh CLI)")

    render_parser = subparsers.add_parser("render", help="Render charts and report from an events CSV")
    render_parser.add_argument("--config", required=True, help="Path to YAML configuration file")
    render_parser.add_argument("--csv", required=True, help="Path to curated or draft events CSV")
    render_parser.add_argument("--out-dir", required=True, help="Directory to write generated charts")
    _add_render_args(render_parser)

    run_parser = subparsers.add_parser("run", help="Fetch GitHub tickets and immediately render report")
    run_parser.add_argument("--config", required=True, help="Path to YAML configuration file")
    run_parser.add_argument("--out-dir", required=True, help="Directory to write generated charts")
    run_parser.add_argument("--csv-out", default=None, help="Optional path for draft events CSV")
    run_parser.add_argument("--raw-out", default=None, help="Optional path for raw fetched JSON")
    run_parser.add_argument("--token", default=None, help="GitHub token (defaults to env or gh CLI)")
    _add_render_args(run_parser)

    return parser


def _cmd_fetch(args: argparse.Namespace, config: SummaryConfig) -> list[dict[str, Any]]:
    client = create_default_github_client(token=args.token)
    bundles = [fetch_ticket_bundle(client, ticket, config.fetch) for ticket in config.tickets]
    if args.raw_out:
        raw_path = Path(args.raw_out)
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        raw_path.write_text(json.dumps(bundles, indent=2, ensure_ascii=False), encoding="utf-8")
        LOGGER.info("Wrote raw bundle JSON to %s", raw_path)
    events = extract_events(bundles, config)
    if args.csv_out:
        csv_path = write_events_csv(events, args.csv_out)
        LOGGER.info("Wrote %d draft events to %s", len(events), csv_path)
    return events


def _compute_relative_chart_prefix(out_dir: str | Path, markdown_out: str | Path | None) -> str:
    base_dir = Path(markdown_out).resolve().parent if markdown_out else Path.cwd().resolve()
    rel = Path(os.path.relpath(Path(out_dir).resolve(), base_dir)).as_posix()
    return "" if rel == "." else rel


def _cmd_render(args: argparse.Namespace, config: SummaryConfig, events: Sequence[dict[str, Any]]) -> None:
    agg = aggregate_events(events, config)
    chart_paths: dict[str, Path] = {}
    if not args.no_charts:
        chart_paths = generate_charts(agg, config, args.out_dir)
        LOGGER.info("Generated %d charts in %s", len(chart_paths), args.out_dir)
    local_prefix = _compute_relative_chart_prefix(args.out_dir, args.markdown_out)
    md_content = render_markdown_summary(
        agg, config, chart_paths=chart_paths, relative_chart_prefix=local_prefix
    )
    if args.markdown_out:
        md_path = Path(args.markdown_out)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(md_content, encoding="utf-8")
        LOGGER.info("Wrote Markdown summary to %s", md_path)
    if args.bundle_out:
        bundle_md = render_markdown_summary(
            agg, config, chart_paths=chart_paths, relative_chart_prefix="charts"
        )
        bundle_path = create_portable_bundle(bundle_md, chart_paths, args.bundle_out)
        LOGGER.info("Wrote portable bundle to %s", bundle_path)
    if not args.markdown_out and not args.bundle_out:
        sys.stdout.write(md_content)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(levelname)s %(name)s: %(message)s",
    )
    config = load_config(args.config)
    if args.command == "fetch":
        _cmd_fetch(args, config)
    elif args.command == "render":
        events = load_events_csv(args.csv, config)
        _cmd_render(args, config, events)
    elif args.command == "run":
        events = _cmd_fetch(args, config)
        _cmd_render(args, config, events)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
