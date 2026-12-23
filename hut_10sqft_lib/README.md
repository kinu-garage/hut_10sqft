# Package `hut_10sqft`

See the documentation in [doc folder](.doc/index.md).

## Google Cloud Usage & Limitations

`hut_10sqft_lib.gdrive_sorter` (`gdrive-sorter`) uses a Google Cloud Service Account
for Google Drive operations and the Google Gemini API (`gemini-3.8-flash` by
default) for OCR and rule classification.

Key points:

- Each file makes **1–3 Gemini calls** (1–2 for text documents, 2–3 for scanned
  PDFs/images), and files are moved in Drive **immediately after screening**
  before advancing to the next file.
- Gemini Free Tier quotas are tracked per model with tight RPM/RPD limits. On
  `HTTP 429`/`404`, `gdrive-sorter` automatically switches to the next model in
  `GEMINI_FALLBACK_MODELS` / `--gemini-fallback-models` (default:
  `gemini-3.6-flash,gemini-3.5-flash-lite`) and aborts cleanly once all models
  are exhausted (`HTTP 401`/`403` aborts immediately).
- Free Tier prompts/documents may be used by Google for product improvement;
  enabling Paid Tier 1 billing opts out of training usage and raises limits.
- Use `--max-files` to bound large backlogs and `--unmatched-folder-id`
  (`UNMATCHED_FOLDER_ID`) to move cleanly screened unmatched files out of the
  source folder so they are not re-scanned every run.

For full details on credentials, rate limits, quotas, and caveats (including
Google Drive shortcuts), see [doc/gdrive_sorter.md](doc/gdrive_sorter.md).
