# Google Cloud & Gemini Usage (`gdrive_sorter`)

Operational guide, API usage profile, and known limitations for
[`hut_10sqft_lib.gdrive_sorter`](../hut_10sqft_lib/gdrive_sorter.py).

## What can it do?

`gdrive-sorter` automates triaging and filing incoming documents (such as
scanned mail, receipts, statements, and tax forms) in a Google Drive folder:

- **Reads both text and scanned documents:** Extracts text directly from
  text-based PDFs, Google Docs/Sheets, and plain text files, and uses Gemini
  multimodal OCR when a PDF is scanned or an image is uploaded.
- **Sorts files using priority-ordered rules:** Evaluates your rules
  top-to-bottom using keyword matching (`text_match`), regex + AI fallback
  (`hybrid_match`), or AI classification (`llm_classifier`)—for example,
  flagging bills or notices that need action, filing financial statements, or
  routing tax documents.
- **Organizes files in Google Drive automatically:** Moves each matched file
  into its target folder right after screening (and can automatically create
  and file into a `<YYYY>` year subfolder), while optionally moving cleanly
  screened unmatched files into a separate archive folder (see the
  [Example](#example) folder layout below).
- **Posts a Markdown run summary:** Prints a categorized report (such as *Action
  Required*, *Other Parties*, *Filed*, and *Errors*) with direct Google Drive
  links, and can post it as a comment on a GitHub issue for follow-up.
- **Safe and resilient execution:** Supports `--dry-run` previews without
  modifying Drive, `--max-files` batching, and automatic fallback across Gemini
  models if a rate or quota limit is hit.

## Prerequisites

`gdrive-sorter` connects to Google Cloud (Drive API), Google AI Studio (Gemini
API), and optionally GitHub. Running the command locally without preparing the
required keys, permissions, and environment variables below will fail before
or during screening.

| Requirement | Needed? | Env var / flag | Details |
| --- | --- | --- | --- |
| Python & `[gdrive]` package extras | Required | — | Python >= 3.9 and `hut_10sqft_lib` installed with the `[gdrive]` extra (e.g. `pip install -e "hut_10sqft_lib[gdrive]"`), which installs `google-api-python-client`, `google-auth`, `google-genai`, `pypdf`, and `PyYAML`. |
| Google Cloud Service Account key | Required | `GDRIVE_SERVICE_ACCOUNT_KEY` | Enable the [Google Drive API](https://console.cloud.google.com/apis/library/drive.googleapis.com), create a Service Account JSON key (raw JSON string or path to a local `.json` file), and share `SOURCE_FOLDER_ID`, every destination folder, and `UNMATCHED_FOLDER_ID` with the Service Account email as **Editor**. See [Google Drive Service Account](#google-drive-service-account-gdrive_service_account_key). |
| Gemini API key | Required for AI rules & OCR | `GEMINI_API_KEY` | Create an API key in [Google AI Studio — API Keys](https://aistudio.google.com/apikey). Required whenever any rule uses `llm_classifier` or `hybrid_match`, **and also required for Gemini OCR on scanned/sparse-text PDFs and images** even if all rules use `text_match`. See [Gemini API Key](#gemini-api-key-gemini_api_key). |
| Google Drive folder IDs | Required (unmatched optional) | `SOURCE_FOLDER_ID` (`--source-folder-id`), target env vars in rules YAML, optional `UNMATCHED_FOLDER_ID` (`--unmatched-folder-id`) | Copy `<FOLDER_ID>` from `https://drive.google.com/drive/folders/<FOLDER_ID>`. Every `${ENV_VAR}` placeholder referenced by `target_folder_id` in your rules YAML must be exported. |
| Rules YAML file | Required | `--config` | Copy and customize [`gdrive_sorter.rules.example.yaml`](../gdrive_sorter.rules.example.yaml). |
| GitHub token | Optional | `REPORT_GITHUB_TOKEN` or `GITHUB_TOKEN` | Required only when posting the summary report via `--report-issue-url` / `REPORT_ISSUE_URL`. Must allow creating comments on the target issue. |

Quick local environment setup (replace placeholders; never commit key files to
git):

```bash
pip install -e "hut_10sqft_lib[gdrive]"

export GDRIVE_SERVICE_ACCOUNT_KEY="/path/to/service-account-key.json"
export GEMINI_API_KEY="<your-gemini-api-key>"
export SOURCE_FOLDER_ID="<source-folder-id>"
# Export any target folder IDs referenced by ${ENV_VAR} in your rules YAML, e.g.:
# export ACTION_REQUIRED_FOLDER_ID="<action-required-folder-id>"
export UNMATCHED_FOLDER_ID="<unmatched-folder-id>"  # optional
# export REPORT_GITHUB_TOKEN="<github-token>"         # optional (only with --report-issue-url)
```

## How to integrate

`gdrive-sorter` is exposed as a console script by `hut_10sqft_lib` (or invoked via
`python3 -m hut_10sqft_lib.gdrive_sorter`) and is designed to run either locally
or on a schedule (for example, via a nightly GitHub Actions workflow).

### Configuration

1. **Create a rules YAML file** (see
   [`gdrive_sorter.rules.example.yaml`](../gdrive_sorter.rules.example.yaml)
   for a full template). Rules are evaluated **top-to-bottom**, and the **first
   matching rule wins**:
   - `type`:
     - `text_match`: Deterministic case-insensitive substring match against
       filename and extracted text (`patterns`).
     - `hybrid_match`: Runs deterministic `regex_patterns` first, falling back
       to Gemini (`prompt`) only if no regex matches.
     - `llm_classifier`: Evaluates the document using Gemini (`prompt`).
   - `target_folder_id`: Destination Google Drive folder ID (supports
     `${ENV_VAR}` expansion, such as `${ACTION_REQUIRED_FOLDER_ID}`).
   - `subfolder_mode`: `none` (default, move directly into `target_folder_id`)
     or `current_year` (lazily look up or create a `<YYYY>` subfolder inside
     `target_folder_id`, defaulting to the current Eastern Time year unless
     overridden with `--tax-year`).
   - `report_section`: `action_required`, `other_parties`, or `filed` (controls
     grouping in the Markdown summary report).

2. **Supply credentials and folder IDs** via environment variables and/or CLI
   flags (in CI, store secrets and variables in your repository's
   [GitHub Actions Secrets and Variables](https://docs.github.com/en/actions/how-tos/writing-workflows/choosing-what-your-workflow-does/store-information-in-variables)
   at `https://github.com/<owner>/<repo>/settings/secrets/actions`):
   - `GDRIVE_SERVICE_ACCOUNT_KEY` *(required)*: Service Account JSON string or
     file path. Generate the key in
     [Google Cloud Console — Service Accounts](https://console.cloud.google.com/iam-admin/serviceaccounts)
     (with the [Google Drive API](https://console.cloud.google.com/apis/library/drive.googleapis.com)
     enabled) and store it as a GitHub Actions **Secret**.
   - `GEMINI_API_KEY` *(required when any rule uses `llm_classifier` or
     `hybrid_match`, **and also required for Gemini OCR on scanned PDFs and
     images even when using `text_match`-only rules**)*: Generate an API key in
     [Google AI Studio — API Keys](https://aistudio.google.com/apikey) and
     store it as a GitHub Actions **Secret**. Without this key, images and
     scanned/sparse-text PDFs are treated as unexamined and retained in
     `SOURCE_FOLDER_ID` unless a rule matches their filename or any extracted
     text.
   - `SOURCE_FOLDER_ID` / `--source-folder-id` *(required)*: Google Drive folder
     ID to scan. Copy the `<FOLDER_ID>` suffix from the folder URL in Google
     Drive (`https://drive.google.com/drive/folders/<FOLDER_ID>`) and store it
     as a GitHub Actions **Variable** (or pass via CLI).
   - `UNMATCHED_FOLDER_ID` / `--unmatched-folder-id` *(optional)*: Google Drive
     folder ID for cleanly screened files that match no rule (must differ from
     `SOURCE_FOLDER_ID`). Obtain from the Google Drive folder URL and store as
     a GitHub Actions **Variable**.
   - `REPORT_ISSUE_URL` / `--report-issue-url` *(optional)*: GitHub issue URL
     (`https://github.com/<owner>/<repo>/issues/<number>`) where the Markdown
     run summary is posted as a comment. Requires `GITHUB_TOKEN` (from
     [GitHub Actions automatic token](https://docs.github.com/en/actions/security-for-github-actions/security-guides/automatic-token-authentication))
     or `REPORT_GITHUB_TOKEN` (generated at
     [GitHub Personal Access Tokens](https://github.com/settings/tokens)).
   - Useful optional flags: `--dry-run`, `--post-report-on-dry-run`,
     `--max-files <N>`, `--tax-year <YYYY>`, `--gemini-models`,
     `--gemini-timeout`, and `--gemini-request-interval` (see available
     model IDs in [Gemini API Models](https://ai.google.dev/gemini-api/docs/models)
     and quotas in
     [Google AI Studio Rate Limits](https://aistudio.google.com/rate-limit)).

3. **Run the sorter** (start with `--dry-run` to verify rule matching without
   moving files):

   ```bash
   gdrive-sorter \
     --config /path/to/rules.yaml \
     --source-folder-id "$SOURCE_FOLDER_ID" \
     --unmatched-folder-id "$UNMATCHED_FOLDER_ID" \
     --dry-run
   ```

### Example
Example directory and file structure that the tool scans (name of files/dirs are configurable):

```text
folder-tobe-scanned (SOURCE_FOLDER_ID)
├── a.pdf                  # Incoming file; stays here only if an error occurs (for retry)
├── b.pdf                  # Incoming file; moved immediately once screened
├── _screened/             # UNMATCHED_FOLDER_ID: cleanly screened files matching no rule
└── action-required/       # target_folder_id (e.g. ACTION_REQUIRED_FOLDER_ID): matched rule destination
```

- `folder-tobe-scanned` (`SOURCE_FOLDER_ID`) is the only folder scanned for
  incoming files; `GoogleDriveAdapter.list_files()` and `process_files()` ignore
  both subfolders and Google Drive shortcuts
  (`application/vnd.google-apps.shortcut`) inside it, so destination/unmatched
  folders such as `_screened` or `action-required`—as well as convenience
  shortcuts—can safely live inside `folder-tobe-scanned` without being scanned
  or moved.
- **Matched files** are moved immediately into the winning rule's
  `target_folder_id` (or its `<YYYY>` subfolder when `subfolder_mode:
  current_year` is set), such as `action-required/`.
- **Unmatched files** (cleanly screened, no rule matched) are moved into
  `_screened/` when `UNMATCHED_FOLDER_ID` / `--unmatched-folder-id` is set, or
  left in `folder-tobe-scanned` if omitted.
- **Errored files** (for example, transient `HTTP 503` or extraction failures)
  are never moved and remain in `folder-tobe-scanned` to be retried on the next
  run.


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
- Models are configured as a single ordered list via `GEMINI_MODELS` or
  `--gemini-models` (`DEFAULT_GEMINI_MODELS`:
  `gemini-3.8-flash,gemini-3.6-flash,gemini-3.5-flash-lite`). The first model
  in the list is used as the primary default, and any subsequent models act as
  fallbacks in priority order (pass a single model ID to disable fallback).
- **Migration note:** The legacy `GEMINI_MODEL` environment variable and
  `--gemini-model` flag have been replaced by `GEMINI_MODELS` /
  `--gemini-models`. If `GEMINI_MODEL` is set while `GEMINI_MODELS` is unset,
  `gdrive-sorter` logs a warning and uses `DEFAULT_GEMINI_MODELS`.
- Legacy models such as `gemini-2.5-flash` are deprecated and return `HTTP 404`
  on new projects/keys.

## Per-File API Usage & Execution Model

### Google Drive API Calls

- **Folder scan:** Paginated `files.list` (`pageSize=100`), excluding folders
  (`mimeType != 'application/vnd.google-apps.folder'`) and Drive shortcuts
  (`mimeType != 'application/vnd.google-apps.shortcut'`).
- **Per file:** 1 content download (`get_media`) or Workspace export
  (`text/plain` / `text/csv`), plus 1 `files.update` call when moving a file
  (`--dry-run` skips all writes and folder creation).
- **Folder metadata:** Cached in memory per folder ID for the duration of the
  run; `current_year` subfolder lookup/creation runs lazily when a matching
  rule is hit.

### Gemini API Calls per File

Actual Gemini call counts depend on your configured rule chain (for example, a
text document evaluated only against `text_match` rules makes **0** Gemini
calls, whereas reaching *K* `llm_classifier` / unmatched `hybrid_match` rules
makes up to *K* calls, plus 1 OCR call for scanned PDFs or images).

As an estimate for the example rule chain (`gdrive_sorter.rules.example.yaml`,
which defines one `llm_classifier` rule and one `hybrid_match` rule):

- **Text PDF / Google Doc / plain text:** ~1–2 calls (`llm_classifier`, plus
  `hybrid_match` LLM fallback if earlier rules/regexes did not match).
- **Scanned PDF (`< 40` non-whitespace chars extracted by `pypdf`) or image:**
  ~2–3 calls (multimodal OCR extraction via `extract_text_from_bytes`, followed
  by rule classification).

Under that example rule chain, a backlog of *N* incoming files typically uses
roughly *1.5N* to *2.5N* Gemini requests (e.g., ~300 files can require 400–800
requests); adjust `--max-files` upward or downward if your config has fewer or
more LLM-backed rules.

### Immediate Per-File Relocation

Inside `process_files()`, each file is processed sequentially and, when a
destination applies (a matched rule, or `UNMATCHED_FOLDER_ID` for a cleanly
screened unmatched file), relocated (`drive.move_file(...)`) **immediately
after screening finishes**, before moving on to the next file (when
`--dry-run` is disabled). If a run is interrupted midway or hits rate limits,
only files routed before the interruption have moved in Google Drive; cleanly
screened unmatched files remain in `SOURCE_FOLDER_ID` whenever no unmatched
folder is configured (regardless of interruption), and errored or unreached
files stay untouched in `SOURCE_FOLDER_ID`.

## API Quotas, Rate Limits & Error Handling

### Gemini API Rate Limits & Status Codes

Check live per-project quotas in
[Google AI Studio Rate Limits](https://aistudio.google.com/rate-limit). Quotas
(RPM, TPM, and daily RPD resetting around midnight PT) are tracked **per
model** on your Google Cloud / AI Studio project rather than per API key.

- **Free Tier vs. Paid Tier 1 & privacy:** Free Tier projects typically enforce
  tight per-model limits (often ~15–20 RPD on `gemini-3.8-flash`). Note also
  that Free Tier terms allow Google to use submitted prompts/documents to
  improve its products; linking a billing account (**Paid Tier 1**) removes that
  training data usage and unlocks substantially higher RPM/RPD limits.
- **Automatic model fallback (`HTTP 429` / `HTTP 404`):** When the active
  model returns `HTTP 429` (quota exhausted) or `HTTP 404` (unavailable/retired
  model), `GeminiAdapter` automatically switches to the next model in
  `GEMINI_MODELS` (by default `gemini-3.8-flash` -> `gemini-3.6-flash` ->
  `gemini-3.5-flash-lite`) and retries the request immediately. The switch
  remains sticky for the rest of the run so already-exhausted models are not
  retried.
- **Fatal exhaustion & auth abort (`FatalClassifierError`):**
  - `HTTP 401` / `403` aborts immediately on the primary model without trying
    fallbacks.
  - Once the final configured model returns `HTTP 429` or `HTTP 404` after
    earlier models returned either `HTTP 404` or `HTTP 429`, `process_files()`
    aborts early (`FatalClassifierError`), keeping previously routed files
    relocated and leaving errored or unreached files in `SOURCE_FOLDER_ID`
    for the next run.
- **`HTTP 503` (transient server overload):** Retried up to 2 times per model
  with exponential backoff (`2s`, `4s`). If `HTTP 503` persists on the active
  model, `GeminiAdapter` switches sticky to the next model in `GEMINI_MODELS`
  (same chain as `429`/`404`). If all configured models remain unavailable, it
  raises a non-fatal per-file `ClassificationError`; that file stays in
  `SOURCE_FOLDER_ID` for retry on the next run while remaining files continue
  processing.
- **Request timeout & pacing:** Each Gemini HTTP request enforces a default
  **90s** timeout (`--gemini-timeout` / `GEMINI_TIMEOUT_SEC`) to avoid
  multi-minute stalls or dropped connections (`RemoteProtocolError`). Consecutive
  requests are spaced by **1.0s** by default (`--gemini-request-interval` /
  `GEMINI_REQUEST_INTERVAL_SEC`; pass `0` to disable) to dampen RPM bursts.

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
- **Unsupported MIME types & Drive shortcuts (`application/vnd.google-apps.shortcut`):**
  Both `GoogleDriveAdapter.list_files()` and `process_files()` automatically
  ignore folders and Google Drive shortcuts
  (`application/vnd.google-apps.shortcut`), so shortcuts inside
  `SOURCE_FOLDER_ID` are never evaluated, never consume `--max-files` slots,
  and never move. Other files whose content cannot be examined (such as
  unsupported MIME types, images or image-only PDFs exceeding
  `MAX_MULTIMODAL_BYTES`, images/image-only PDFs run without `GEMINI_API_KEY`,
  or images/sparse-text PDFs whose Gemini OCR returns empty or whitespace-only
  text) are skipped in place (never moved to `UNMATCHED_FOLDER_ID`) and
  reported as `skipped: ... (content not examined)` when no rule matches their
  filename or any extracted text.
- **Short-text PDFs when OCR cannot run or returns no text:** A PDF with fewer
  than 40 non-whitespace extracted characters may be a scan whose only text is,
  for example, a page number. If OCR cannot run (no `GEMINI_API_KEY`, or the
  file exceeds `MAX_MULTIMODAL_BYTES`) or Gemini OCR returns empty or
  whitespace-only text, such a PDF is treated as unexamined and stays in
  `SOURCE_FOLDER_ID` unless a rule matches its filename or any extracted text.
  This deliberately also retains genuinely short text PDFs, which are
  re-scanned on every run until a rule matches, usable OCR text is returned, or
  they are moved manually.
