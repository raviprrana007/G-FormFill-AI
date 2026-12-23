# form_persona_runner

Automates submitting varied, realistic synthetic persona responses to a Google Form URL for QA testing, using **Playwright** for browser automation and the **Gemini API** (`google-genai` + `pydantic`) for structured persona generation.

## Project Structure

```text
form_persona_runner/
├── README.md
├── requirements.txt
├── .env.example
├── config/
│   └── form_schema.example.json
├── data/
│   ├── persona_memory.json      # auto-initialized if missing
│   ├── run_log.csv              # auto-initialized with header if missing
│   └── errors/                  # failure screenshots (run_<n>.png)
└── src/
    ├── __init__.py
    ├── models.py                # Pydantic schemas + form schema validation
    ├── memory.py                # Bounded rolling persona memory store (last 15)
    ├── llm_agent.py             # Gemini API client with tone rotation & schema checks
    ├── form_runner.py           # Playwright Google Forms filler & submitter
    └── main.py                  # CLI entrypoint with resume, pacing, and stop-on-error
```

## Setup

Run these commands from inside the `form_persona_runner/` directory:

```bash
python -m venv .venv
# Windows (PowerShell)
.\.venv\Scripts\Activate.ps1
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
playwright install chromium
```

Configure your Gemini API key:

```bash
# Windows (PowerShell)
Copy-Item .env.example .env
# macOS / Linux
cp .env.example .env
```

Edit `.env` and set `GEMINI_API_KEY` (or export `GEMINI_API_KEY` / `GOOGLE_API_KEY` in your shell).

## Configure Your Form Schema

Copy or edit `config/form_schema.example.json` so every question's `label`, `type`, `options`, and `scale_min`/`scale_max` match your live Google Form **character-for-character**.

Supported question types:
- `short_text`
- `paragraph`
- `radio`
- `checkbox`
- `dropdown`
- `scale`

Optional top-level fields:
- `form_title` (default: `"Google Form"`)
- `confirmation_text` (default: `"Your response has been recorded"`)
- `next_button_text` (default: `"Next"`)
- `submit_button_text` (default: `"Submit"`)

## Launch the Web App UI (Recommended)

Double-click **`start_app.bat`** or run from inside `form_persona_runner/`:

```powershell
.\start_app.ps1
```

Or directly:

```powershell
python -m src.web_app
```

This opens **http://127.0.0.1:8000** in your browser with a 3-step interface:
1. Paste your **Google Form link** and **Gemini API key** → saves `.env` and auto-scans your form into `config/current_form.json` (or load an existing schema JSON).
2. Choose **how many responses** to generate (with quick pills, start index, delay pacing, live/dry-run toggle, and headless option).
3. Monitor **live progress, real-time logs, error screenshots, run history, and persona memory**.

When the server stops (`Ctrl+C` or closing the launcher), it **automatically clears** `.env`, `config/current_form.json`, `data/persona_memory.json`, `data/run_log.csv`, `data/app_state.json`, and `data/errors/*` (leaving `.env.example` and `config/form_schema.example.json` intact).

## 2-Run Smoke Test (CLI)

1. **Dry-run (recommended first):** validates Gemini generation and schema checks without clicking Submit or modifying `data/persona_memory.json`:

```bash
python -m src.main \
  --form-url "https://docs.google.com/forms/d/e/YOUR_FORM_ID/viewform" \
  --schema-path config/form_schema.example.json \
  --start-index 1 \
  --total-runs 2 \
  --min-delay 1 \
  --max-delay 2 \
  --dry-run
```

2. **Live 2-run smoke test (visible browser):**

```bash
python -m src.main \
  --form-url "https://docs.google.com/forms/d/e/YOUR_FORM_ID/viewform" \
  --schema-path config/form_schema.example.json \
  --start-index 1 \
  --total-runs 2 \
  --min-delay 4 \
  --max-delay 8
```

On Windows PowerShell, put the command on one line or use backticks (`` ` ``) for line continuation:

```powershell
python -m src.main --form-url "https://docs.google.com/forms/d/e/YOUR_FORM_ID/viewform" --schema-path config/form_schema.example.json --start-index 1 --total-runs 2 --min-delay 4 --max-delay 8
```

## Resuming After an Error

The runner uses **strict stop-on-error**:
1. Captures a full-page screenshot to `data/errors/run_<run_index>.png` (when a browser page is open).
2. Appends a `Failed` row to `data/run_log.csv` with a sanitized error message.
3. Leaves `data/persona_memory.json` untouched for the failed run.
4. Exits immediately with status code `1`.

After fixing the issue, resume from the failed run index:

```bash
python -m src.main \
  --form-url "https://docs.google.com/forms/d/e/YOUR_FORM_ID/viewform" \
  --start-index 4 \
  --total-runs 7 \
  --headless
```

## CLI Flags

| Flag | Default | Description |
| --- | --- | --- |
| `--form-url` | *(required)* | Google Form `viewform` URL |
| `--start-index` | `1` | Starting run number for resumable batches |
| `--total-runs` | `10` | Number of submissions to attempt (streamed one-by-one) |
| `--min-delay` | `4` | Minimum random delay (seconds) between runs |
| `--max-delay` | `12` | Maximum random delay (seconds) between runs |
| `--schema-path` | `config/form_schema.example.json` | Path to form schema JSON |
| `--memory-path` | `data/persona_memory.json` | Path to bounded rolling memory JSON (last 15) |
| `--log-path` | `data/run_log.csv` | Path to CSV audit log |
| `--browser-reset-every` | `50` | Relaunch Chromium every N runs to limit memory bloat |
| `--headless` | `false` | Run Chromium headlessly |
| `--dry-run` | `false` | Generate/validate JSON and print planned actions only |
| `--model` | `gemini-3.5-flash-lite` | Gemini model name |
| `--temperature` | `0.9` | Sampling temperature (`0.0`–`2.0`) |

## Notes

- Use this tool **only** for QA testing against forms you own or are authorized to test.
- Each run uses a fresh isolated browser context so cookies and sessions do not leak between personas.
- `data/persona_memory.json` stores only `total_completed` and the 15 most recent persona summaries (`id`, `archetype`, `sentiment_bias`, `sample_phrase`).
