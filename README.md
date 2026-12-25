# Token Ledger

[English](README.md) | [简体中文](README.zh-CN.md)

A local, offline-friendly **AI usage dashboard** that aggregates token consumption and cost across multiple AI coding assistants on your own machine.

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-blue.svg)](LICENSE)

It reads local logs (no network, no telemetry, nothing uploaded), deduplicates repeated records, and renders an animated web UI with per-day / per-model / per-project breakdowns and a click-to-inspect detail drawer.

> Inspired by [ccusage](https://github.com/ccusage/ccusage) and [Claude Code Usage Monitor](https://github.com/Maciek-roboblog/Claude-Code-Usage-Monitor), but with a browser UI and multi-tool support.

**Local 1.1.0 dashboard preview (demo data)**

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/dashboard-1.1.0-dark.png">
  <img alt="Local 1.1.0 dashboard preview (demo data)" src="docs/dashboard-1.1.0-light.png" width="1280">
</picture>

[Light](docs/dashboard-1.1.0-light.png) · [Dark](docs/dashboard-1.1.0-dark.png) · [Current master screenshot](docs/screenshot-dark.png)

---

## Features

- **Multi-source aggregation** — scans logs from DSH, Antigravity, Codex, Trae CN, Claude Code, Gemini CLI, OpenCode, Cline, Roo Code, Kilo Code, Continue and WorkBuddy credits in one pass
- **Long history** — scans all available log files with no fixed retention window, plus date presets (7d / 30d / 90d / 1y / YTD / all) and day / week / month / year grain
- **Automatic deduplication** — repeated / replayed records are counted once
- **Animated web dashboard** — daily bar chart, tool donut, model ranking, project cards
- **Fixed GitHub-style heatmap** — always 53 weeks × 7 days with fixed 16px cells (scrolls instead of stretching on small screens)
- **Model usage / fee / credits trend** — interactive top-8 model lines or total overview, Token / Cost / Credits metric switching, per-period hover tooltip, and fullscreen mode; automatically uses WorkBuddy credit data when present
- **Click-to-inspect** — open any project / model / tool for a detail drawer
- **Filters** — date range, free-text search, per-tool chips, model multi-select, source chips
- **Export** — CSV / JSON of the current filtered view (includes `credits` and `costEst`)
- **Light & dark theme**
- **Cost tracking** — per-model CNY costs plus USD costs converted with the recorded exchange rate
- **Zero dependencies beyond Python's stdlib** (+ `zstandard` for compressed logs)
- **Demo mode** — shows sample data automatically when no local data exists yet

---

## Supported sources

| Source | Local data location | Notes |
|---|---|---|
| **DSH** | `~/.dsh/sessions/**/session.v4.jsonl.zstd` | zstd-compressed JSONL; deduplicated by unique model reply; cost from `~/.dsh/.dshw-usage.json` |
| **Antigravity (Gemini)** | `~/.gemini/antigravity/pricing_ledger_v1.json` + `conversation_summaries.db` | per-call token usage and cost; workspace attribution via SQLite |
| **Codex (GPT)** | `~/.codex/sessions/**/*.jsonl` and `~/.codex/archived_sessions/**/*.jsonl` | `token_usage_record` events |
| **Trae CN** | `%APPDATA%/Trae CN/logs/*/Modular/ai-agent_*_stdout.log` | real `TokenUsageEvent` lines only |
| **Claude Code** | `~/.claude/projects/**/*.jsonl` (or `CLAUDE_CONFIG_DIR`) | per-message `usage`; multiple content blocks for one `requestId` are max-merged |
| **Gemini CLI** | `~/.gemini/tmp/<project>/chats/session-*.jsonl` / `.json` (or `GEMINI_HOME`) | streaming rewrites with the same message id are max-merged; cached tokens stay a subset of input |
| **OpenCode** | `~/.local/share/opencode/opencode.db` and `storage/message/**/*.json` (or `OPENCODE_DATA_DIR`) | reads SQLite + legacy JSON stores read-only; provider-computed `cost` is used |
| **Cline / Roo Code / Kilo Code** | VS Code-family `User/globalStorage/<extension>/tasks/<task>/ui_messages.json` | reads each `api_req_started` payload; also checks Cursor, Windsurf, Trae and other VS Code-family hosts |
| **Continue** | `~/.continue/sessions/*.json` (or `CONTINUE_GLOBAL_DIR`) | session aggregate or per-history `usage` |
| **WorkBuddy** | `~/.wb-switch/official_usage_cache.json` | daily credits usage (no token transcript); import/export also supports an optional `credits` column |

Sources whose data directory does not exist are simply skipped — the tool works on a machine that only has some of them.

> **Privacy**: everything is processed locally. The `data/` directory (your real usage) is git-ignored and never committed. Only the built-in synthetic demo data ships with the repo.

---

## Requirements

- Python 3.9+
- `zstandard` (only needed for the DSH source)

```bash
pip install zstandard
```

The dashboard UI itself has no build step and no third-party JavaScript.

---

## Quick start

With Python 3.9 or later installed, run this command from the project directory. The server scans local logs on first launch if no ledger exists.

```bash
python serve.py --open
```

The dashboard opens at [http://127.0.0.1:8791/](http://127.0.0.1:8791/). To use port 8901, run `python serve.py --port 8901 --open`. Install `zstandard` first if you use compressed DSH logs.

### Commands

```bash
python collect.py            # scan all sources and write data/token-data.json
python collect.py -q         # quiet mode
python make_demo.py          # write synthetic demo data (for previewing)
python serve.py              # http://127.0.0.1:8791
python serve.py --port 9000  # custom port
python serve.py --open       # open the browser automatically
```

### API

| Route | Description |
|---|---|
| `GET /` | Dashboard UI |
| `GET /data/token-data.json` | Aggregated data |
| `GET /api/status` | `{ok, generatedAt, total, rows}` |
| `GET /api/refresh` | Re-run the collector and return the new total |
| `POST /api/import` | Import a CSV/JSON export from another machine (multipart `file`, optional `source`) |
| `POST /api/imports` | `{action:"list"}` or `{action:"delete", source}` |

---

## Importing data from another machine (merge / dedup)

You can export a CSV/JSON from one machine and import it into another:

```bash
python collect.py --import other-machine.csv --source "work-pc"
python collect.py --list-imports
```

or use the **Import** button in the toolbar (multipart upload, `source` defaults to the file name).

CSV exports use the columns
`date,tool,workspace,model,provider,source,calls,total,input,output,cache,costCNY,costUSD,credits,costEst`.
The `credits` and `costEst` columns are optional on import; older CSV/JSON files remain compatible. `credits` is used by the credits trend / KPI when present.

**How duplicates are avoided**

Every row is keyed by `(source, date, tool, workspace, model, provider)`.
The importer keeps the **maximum** value of each numeric field per key:

- Importing the same file twice does **not** double-count.
- **On master**, a new file replaces the stored file for the same source and format. Give each device a distinct, stable source name and export its full history. Uploading only today's rows can remove earlier days from the dashboard.
- Local scans are stored as source `local`; imported files live in
  `data/imports/<source>.csv` (or `.json`) and are re-merged on every rebuild.

The dashboard shows a **Source** column and source filter chips when imports exist.

### Local 1.1.0 build and master

The local 1.1.0 ZIP adds incremental merging, import validation, scan warnings and automatic backups. These changes have not been merged into `master`. Check `python collect.py --help` for the `--restore` option to identify a build with recovery support.

That build keeps five versions per source in `data/backups/imports/` and five dashboard snapshots in `data/backups/dashboard/`. Stop the server and run `python collect.py --restore "path-to-backup"`. Restoring an import rebuilds the ledger. Restoring a snapshot changes the dashboard until the next scan. Keep these private usage files out of public uploads.

---

## Project layout

```
token-ledger/
├── collect.py          # log scanner -> data/token-data.json
├── make_demo.py        # synthetic demo data generator
├── serve.py            # tiny local HTTP server + refresh API
├── index.html          # single-file dashboard UI (no build step)
├── docs/               # screenshots
├── data/               # generated output (git-ignored)
└── LICENSE
```

### Data model

`data/token-data.json` is a compact, self-contained snapshot:

```jsonc
{
  "generatedAt": "2026-01-01T12:00:00+08:00",
  "usdToCny": 6.72,
  "hasEstimatedCost": true,
  "hasCredits": true,
  "rows": [
    {
      "date": "2026-01-01",
      "tool": "DSH",
      "workspace": "my-project",
      "model": "some-model",
      "provider": "some-provider",
      "calls": 12,
      "total": 1234567,   // input + output + cacheRead (see per-source rules)
      "input": 1000,
      "output": 500,
      "cache": 1233067,
      "costCNY": 0.12,
      "costUSD": 0.0,
      "credits": 0,       // optional credits (WorkBuddy / import)
      "costEst": true     // optional, true when the cost is an estimate
    }
  ],
  "summary": { "byDate": [], "byTool": [], "byWorkspace": [], "byModel": [], "byProvider": [] },
  "wallet": { /* optional cost ledger */ }
}
```

### How token totals are computed

- **DSH**: `totalTokens = inputTokens + outputTokens + cacheReadTokens`
- **Antigravity**: `totalTokens` from the ledger
- **Codex**: `input_tokens + output_tokens` — Codex's `input_tokens` already includes `cached_input_tokens` (and its own `total_tokens` equals `input_tokens + output_tokens`), so cached tokens must not be added a second time.
- **Trae**: `total_tokens` from the log line
- **Claude Code**: fresh input + output + cache write + cache read; the display's `cache` column is cache reads and `input` includes fresh input + cache writes.
- **Gemini CLI**: `input + output + thoughts`; `cached` is a subset of input and is not added again.
- **OpenCode**: `tokens.total` when present (fallback: input + output + reasoning + cache read + cache write).
- **Cline / Roo Code / Kilo Code**: `tokensIn + tokensOut + cacheReads + cacheWrites`.
- **Continue**: `promptTokens + completionTokens`; `cachedTokens` is a subset of prompt tokens.
- **WorkBuddy credits**: no token transcript; daily credits are stored in `credits`, while token fields stay 0.

### How costs are computed

- **DSH**: the wallet ledger stores CNY cost per `(day, model)` with no project/provider. The cost of each model is distributed across that model's rows proportionally to token counts, so the **per-model and total figures are exact** while per-project values are estimates.
- **Antigravity**: per-call USD cost from the ledger, converted to CNY with the exchange rate recorded by Antigravity (`exchangeRateToCNY`, fallback `6.72`).
- **Codex**: every `token_usage_record` carries the **model name** and the three token classes (fresh input / cached input / output). Cost is estimated from the model's official OpenAI standard rate (`CODEX_PRICES` in `collect.py`, source: [OpenAI API pricing](https://developers.openai.com/api/docs/pricing)), then converted to CNY with the same exchange rate. This is an **API-equivalent estimate** — if you use Codex through a ChatGPT subscription the real bill is the flat plan price, not this number.
- **Claude Code**: calculated from Anthropic list prices (`ANTHROPIC_PRICES`, input / output / cache read / 5m cache write), then converted with `usdToCny`; source: [Claude pricing](https://platform.claude.com/docs/en/about-claude/pricing).
- **Gemini CLI**: calculated from Google list prices (`GEMINI_PRICES`, input / output / cache read); thinking tokens are billed at the output rate; source: [Gemini API pricing](https://ai.google.dev/gemini-api/docs/pricing).
- **OpenCode / Cline / Roo Code / Kilo Code**: use a positive USD `cost` supplied by the tool when present, otherwise the generic estimator fills it.
- **Continue**: no local cost → generic estimator fills it when a price is known.
- **Trae / WorkBuddy credits**: no local billing data → shown as `—` (WorkBuddy credits are shown separately in `credits`).

### Estimating costs for imported / unpriced rows

Rows that arrive with `costCNY = 0` (e.g. a CSV/JSON imported from another
machine whose dashboard had no billing data) are filled by
`fill_estimated_costs()` and get `costEst: true`; the UI then shows the cost
with an **`≈`** prefix and the KPI subtitle says 「费用含估算(≈)」.

Estimation priority (CNY per 1M tokens, `(input, output, cache)`):

1. **Local DSH wallet blended rate** for the same model (actual CNY/token seen
   on this machine), also reused from any already-priced ledger rows.
2. **OpenAI list price** (`CODEX_PRICES`, USD × `usdToCny`) for `gpt-*` models.
3. **Anthropic / Google list prices** (`ANTHROPIC_PRICES`, `GEMINI_PRICES`, USD × `usdToCny`) for Claude and Gemini models.
4. **`EST_PRICE_CNY`** table for other models — list prices checked 2026-12-22:

| Models | Source | input / output / cache (CNY per 1M) |
|---|---|---|
| `deepseek-v4-pro` | [DeepSeek API](https://api-docs.deepseek.com/quick_start/pricing/) peak × 6.72 | 8.87 / 26.61 / 0.30 |
| `glm-5.3-flash` | [BigModel](https://docs.bigmodel.cn/cn/guide/start/pricing) | 0.80 / 2.80 / 0.23 |
| `grok-4.5`, `grok-4.7` | [xAI](https://docs.grok.com/developers/pricing) USD × 6.72 | 13.44 / 40.32 / 2.02–3.36 |
| `kimi-k3`, `kimi-k3.1-pro` | [Kimi](https://www.kimi.com/resources/kimi-k3-1-pro-pricing) | 20/100/2.0 · 13/68/1.3 |
| `step-5`, `step-5-preview` | [StepFun](https://platform.stepfun.com/docs/zh/guides/pricing/details) | 7 / 20 / 0.70 |
| `hy3`, `hy3-x`, `hy4-preview` | [Tencent Hunyuan](https://cloud.tencent.cn/document/product/1823/130055) | 1/4/0.25 · 6/18/0.30 |
| Qoder tiers (`quest-auto`, `auto`, `quest-ultimate`, `performance`, `lite`, `qmodel_*`, `dfmodel`, `cmodel`, `custom_model`, `unknown`) | [Qoder model selector](https://docs.qoder.com/user-guide/chat/model-tier-selector) credit multiplier × Kimi-K3.1-Pro reference | 0.3× ~ 2.0× of 13/68/1.3 |

Models that are still unknown (e.g. `codex-auto-review`, `gemini-4-neon`,
`GPT-OSS 120B`) stay unpriced and show `—`.

> Estimates are API-equivalent references, not subscription invoices:
> Qoder bills by Credits and WorkBuddy by credits, and Codex runs on a ChatGPT plan.

---

## Dashboard visualizations

- **Token contribution heatmap** — fixed GitHub-style 53 columns × 7 rows (371 cells, 16px each). The grid never stretches or shrinks with the amount of data; narrow screens scroll it horizontally. It always covers the 53 weeks ending at the latest filtered date.
- **Model / total trend chart** — metric switch for Token / Cost / Credits, view switch for By Model (Top 8) / Total. Hovering shows the exact period values (plus total), and the chart supports fullscreen mode.
- **Long history controls** — quick preset ranges (7d / 30d / 90d / 1y / YTD / all), date inputs, and day / week / month / year grain. The token bar chart is capped to a readable window (1 month / 3 months / 6 months) and has a Total mode that hides date labels; it scrolls instead of crushing bars when needed.

---

## Extending

To add a new source, implement a `collect_<name>(log)` function in `collect.py` that returns cells plus a `tool` / `calls` summary, and append it in `build()`. Each cell is keyed by `(day, workspace, model, provider)` with `[calls, total, input, output, cache, costUSD, credits]`; additional scanners already follow this layout.

## License

[**MITNC-1.0** (`LicenseRef-MITNC-1.0`, MIT + NO CLAUDE)](LICENSE) — free to use, modify, and distribute, subject to the Section 2 NO CLAUDE exclusion.
