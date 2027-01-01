# Package `hut_10sqft`

See the documentation in [doc folder](.doc/index.md).

## Google Cloud Usage & Limitations

`hut_10sqft_lib.gdrive_sorter` (`gdrive-sorter`) uses a Google Cloud Service Account
for Google Drive operations and the Google Gemini API (`gemini-3.8-flash` by
default) for OCR and rule classification.

Key points:

- Gemini call counts depend on your configured rule chain (0 calls for text
  documents with `text_match`-only rules; up to 1 call per evaluated LLM rule,
  plus 1 OCR call for scanned PDFs/images — roughly **1–3 calls per file** for
  the example rule chain). When a destination applies (a matched rule or
  `UNMATCHED_FOLDER_ID`), each file is moved in Drive **immediately after
  screening** before advancing to the next file.
- Gemini Free Tier quotas are tracked per model with tight RPM/RPD limits. On
  `HTTP 429`/`404`, `gdrive-sorter` automatically switches to the next model in
  `GEMINI_MODELS` / `--gemini-models` (default:
  `gemini-3.8-flash,gemini-3.6-flash,gemini-3.5-flash-lite`, where the 1st
  entry is primary) and aborts cleanly once the final configured model also
  fails with `HTTP 429` or `HTTP 404` (`HTTP 401`/`403` aborts immediately).
  On transient `HTTP 503`, it retries with exponential backoff before falling
  back to the next model. Requests default to a **90s** timeout
  (`--gemini-timeout` / `GEMINI_TIMEOUT_SEC`) and **1.0s** pacing
  (`--gemini-request-interval` / `GEMINI_REQUEST_INTERVAL_SEC`).
  *(Migration note: `GEMINI_MODEL` / `--gemini-model` has been replaced by
  `GEMINI_MODELS` / `--gemini-models`; a warning is logged if `GEMINI_MODEL` is
  set while `GEMINI_MODELS` is unset.)*
- Google Drive folders and shortcuts (`application/vnd.google-apps.shortcut`)
  inside the source folder are automatically ignored and never moved.
- Free Tier prompts/documents may be used by Google for product improvement;
  enabling Paid Tier 1 billing opts out of training usage and raises limits.
- Use `--max-files` to bound large backlogs and `--unmatched-folder-id`
  (`UNMATCHED_FOLDER_ID`) to move cleanly screened unmatched files out of the
  source folder so they are not re-scanned every run.

For full details on credentials, rate limits, quotas, and caveats (including
Google Drive shortcuts), see [doc/gdrive_sorter.md](doc/gdrive_sorter.md).

## GitHub Issue Log Summary

`hut_10sqft_lib.issue_log_summary` (`issue-log-summary`) fetches multi-year
GitHub tracking issues (including cross-repo `sub_issues` and timeline
cross-references), extracts normalized CSV logs, and generates 2D/3D PNG charts,
Markdown reports, and portable `.tar.gz` bundles from a YAML configuration.

Install the optional `[charts]` extra to render PNG charts, and keep real
ticket references and person aliases in a separate private configuration file.
See [doc/issue_log_summary.md](doc/issue_log_summary.md) for usage details.
