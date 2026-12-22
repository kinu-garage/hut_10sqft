# Google Cloud & Gemini Usage (`gdrive_sorter`)

Operational guide, API usage profile, and known limitations for
`hut_10sqft_lib.gdrive_sorter` (`gdrive-sorter`).

## Google Cloud & AI Studio Credentials

### Google Drive Service Account (`GDRIVE_SERVICE_ACCOUNT_KEY`)

- Enable the **Google Drive API** on your Google Cloud project and create a
  Service Account JSON key.
- Share the source folder (`SOURCE_FOLDER_ID`), every target destination
  folder, and any unmatched/screened folder (`UNMATCHED_FOLDER_ID`) with the
  Service Account email as **Editor**.
  - Subfolders created under a shared parent folder (such as an unmatched
    subfolder inside `SOURCE_FOLDER_ID`) inherit Editor access automatically.
- `GDRIVE_SERVICE_ACCOUNT_KEY` must contain either:
  - A **valid raw JSON string** starting with `{` (compact/single-line JSON
    recommended), or
  - A **filesystem path** to the downloaded `.json` key file.
- **Formatting pitfall:** Copy-pasting a Service Account key from a web
  viewer often wraps `"private_key"` across literal newlines, causing
  `json.decoder.JSONDecodeError: Invalid control character`. Compact the JSON
  file before uploading it to CI secrets:

  ```bash
  jq -c . /path/to/service-account-key.json \
    | gh secret set GDRIVE_SERVICE_ACCOUNT_KEY --repo <owner>/<repo>
  ```

### Gemini API Key (`GEMINI_API_KEY`)

- Create an API key in [Google AI Studio](https://aistudio.google.com/)
  (modern keys typically use the `AQ.` prefix).
- The default model is `gemini-3.8-flash` (`DEFAULT_GEMINI_MODEL`), and can be
  overridden via `GEMINI_MODEL` or `--gemini-model`.
- Legacy models such as `gemini-2.5-flash` are deprecated and return `HTTP 404`
  on new projects/keys.

## Per-File API Usage & Execution Model

### Google Drive API Calls

- **Folder scan:** Paginated `files.list` (`pageSize=100`), excluding folders
  (`mimeType != 'application/vnd.google-apps.folder'`).
- **Per file:** 1 content download (`get_media`) or Workspace export
  (`text/plain` / `text/csv`), plus 1 `files.update` call when moving a file
  (`--dry-run` skips all writes and folder creation).
- **Folder metadata:** Cached in memory per folder ID for the duration of the
  run; `current_year` subfolder lookup/creation runs lazily when a matching
  rule is hit.

### Gemini API Calls per File

Depending on the configured rule chain and file format, each file typically
triggers **1 to 3 Gemini requests**:

- **Text PDF / Google Doc / plain text:** 1–2 calls (`llm_classifier` rules,
  plus any `hybrid_match` fallback if earlier rules/regexes did not match).
- **Scanned PDF (`< 40` non-whitespace chars extracted by `pypdf`) or image:**
  2–3 calls (multimodal OCR extraction via `extract_text_from_bytes`, followed
  by rule classification).

For a backlog of *N* incoming files, expect roughly *1.5N* to *2.5N* Gemini
requests (for example, ~300 files can require 400–800 requests).

### Immediate Per-File Relocation

Inside `process_files()`, each file is processed sequentially and relocated
(`drive.move_file(...)`) **immediately after it finishes screening**, before
moving on to the next file (when `--dry-run` is disabled). If a run is
interrupted midway or hits rate limits, all files already screened remain
moved in Google Drive, while errored or unreached files stay untouched in
`SOURCE_FOLDER_ID`.

## API Quotas, Rate Limits & Error Handling

### Gemini API Rate Limits & Status Codes

Check live per-project quotas in
[Google AI Studio Rate Limits](https://aistudio.google.com/rate-limit). Quotas
apply per Google Cloud / AI Studio project rather than per API key.

- **Free Tier vs. Paid Tier 1:** Free Tier projects typically enforce tight
  limits on `gemini-3.8-flash` (both RPM and daily RPD caps, often ~15–20 RPD).
  Once exhausted, requests return `HTTP 429 Too Many Requests`. Enabling billing
  (Paid Tier 1) raises RPM/RPD limits substantially.
- **`HTTP 401` / `403` / `404` (`FatalClassifierError`):** Treated as
  unrecoverable configuration errors (bad key, missing permission, or retired
  model). `process_files()` aborts immediately on the first failing file.
- **`HTTP 429` (quota exhausted) & `HTTP 503` (transient overload):** Treated as
  per-file `ClassificationError` failures; the file stays in `SOURCE_FOLDER_ID`
  for retry on the next run while remaining files continue being attempted.
  *(Note: `gdrive_sorter` does not currently implement exponential backoff or
  early abort on consecutive `429`s.)*

### Google Drive API Quotas

- Google Drive API default quotas (~12,000 requests/min per project) are far
  higher than typical sorter runs and are rarely a bottleneck.

### GitHub Issue Reporting & CI Runner Limits

- **Issue comment size limit:** GitHub caps a single issue comment at
  **65,536 characters**. Very large backlogs (~500+ entries in one summary
  comment) can exceed that limit and fail with `HTTP 422`.
- **CI runner time:** Default GitHub-hosted job timeout is 6 hours; private
  repositories also consume monthly Actions minutes.

## Best Practices & Known Limitations

- **Avoid nightly re-scanning of unmatched files:** Unmatched files left in
  `SOURCE_FOLDER_ID` are re-downloaded and re-evaluated on every scheduled run.
  Set `--unmatched-folder-id` / `UNMATCHED_FOLDER_ID` to move **cleanly
  screened** files that match no rule into an archive/screened folder. Files
  that fail with errors remain in `SOURCE_FOLDER_ID` to retry.
- **Drain large backlogs in bounded batches:** Use `--max-files <N>` on manual
  runs to keep execution within Free Tier RPD quotas or test rule changes
  quickly without scanning the entire folder.
- **Drive shortcuts caution (`application/vnd.google-apps.shortcut`):**
  `GoogleDriveAdapter.list_files()` excludes folders, but does **not** currently
  exclude Google Drive shortcuts. Avoid placing Drive shortcuts inside
  `SOURCE_FOLDER_ID`, especially when `--unmatched-folder-id` is enabled, as
  shortcuts may otherwise be treated as unmatched items and relocated.
