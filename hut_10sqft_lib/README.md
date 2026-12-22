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
- Gemini Free Tier quotas have tight RPM/RPD limits (`HTTP 429`), whereas fatal
  auth/model errors (`HTTP 401`/`403`/`404`) abort immediately.
- Use `--max-files` to bound large backlogs and `--unmatched-folder-id`
  (`UNMATCHED_FOLDER_ID`) to move cleanly screened unmatched files out of the
  source folder so they are not re-scanned every run.

For full details on credentials, rate limits, quotas, and caveats (including
Google Drive shortcuts), see [doc/gdrive_sorter.md](doc/gdrive_sorter.md).
