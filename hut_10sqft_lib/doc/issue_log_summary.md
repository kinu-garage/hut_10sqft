# GitHub Issue Log Summary (`issue_log_summary`)

Guide for [`hut_10sqft_lib.issue_log_summary`](../hut_10sqft_lib/issue_log_summary.py),
a generic, config-driven CLI for summarizing multi-year GitHub tracking issues
into CSV datasets, 2D/3D PNG charts, Markdown reports, and portable archives.

## What can it do?

- **Fetches parent issues, sub-issues, and cross-references:** Gathers the parent
  issue body and comments, native GitHub `sub_issues`, and `timeline`
  `cross-referenced` issues. Cross-repo links are resolved via
  `repository_url`/`html_url` rather than assuming the parent repository.
- **Extracts and deduplicates draft events:** Matches configured person aliases
  (ASCII word boundaries, `@handle` mentions, and non-ASCII literals), filters
  optional exclusion regexes, skips linked issues already mentioned in parent
  comments, and collapses consecutive follow-up comments within a configurable
  window.
- **Generates multi-year charts:** Produces per-year bar and stacked monthly
  charts with shared Y-axes across years, a grouped multi-year 2D chart with
  total badges, a combined monthly stacked 2D chart, and a 3D Month × Year ×
  Occurrence stacked chart.
- **Creates Markdown reports and portable bundles:** Emits Markdown tables with
  optional historical baselines and category breakdowns, and can pack the report
  plus `charts/*.png` into a single `.tar.gz` archive using relative paths.

## Prerequisites

Install the optional `[charts]` extra when generating PNG charts:

```bash
pip install -e "hut_10sqft_lib[charts]"
```

For `fetch` and `run`, provide GitHub authentication via either:

- `GITHUB_TOKEN` / `GH_TOKEN` environment variable (or `--token`), using the
  built-in `urllib` REST client with pagination and retry handling, or
- an authenticated [`gh` CLI](https://cli.github.com/) installed on `PATH`.

## Configuration

Copy [`issue_log_summary.example.yaml`](../issue_log_summary.example.yaml) into
a separate private repository so no personal identifiers, aliases, or private
issue numbers are stored in `hut_10sqft`.

Key fields:

- `title` / `metric_label`: Report and chart titles.
- `tickets`: List of `{year, repo, issue}` or `{year, url}` entries. String
  values support `${ENV_VAR}` expansion.
- `people`: List of `{id, aliases, color, display_name}` definitions.
- `fetch`: Sub-issue/timeline toggles, `timezone`, `dedup_window_days`, and
  optional regex exclusion lists.
- `baselines`: Optional mapping of historical `year: total` values for context.
- `charts`: Optional `dpi`, `year_colors`, and axis padding settings.

## Usage

### 1. Fetch a draft CSV from GitHub

```bash
issue-log-summary fetch \
  --config /path/to/private/config.yaml \
  --csv-out /path/to/work/events_draft.csv \
  --raw-out /path/to/work/events_raw.json
```

Review and curate `events_draft.csv` if episodes need manual merging,
categorization, or splitting.

### 2. Render charts, Markdown, and a portable bundle from CSV

```bash
issue-log-summary render \
  --config /path/to/private/config.yaml \
  --csv /path/to/work/events_curated.csv \
  --out-dir /path/to/work/charts \
  --markdown-out /path/to/work/summary.md \
  --bundle-out /path/to/work/summary_bundle.tar.gz
```

Pass `--no-charts` to generate only the Markdown summary without installing
`matplotlib` or `numpy`.

### 3. Run end-to-end in one step

```bash
issue-log-summary run \
  --config /path/to/private/config.yaml \
  --out-dir /path/to/work/charts \
  --csv-out /path/to/work/events_draft.csv \
  --markdown-out /path/to/work/summary.md \
  --bundle-out /path/to/work/summary_bundle.tar.gz
```

## Notes on Sub-Issues & Privacy

- GitHub `sub_issues` may reside in a different repository than the parent
  tracking issue. The fetcher resolves each item's true repository from
  `html_url` or `repository_url` before fetching its details.
- If the `sub_issues` or `timeline` endpoint returns HTTP `404` or `410`, the
  fetcher logs a warning and continues with the remaining data sources.
- Keep your real YAML config and generated event CSVs/charts in a private
  repository or local directory outside `hut_10sqft`.
