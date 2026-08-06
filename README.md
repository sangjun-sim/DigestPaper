# arXiv Condensed Matter Daily Digest

Every day, this project collects new papers from four arXiv condensed matter categories, summarizes each abstract with a **local LLM (Ollama)** in **three English and Korean lines**, attaches one representative figure plus rendered key equations, and sends everything as a single email. Summarization happens entirely on your own computer, with no API cost and no paper data sent to an external service when using the local backend.

Categories: `cond-mat.mtrl-sci`, `cond-mat.mes-hall`, `cond-mat.str-el`, `cond-mat.supr-con`

---

## How It Works

```text
Your computer's scheduler (cron / launchd / Task Scheduler, daily)
   |
   +-- 1. Search the arXiv API for the selected date plus recent lookback days,
   |      deduplicate results, and skip papers already sent
   +-- 2. For each paper:
   |      +-- abstract -> local LLM three-line English/Korean summary
   |      +-- arxiv.org/html/<id> -> figures + equations
   |          (fallback to ar5iv, then omit if unavailable)
   +-- 3. Send one HTML email through Gmail SMTP:
          inline figures and equation images via CID attachments
```

Only the open arXiv version of each paper is used. Paywalled full text from journals such as Nature or PRL is never accessed.

---

## Quick Start

### 1. Install Ollama and Pull a Model

Install Ollama from [ollama.com](https://ollama.com), then pull a model:

```bash
ollama pull exaone3.5:7.8b      # English/Korean bilingual, 7.8B, about 8 GB memory
# or: ollama pull qwen2.5:7b     # strong multilingual model with a more permissive license
```

Ollama usually runs at `http://localhost:11434` after installation. If not, start it with:

```bash
ollama serve
```

### 2. Install Dependencies

```bash
cd arxiv-cond-mat-digest
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 3. Create `.env` and Add Gmail Credentials

```bash
cp .env.example .env   # Fill in GMAIL_ADDRESS, GMAIL_APP_PASSWORD, and EMAIL_TO
```

Enable two-step verification on your Google account, then create a 16-character app password at:

https://myaccount.google.com/apppasswords

Use the app password in `.env`, not your normal Google account password.

### 4. Run a Manual Test

```bash
set -a && source .env && set +a
python arxiv_digest.py
```

If the run completes and an email arrives, setup is working. The log lines containing `figures=.. equations=.. source=..` show the extraction result for each paper.

> On the first run, the state file is empty, so the project sends papers for the selected date range. Later runs skip papers that were already sent.

---

## Automatic Scheduling

Scheduling uses your local time, so timing is straightforward. For example, `0 8 * * *` means 8:00 AM local time. The computer must be awake when the job is scheduled to run.

- **macOS (recommended):** edit the path in `scheduling/com.user.arxivdigest.plist`, copy it to `~/Library/LaunchAgents/`, then run `launchctl load ...`. If the Mac was asleep at the scheduled time, launchd can catch up after wake.
- **Linux/macOS:** paste `scheduling/crontab.example` into `crontab -e`. Missed runs while the computer is off are skipped.
- **Windows:** use Task Scheduler -> daily at 08:00 -> run `.venv\Scripts\python.exe arxiv_digest.py`, with the project folder as the working directory. Enable the option to run missed tasks as soon as possible.

If you tell me your OS, I can give you exact scheduler setup steps for that environment.

---

## Configuration

Set these with environment variables or in `.env`.

| Variable | Default | Description |
|---|---|---|
| `OLLAMA_MODEL` | `exaone3.5:7.8b` | Summary model. Alternatives: `qwen2.5:7b`, `qwen2.5:14b` |
| `DIGEST_DATE` | today's date | Last date to fetch, formatted as `YYYY-MM-DD`. Leave empty to use today's local date |
| `DIGEST_LOOKBACK_DAYS` | `3` | Number of local dates to query, including `DIGEST_DATE`. This catches papers submitted on earlier dates when arXiv releases a backlog all at once |
| `DIGEST_LANG` | `bilingual` | `en`, `ko`, or `bilingual` |
| `DIGEST_MAX_PAPERS` | `0` | Maximum papers to process. `0` means no cap. Use something like `30` for shorter runs |
| `DIGEST_API_MAX_RESULTS` | `100` | arXiv API page size. Larger result sets are fetched through sequential pagination, so this does not cap the digest |
| `DIGEST_API_REQUEST_DELAY` | `6.0` | Seconds to wait between all arXiv API requests, including pagination |
| `DIGEST_API_RETRIES` | `4` | Fetch attempts per arXiv API category before failing |
| `DIGEST_API_429_RETRY_DELAY` | `60.0` | Initial retry delay, in seconds, when arXiv returns HTTP 429 |
| `DIGEST_MAX_FIGURES` | `1` | Figures per paper |
| `DIGEST_MAX_EQUATIONS` | `3` | Equations per paper |
| `DIGEST_EMBED_IMAGES` | `true` | `true` embeds images inline; `false` uses remote links |
| `DIGEST_MAX_EMAIL_BYTES` | `20971520` | Maximum generated email size before automatically falling back to lighter inline-image options or splitting the digest into multiple emails. `0` disables the pre-send size cap |
| `DIGEST_FETCH_DELAY` | `5.0` | Delay, in seconds, between arXiv fetches |
| `DIGEST_RENDER_EQUATIONS` | `true` | Render equations as inline PNG images when `DIGEST_EMBED_IMAGES=true` |
| `DIGEST_EQUATION_DPI` | `180` | Resolution for rendered equation images |
| `DIGEST_EQUATION_FONT_SIZE` | `16` | Font size for rendered equation images |

**Keyword filtering:** to keep emails shorter and speed up runs, edit the `passes_filter()` hook in `arxiv_digest.py`. The commented example there shows how to keep only papers matching selected topics.

---

## Model Choice

Because the digest can produce English/Korean summaries, Korean quality matters.

- **EXAONE 3.5 7.8B** (`exaone3.5:7.8b`): English/Korean bilingual model from LG AI Research. Good Korean quality for its size.
- **Qwen2.5 7B/14B** (`qwen2.5:7b` / `qwen2.5:14b`): strong multilingual technical model with an Apache-2.0 license. The 14B model is better but needs more memory.
- Hardware estimate with 4-bit quantization: 7-8B needs about 8 GB, 14B needs about 16 GB, and 32B needs about 24 GB.
- **License note for commercialization:** EXAONE is suitable for personal use, but if you later turn this into a product, Qwen2.5's Apache-2.0 license is usually the safer choice.

---

## Notes and Pitfalls

- **Summaries, figures, and equations are automatically extracted.** Check the original paper when accuracy matters.
- **arXiv new-paper announcements happen once per weekday.** Weekends and holidays usually have no new-paper email.
- **Your computer must be on.** If a laptop is asleep, cron skips the run; launchd and Windows Task Scheduler can catch up depending on settings.
- **Very new papers may not have arXiv HTML yet.** In that case, the email may include only the summary and omit figures or equations. This is normal, and HTML often appears within a day.
- **Equations are rendered locally as images.** If `matplotlib` is missing or a formula uses unsupported LaTeX, the email falls back to the original LaTeX source for that equation.
- **Large digests may exceed email provider limits.** The script measures the generated message, falls back from inline figures/equation images to lighter remote links, and splits text-heavy digests into multiple emails when needed.
- **The "representative figure" is heuristic.** The first `<figure>` is often an overview or schematic, but it is not always the best figure.
- **Copyright:** figures are part of the paper's copyrighted content. Personal use in your own mailbox is usually fine, but redistribution or product use should rely only on papers with suitable CC licenses, such as `dc:rights`.
- arXiv requests are rate-limited. Aside from metadata and abstracts, the project only reads open arXiv full text and links back to the original paper.

---

## Future Extensions

The core functions are importable. To store or expose results instead of emailing them, you can build on:

```python
from arxiv_digest import fetch_entries, select_new, summarize_paper
from enrich import enrich_paper

# Store in SQLite/Postgres -> expose JSON through FastAPI
# -> consume from web, desktop (Tauri/Electron), or mobile (Flutter) clients
```

`LLM_BACKEND` lets you switch between local Ollama and cloud Anthropic backends with the same code path.

---

## File Structure

```text
arxiv-cond-mat-digest/
|-- arxiv_digest.py             # Main flow: fetch -> summarize -> figures/equations -> email
|-- enrich.py                   # Figure/equation extraction module for arXiv HTML and ar5iv
|-- requirements.txt            # feedparser, requests, beautifulsoup4, matplotlib
|-- .env.example                # Configuration template
|-- run.sh                      # Scheduler-friendly runner
|-- README.md
|-- scheduling/
|   |-- com.user.arxivdigest.plist         # macOS launchd template
|   |-- com.user.arxivdigest.local.plist   # Completed launchd file for this checkout
|   `-- crontab.example                    # cron example
`-- state/
    `-- seen_ids.json            # Already-sent paper IDs, generated automatically
```
