#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Token Ledger collector.

Scans the local AI-tool logs on this machine and writes a compact
data/token-data.json consumed by the dashboard web UI.

Sources
-------
1. DSH      ~/.dsh/sessions/**/session.v4.jsonl.zstd   (zstd JSONL)
2. Gemini   ~/.gemini/antigravity/pricing_ledger_v1.json
            + ~/.gemini/antigravity/conversation_summaries.db (workspace attribution)
3. Codex    ~/.codex/sessions/**/*.jsonl and ~/.codex/archived_sessions/**/*.jsonl
4. Trae CN  %APPDATA%/Trae CN/logs/*/Modular/ai-agent_*_stdout.log
5. Claude Code  ~/.claude/projects/**/*.jsonl
6. Gemini CLI   ~/.gemini/tmp/*/chats/session-*.json(l)
7. OpenCode     opencode.db + storage/message/**/*.json
8. Cline / Roo Code / Kilo Code
                VS Code globalStorage task logs (ui_messages.json)
9. Continue     ~/.continue/sessions/*.json
10. WorkBuddy   ~/.wb-switch/official_usage_cache.json (积分汇总)

Notes
-----
* DSH usage is deduplicated by (turn, step, message content, usage) because
  seeded/replayed sessions contain byte-identical copies of earlier turns.
* Token convention used everywhere: totalTokens = inputTokens + outputTokens + cacheReadTokens
  (i.e. cached reads count as tokens).  This matches the per-tool "totalTokens".
* Codex total = input_tokens + output_tokens (cached_input_tokens is already
  included in input_tokens; Codex's own "total_tokens" follows the same rule).
* Gemini CLI input already includes cached tokens and total = input + output + thoughts;
  cached tokens are exposed as a subset and are not added again.
* Claude Code / Cline / Roo / Kilo cache writes and cache reads are both reported; the
  dashboard's `cache` column stores reads and `input` includes fresh input + cache writes.
* OpenCode stores a provider-computed cost and total, so those values are used as-is.
* All timestamps are reported in UTC+8 (Asia/Shanghai).
"""

import argparse
import datetime as _dt
import glob
import json
import os
import re
import sqlite3
import sys
import time
from collections import defaultdict

TZ = _dt.timezone(_dt.timedelta(hours=8))
HOME = os.path.expanduser("~")
DSH_SESS = os.path.join(HOME, ".dsh", "sessions")
DSH_WALLET = os.path.join(HOME, ".dsh", ".dshw-usage.json")
DSH_CREDS = os.path.join(HOME, ".dsh", ".credentials.yaml")
AGY_DIR = os.path.join(HOME, ".gemini", "antigravity")
AGY_LEDGER = os.path.join(AGY_DIR, "pricing_ledger_v1.json")
AGY_DB = os.path.join(AGY_DIR, "conversation_summaries.db")
CODEX_DIR = os.path.join(HOME, ".codex")
CODEX_SESS = os.path.join(CODEX_DIR, "sessions")
CODEX_ARCH = os.path.join(CODEX_DIR, "archived_sessions")
CLAUDE_DIR = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME, ".claude")
CLAUDE_PROJECTS = os.path.join(CLAUDE_DIR, "projects")
GEMINI_HOME = os.environ.get("GEMINI_HOME") or os.path.join(HOME, ".gemini")
GEMINI_TMP = os.path.join(GEMINI_HOME, "tmp")
CONTINUE_DIR = os.environ.get("CONTINUE_GLOBAL_DIR") or os.path.join(HOME, ".continue")
LOCALAPPDATA = os.environ.get("LOCALAPPDATA") or os.path.join(HOME, "AppData", "Local")
APPDATA = os.environ.get("APPDATA") or os.path.join(HOME, "AppData", "Roaming")
WB_USAGE_CACHE = os.path.join(HOME, ".wb-switch", "official_usage_cache.json")

if os.environ.get("OPENCODE_DATA_DIR"):
    OPENCODE_DIRS = [os.environ["OPENCODE_DATA_DIR"]]
else:
    OPENCODE_DIRS = [
        os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.join(HOME, ".local", "share"), "opencode"),
        os.path.join(HOME, ".opencode"),
        os.path.join(LOCALAPPDATA, "opencode"),
        os.path.join(APPDATA, "opencode"),
    ]

# VS Code-family hosts that may hold Cline / Roo Code / Kilo Code task logs.
VSCODE_VARIANTS = [
    "Code", "Code - Insiders", "Code - Exploration", "VSCodium", "Cursor",
    "Windsurf", "Trae CN", "Trae", "Qoder", "Qoder CN", "CodeBuddy", "Antigravity",
]

TASK_EXTENSIONS = {
    "saoudrizwan.claude-dev": ("Cline", "cline"),
    "rooveterinaryinc.roo-cline": ("Roo Code", "roo-code"),
    "kilocode.kilo-code": ("Kilo Code", "kilo-code"),
    "kilocode.kilo-code-insiders": ("Kilo Code", "kilo-code"),
}

OUT_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(OUT_DIR, "data")
OUT_FILE = os.path.join(DATA_DIR, "token-data.json")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _dec_zstd(path):
    import zstandard as zstd

    with open(path, "rb") as fh:
        return zstd.ZstdDecompressor().stream_reader(fh).read().decode("utf-8", "replace")


def _iter_jsonl(text):
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            yield json.loads(line)
        except Exception:
            continue


def _fmt_day(d):
    return d.strftime("%Y-%m-%d")


def _day_from_ms(ms):
    if not ms:
        return "?"
    try:
        return _fmt_day(_dt.datetime.fromtimestamp(ms / 1000, TZ))
    except Exception:
        return "?"


def _day_from_iso(value):
    """Parse an ISO timestamp (or date) and return a UTC+8 YYYY-MM-DD day."""
    if not value:
        return "?"
    txt = str(value).strip()
    if not txt:
        return "?"
    try:
        dt = _dt.datetime.fromisoformat(txt.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
        return _fmt_day(dt.astimezone(TZ))
    except Exception:
        m = re.match(r"^(\d{4}-\d{2}-\d{2})", txt)
        return m.group(1) if m else "?"


def _day_from_any(value):
    """Parse epoch seconds/milliseconds or an ISO timestamp into a day."""
    if value is None or value == "":
        return "?"
    if isinstance(value, (int, float)):
        num = float(value)
        if num > 1e11:  # milliseconds
            return _day_from_ms(num)
        if num > 1e8:   # seconds
            return _day_from_ms(num * 1000)
        return "?"
    txt = str(value).strip()
    if re.fullmatch(r"\d{10}(\.\d+)?", txt):
        return _day_from_any(float(txt) * 1000)
    if re.fullmatch(r"\d{13}", txt):
        return _day_from_any(float(txt))
    return _day_from_iso(txt)


def _display_path(p):
    """Shorten a Windows path for display; keep it recognizable."""
    if not p:
        return ""
    p = p.replace("/", "\\")
    low = p.lower()
    home = HOME.replace("/", "\\").lower()
    if low.startswith(home):
        p = "~" + p[len(HOME):]
    return p


def _classify_workspace(cwd, extra=""):
    """Map a raw cwd/workspace to a friendly project bucket.

    The bucket is derived from the last path component of the workspace so the
    tool works for any user without hard-coded project names.
    """
    raw = str(cwd or "").strip() or str(extra or "").strip()
    if not raw:
        return "其他"
    s = raw.lower().replace("\\", "/").rstrip("/")
    # strip file:// URI prefix and url-encoded characters
    if s.startswith("file:///"):
        s = s[8:]
    elif s.startswith("file://"):
        s = s[7:]
    try:
        from urllib.parse import unquote

        s = unquote(s)
    except Exception:
        pass
    s = s.replace("\\", "/").rstrip("/")
    name = s.rsplit("/", 1)[-1] if "/" in s else s

    if name.lower() in ("default-workspace", "the coding assistant"):
        return "默认工作区"
    if not name or name in (".", ".."):
        return "其他"
    return name


def _safe_float(x):
    try:
        return float(x)
    except Exception:
        return 0.0


def _int(x):
    try:
        return int(x or 0)
    except Exception:
        return 0


# --------------------------------------------------------------------------- #
# Codex model pricing (USD per 1M tokens, OpenAI standard rates)
# Source: https://developers.openai.com/api/docs/pricing
#   input = fresh (uncached) input, output, cached = cached input read.
# Models that are not listed (e.g. "codex-auto-review") simply cost 0.
# --------------------------------------------------------------------------- #
CODEX_PRICES = {
    "gpt-6.3-astra": (8.00, 40.00, 0.40),
    "gpt-6.2-sol": (2.00, 10.00, 0.10),
    "gpt-6.1-terra": (1.00, 5.00, 0.05),
    "gpt-6-luna": (0.10, 0.50, 0.01),
    "gpt-6.2-astra": (8.00, 40.00, 0.40),
    "gpt-6-astra": (10.00, 50.00, 1.00),
    "gpt-6.1-sol": (2.00, 10.00, 0.10),
    "gpt-6-sol": (2.00, 10.00, 0.20),
    "gpt-5.6-sol": (5.00, 30.00, 0.50),
    "gpt-5.6-terra": (2.00, 12.00, 0.20),
    "gpt-5.6-luna": (0.20, 1.20, 0.02),
    "gpt-5.5": (5.00, 30.00, 0.50),
    "gpt-5.4": (2.50, 15.00, 0.25),
    "gpt-5.4-mini": (0.75, 4.50, 0.075),
    "gpt-5.4-nano": (0.20, 1.25, 0.02),
    "gpt-5.3-codex": (1.75, 14.00, 0.175),
    "gpt-5.2": (1.75, 14.00, 0.175),
    "gpt-5.1": (1.25, 10.00, 0.125),
    "gpt-4.1": (2.00, 8.00, 0.50),
    "gpt-4.1-mini": (0.40, 1.60, 0.10),
    "gpt-4o": (2.50, 10.00, 1.25),
    "gpt-4o-mini": (0.15, 0.60, 0.075),
}


def _codex_cost(model, input_tokens, output_tokens, cached_tokens):
    """Estimate USD cost for a Codex call using official per-token rates.

    Codex's ``input_tokens`` already contains ``cached_input_tokens``, so the
    fresh (uncached) input is ``input_tokens - cached_input_tokens``.
    """
    pr = CODEX_PRICES.get(model)
    if not pr:
        return 0.0
    fresh = max(0, input_tokens - cached_tokens)
    return (fresh * pr[0] + cached_tokens * pr[2] + output_tokens * pr[1]) / 1_000_000.0


# Anthropic Claude list prices, USD per 1M tokens:
#   (fresh input, output, cache read, 5m cache write)
# Source: https://platform.claude.com/docs/en/about-claude/pricing (checked 2026-12-22)
ANTHROPIC_PRICES = {
    "claude-fable-5-2": (8.00, 40.00, 0.20, 10.00),
    "claude-mythos-5-2": (8.00, 40.00, 0.20, 10.00),
    "claude-fable-5-1": (10.00, 50.00, 0.25, 12.50),
    "claude-mythos-5-1": (10.00, 50.00, 0.25, 12.50),
    "claude-fable-5": (10.00, 50.00, 1.00, 12.50),
    "claude-mythos-5": (10.00, 50.00, 1.00, 12.50),
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00),
    "claude-opus-5": (5.00, 25.00, 0.50, 6.25),
    "claude-opus-4-8": (5.00, 25.00, 0.50, 6.25),
    "claude-opus-4-7": (5.00, 25.00, 0.50, 6.25),
    "claude-opus-4-6": (5.00, 25.00, 0.50, 6.25),
    "claude-opus-4-5": (5.00, 25.00, 0.50, 6.25),
    "claude-opus-4-1": (15.00, 75.00, 1.50, 18.75),
    "claude-opus-4": (15.00, 75.00, 1.50, 18.75),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
    "claude-sonnet-5": (2.00, 10.00, 0.20, 2.50),
    "claude-sonnet-4-6": (3.00, 15.00, 0.30, 3.75),
    "claude-sonnet-4-5": (3.00, 15.00, 0.30, 3.75),
    "claude-sonnet-4": (3.00, 15.00, 0.30, 3.75),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
    "claude-haiku-4-5": (1.00, 5.00, 0.10, 1.25),
}

# Google Gemini list prices, USD per 1M tokens: (input, output, cache read).
# Source: https://ai.google.dev/gemini-api/docs/pricing (checked 2026-12-22)
GEMINI_PRICES = {
    "gemini-3-flash-preview": (0.50, 3.00, 0.05),
    "gemini-3-flash": (0.50, 3.00, 0.05),
    "gemini-3-pro-preview": (2.00, 12.00, 0.20),
    "gemini-3-pro": (2.00, 12.00, 0.20),
    "gemini-3.1-pro-preview": (2.00, 12.00, 0.20),
    "gemini-3.1-flash-lite": (0.25, 1.50, 0.025),
    "gemini-2.5-flash": (0.30, 2.50, 0.075),
    "gemini-2.5-pro": (1.25, 10.00, 0.31),
}


def _price_lookup(table, model):
    """Look up a model price, tolerating provider prefixes and date suffixes."""
    if not model:
        return None
    name = str(model).strip().lower().replace(".", "-")
    if ":" in name:
        name = name.rsplit(":", 1)[-1]
    candidates = [name, name.replace("claude-", "", 1) if name.startswith("claude-") else name]
    for cand in candidates:
        for key, val in table.items():
            if cand == str(key).strip().lower().replace(".", "-"):
                return val
    # Longest-prefix match handles dated IDs such as claude-opus-5-5-20260101.
    for cand in candidates:
        best = None
        best_val = None
        for key, val in table.items():
            kn = str(key).strip().lower().replace(".", "-")
            if cand.startswith(kn + "-"):
                if best is None or len(kn) > len(best):
                    best = kn
                    best_val = val
        if best:
            return best_val
    return None


def _claude_cost_usd(model, fresh_input, output, cache_read, cache_write):
    pr = _price_lookup(ANTHROPIC_PRICES, model)
    if not pr:
        return 0.0
    return (
        max(0, fresh_input) * pr[0]
        + max(0, output) * pr[1]
        + max(0, cache_read) * pr[2]
        + max(0, cache_write) * pr[3]
    ) / 1_000_000.0


def _gemini_cost_usd(model, input_tokens, output_and_thoughts, cached_tokens):
    pr = _price_lookup(GEMINI_PRICES, model)
    if not pr:
        return 0.0
    fresh = max(0, input_tokens - cached_tokens)
    return (
        fresh * pr[0]
        + max(0, output_and_thoughts) * pr[1]
        + max(0, cached_tokens) * pr[2]
    ) / 1_000_000.0


# --------------------------------------------------------------------------- #
# Estimated CNY prices for rows that carry NO cost (imported CSV/JSON from
# another machine, or models the local wallet never billed).
# Tuple = (fresh input, output, cache hit) per 1M tokens in CNY.
#
# Sources (checked 2026-12-22):
#  - DeepSeek API: https://api-docs.deepseek.com/quick_start/pricing/
#      deepseek-v4-pro: cache $0.044 / miss $1.32 / out $3.96 per 1M (peak) x 6.72
#  - Z.AI / BigModel GLM: https://docs.bigmodel.cn/cn/guide/start/pricing
#      GLM-5.3-Flash: 0.8 in / 2.8 out / 0.23 cache (CNY)
#  - xAI: https://docs.grok.com/developers/pricing  (USD x 6.72)
#      grok-4.5: 2 / 6 / 0.30     grok-4.7: 2 / 6 / 0.50
#  - Kimi: https://www.kimi.com/resources/kimi-k3-1-pro-pricing (CNY)
#      kimi-k3.1-pro: 13 / 68 / 1.30
#  - StepFun: https://platform.stepfun.com/docs/zh/guides/pricing/details
#      step-5 / step-5-preview: 7 / 20 / 0.70 (CNY)
#  - Tencent Hunyuan: https://cloud.tencent.cn/document/product/1823/130055
#      hy3: 1 / 4 / 0.25   hy4-preview: 6 / 18 / 0.30 (CNY)
#  - Qoder: https://docs.qoder.com/user-guide/chat/model-tier-selector
#      Credits multiplier relative to 1.0x reference (taken as Kimi-K3.1-Pro list
#      price 13 / 68 / 1.30 CNY): Auto .3x, Ultimate 2.0x, Fast .6x,
#      Qwen3.8-Max .5x, DeepSeek-Flash .1x, Efficient .1x.
#      Unknown aliases are priced at 1.0x.  These are rough estimates because
#      Qoder bills by Credits on a subscription plan.
#  - GPT models are priced in USD by CODEX_PRICES and converted at usdToCny.
# --------------------------------------------------------------------------- #
EST_PRICE_CNY = {
    # DeepSeek (peak / official)
    "deepseek-v4-pro": (1.32 * 6.72, 3.96 * 6.72, 0.044 * 6.72),
    # GLM
    "glm-5.3-flash": (0.8, 2.8, 0.23),
    # xAI Grok
    "grok-4.5": (2.00 * 6.72, 6.00 * 6.72, 0.30 * 6.72),
    "grok-4.7": (2.00 * 6.72, 6.00 * 6.72, 0.50 * 6.72),
    # Kimi
    "kimi-k3.1-pro": (13.0, 68.0, 1.3),
    "kimi-k3": (20.0, 100.0, 2.0),
    # StepFun
    "step-5": (7.0, 20.0, 0.7),
    "step-5-preview": (7.0, 20.0, 0.7),
    # Tencent Hunyuan
    "hy3": (1.0, 4.0, 0.25),
    "hy3-x": (1.0, 4.0, 0.25),
    "hy4-preview": (6.0, 18.0, 0.3),
    # Qoder credit tiers (multiplier x 13 / 68 / 1.30)
    "quest-auto": (13 * 0.3, 68 * 0.3, 1.3 * 0.3),
    "auto": (13 * 0.3, 68 * 0.3, 1.3 * 0.3),
    "quest-ultimate": (13 * 2.0, 68 * 2.0, 1.3 * 2.0),
    "performance": (13 * 0.6, 68 * 0.6, 1.3 * 0.6),
    "lite": (13 * 0.1, 68 * 0.1, 1.3 * 0.1),
    "qmodel_38max": (13 * 0.5, 68 * 0.5, 1.3 * 0.5),
    "qmodel_preview": (13 * 0.5, 68 * 0.5, 1.3 * 0.5),
    "dfmodel": (13 * 0.1, 68 * 0.1, 1.3 * 0.1),
    # ambiguous Qoder aliases -> 1.0x reference
    "cmodel": (13.0, 68.0, 1.3),
    "custom_model": (13.0, 68.0, 1.3),
    "unknown": (13.0, 68.0, 1.3),
}


def _estimate_cost_cny(model, total, inp, out, cache, wallet_cny_per_token, usd_rate):
    """Estimate CNY cost for a row that has no recorded cost.

    Priority:
      1. the local DSH wallet's realised CNY per token for the same model
      2. official OpenAI USD rates (CODEX_PRICES) x usd_rate
      3. EST_PRICE_CNY table (fresh input / output / cache hit)
    Returns 0.0 when the model has no known price.
    """
    if total <= 0:
        return 0.0
    name = _norm_model_name(model)
    rate_per_tok = wallet_cny_per_token.get(model) or wallet_cny_per_token.get(name)
    if rate_per_tok:
        return total * rate_per_tok
    pr = CODEX_PRICES.get(name)
    if pr:
        fresh = max(0, inp - cache)
        return (fresh * pr[0] + cache * pr[2] + out * pr[1]) / 1_000_000.0 * usd_rate
    pr = _price_lookup(ANTHROPIC_PRICES, name)
    if pr:
        fresh = max(0, inp - cache)
        return (fresh * pr[0] + cache * pr[2] + out * pr[1]) / 1_000_000.0 * usd_rate
    pr = _price_lookup(GEMINI_PRICES, name)
    if pr:
        fresh = max(0, inp - cache)
        return (fresh * pr[0] + cache * pr[2] + out * pr[1]) / 1_000_000.0 * usd_rate
    pr = EST_PRICE_CNY.get(name)
    if pr:
        return (max(0, inp) * pr[0] + cache * pr[2] + max(0, out) * pr[1]) / 1_000_000.0
    return 0.0


MODEL_ALIASES = {
    "kimi-k3-1": "kimi-k3",
    "deepseek-v4-flash": "deepseek-flash",
}


def _norm_model_name(model):
    """Normalise a model name: strip provider prefixes (e.g. 'cn:') and map aliases."""
    if not model:
        return ""
    name = str(model).strip()
    if ":" in name:
        name = name.rsplit(":", 1)[-1]
    return MODEL_ALIASES.get(name, name)


def fill_estimated_costs(rows, wal, usd_rate, log=print):
    """Fill costCNY for rows that have zero cost, marking them costEst=True."""
    wallet_rate = {}
    if wal:
        for model, v in wal.get("by_model", {}).items():
            tok, cost = v[1], v[2]
            if tok > 0 and cost > 0:
                wallet_rate[model] = cost / tok
    # Also reuse the blended rate of rows already priced from a real ledger
    # (e.g. Antigravity) so same-named models elsewhere are estimated alike.
    priced = {}
    for r in rows:
        if (r.get("costCNY") or 0) > 0 and r.get("total", 0) > 0 and not r.get("costEst"):
            name = _norm_model_name(r.get("model", ""))
            a = priced.setdefault(name, [0, 0.0])
            a[0] += r["total"]
            a[1] += r["costCNY"]
    for name, (tok, cost) in priced.items():
        wallet_rate.setdefault(name, cost / tok)

    n = 0
    for r in rows:
        if (r.get("costCNY") or 0) > 0 or (r.get("costUSD") or 0) > 0:
            continue
        if not r.get("total"):
            continue
        c = _estimate_cost_cny(
            r.get("model", ""), r.get("total", 0), r.get("input", 0),
            r.get("output", 0), r.get("cache", 0), wallet_rate, usd_rate,
        )
        if c > 0:
            r["costCNY"] = round(c, 6)
            r["costEst"] = True
            n += 1
    if n:
        log(f"Estimated cost for {n} unpriced rows (costEst=True)")
    return n


# --------------------------------------------------------------------------- #
# DSH
# --------------------------------------------------------------------------- #
def _dsh_usage(o):
    """Return (total, input, output, cache) from a DSH event (max usage node)."""
    usages = []

    def walk(x):
        if isinstance(x, dict):
            if "totalTokens" in x and ("inputTokens" in x or "outputTokens" in x):
                usages.append(x)
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(o)
    if not usages:
        return 0, 0, 0, 0
    b = max(usages, key=lambda u: _int(u.get("totalTokens")))
    return (
        _int(b.get("totalTokens")),
        _int(b.get("inputTokens")),
        _int(b.get("outputTokens")),
        _int(b.get("cacheReadTokens")),
    )


def _dsh_identity(o):
    d = o.get("data", {}) or {}
    m = d.get("message", {}) or {}
    u = d.get("usage", {}) or {}
    return json.dumps(
        {"t": d.get("turn"), "s": d.get("step"), "c": m.get("content"), "u": u},
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )


def collect_dsh(log=print):
    """Scan all DSH sessions, dedupe, attribute to workspace + day + provider."""
    if not os.path.isdir(DSH_SESS):
        log("DSH: sessions dir not found, skipped")
        return None

    uniq = {}                    # identity -> [total, in, out, cache, model, provider]
    occ = defaultdict(list)      # identity -> [(workspace, day)]
    session_count = 0
    failed = 0

    groups = sorted(os.listdir(DSH_SESS))
    for gi, g in enumerate(groups, 1):
        gp = os.path.join(DSH_SESS, g)
        if not os.path.isdir(gp):
            continue
        sids = sorted(os.listdir(gp))
        for sid in sids:
            sp = os.path.join(gp, sid, "session.v4.jsonl.zstd")
            if not os.path.exists(sp):
                continue
            session_count += 1
            try:
                text = _dec_zstd(sp)
            except Exception:
                failed += 1
                continue
            hdr = {}
            events = []
            for o in _iter_jsonl(text):
                if o.get("type") == "session" and not hdr:
                    hdr = o
                events.append(o)
            day = _day_from_ms(hdr.get("createdAt"))
            cwd = hdr.get("cwd") or g
            ws = _classify_workspace(cwd)
            for o in events:
                ty = o.get("type")
                if ty not in ("assistant/message", "compaction/summary"):
                    continue
                tt, ti, to, tc = _dsh_usage(o)
                if tt == 0 and ti == 0 and to == 0:
                    continue
                k = _dsh_identity(o)
                if k not in uniq:
                    d = o.get("data", {}) or {}
                    if ty == "compaction/summary":
                        model = d.get("model") or "compaction"
                        provider = d.get("provider") or ""
                    else:
                        src = ((d.get("message", {}) or {}).get("source", {}) or {})
                        model = src.get("model") or "unknown"
                        provider = src.get("provider") or ""
                    uniq[k] = [tt, ti, to, tc, model, provider]
                occ[k].append((ws, day))
        log(f"  DSH group {gi}/{len(groups)}: {g}  (sessions so far: {session_count})")

    # Aggregate: attribute each unique response to the earliest (day, workspace)
    cells = defaultdict(lambda: [0, 0, 0, 0, 0, 0.0])   # (day, ws, model, provider) -> calls,tot,in,out,cache,costUSD
    for k, (tt, ti, to, tc, model, provider) in uniq.items():
        best = min(occ[k], key=lambda x: (x[1], x[0]))
        day, ws = best[1], best[0]
        c = cells[(day, ws, model, provider)]
        c[0] += 1
        c[1] += tt
        c[2] += ti
        c[3] += to
        c[4] += tc

    log(f"DSH: {session_count} sessions, {len(uniq):,} unique responses, {failed} decode failures")
    return {
        "sessions": session_count,
        "unique": len(uniq),
        "cells": cells,
    }


# --------------------------------------------------------------------------- #
# Antigravity (Gemini)
# --------------------------------------------------------------------------- #
def _agy_workspace_map():
    m = {}
    if not os.path.exists(AGY_DB):
        return m
    try:
        con = sqlite3.connect(AGY_DB)
        for cid, w in con.execute("SELECT conversation_id, workspace_uris FROM conversation_summaries"):
            m[cid] = w or ""
        con.close()
    except Exception:
        pass
    return m


def collect_agy(log=print):
    if not os.path.exists(AGY_LEDGER):
        log("Antigravity: ledger not found, skipped")
        return None
    with open(AGY_LEDGER, encoding="utf-8") as fh:
        data = json.load(fh)
    calls = data.get("calls", {}) or {}
    wsmap = _agy_workspace_map()

    cells = defaultdict(lambda: [0, 0, 0, 0, 0.0, 0.0])
    for v in calls.values():
        cid = v.get("cascadeId") or v.get("parentCascadeId")
        ws = _classify_workspace(wsmap.get(cid, ""))
        day = v.get("date") or "?"
        model = v.get("modelLabel") or v.get("model") or v.get("modelKey") or "?"
        tt = _int(v.get("totalTokens"))
        ti = _int(v.get("inputTokens"))
        to = _int(v.get("outputTokens"))
        tc = _int(v.get("cacheReadTokens"))
        cost = _safe_float(v.get("costUSD"))
        c = cells[(day, ws, model)]
        c[0] += 1
        c[1] += tt
        c[2] += ti
        c[3] += to
        c[4] += tc
        c[5] += cost

    log(f"Antigravity: {len(calls):,} calls")
    return {"calls": len(calls), "cells": cells}


def collect_agy_rate(log=print):
    """Read the USD->CNY exchange rate recorded by Antigravity."""
    p = os.path.join(AGY_DIR, "token_usage_archive_v2.json")
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as fh:
            d = json.load(fh)
        rate = _safe_float((d.get("planStatus") or {}).get("exchangeRateToCNY"))
        return rate or None
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# Trae CN standalone app logs (independent of DSH)
# --------------------------------------------------------------------------- #
TRAE_LOG_BASE = os.path.join(HOME, "AppData", "Roaming", "Trae CN", "logs")


def collect_trae_standalone(log=print):
    """Trae CN desktop app logs carry real TokenUsageEvent lines (very few)."""
    if not os.path.isdir(TRAE_LOG_BASE):
        return None
    files = glob.glob(os.path.join(TRAE_LOG_BASE, "*", "Modular", "ai-agent_*_stdout.log"))
    pat = re.compile(
        r'^(\d{4}-\d{2}-\d{2})T\d{2}:\d{2}:\d{2}.*?token usage: TokenUsageEvent \{ name: "([^"]*)", '
        r'prompt_tokens: (\d+), completion_tokens: (\d+), total_tokens: (\d+)'
    )
    cells = defaultdict(lambda: [0, 0, 0, 0, 0, 0.0])
    n = 0
    for f in files:
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                for ln in fh:
                    if "TokenUsageEvent" not in ln:
                        continue
                    m = pat.search(ln)
                    if not m:
                        continue
                    day = m.group(1)
                    name = m.group(2) or "trae"
                    ti = int(m.group(3))
                    to = int(m.group(4))
                    tt = int(m.group(5))
                    c = cells[(day, "其他", name, "trae-standalone")]
                    c[0] += 1
                    c[1] += tt
                    c[2] += ti
                    c[3] += to
                    c[4] += max(0, tt - ti - to)
                    n += 1
        except Exception:
            continue
    log(f"Trae standalone logs: {n} TokenUsageEvent lines")
    return {"calls": n, "cells": cells} if n else None


# --------------------------------------------------------------------------- #
# Codex (GPT)
# --------------------------------------------------------------------------- #
def _codex_cwd(f):
    """Read only the head of a rollout file to find session_meta cwd."""
    try:
        with open(f, encoding="utf-8", errors="replace") as fh:
            for i, ln in enumerate(fh):
                if i > 200:
                    break
                ln = ln.strip()
                if not ln:
                    continue
                if '"session_meta"' in ln:
                    try:
                        e = json.loads(ln)
                    except Exception:
                        continue
                    if e.get("type") == "session_meta":
                        p = e.get("payload") or {}
                        return p.get("cwd") or ""
    except Exception:
        pass
    return ""


def collect_codex(log=print):
    if not os.path.isdir(CODEX_SESS) and not os.path.isdir(CODEX_ARCH):
        log("Codex: sessions dir not found, skipped")
        return None

    files = []
    for pat in (
        os.path.join(CODEX_SESS, "**", "*.jsonl"),
        os.path.join(CODEX_ARCH, "**", "*.jsonl"),
    ):
        files.extend(glob.glob(pat, recursive=True))
    files = sorted(set(files))

    cells = defaultdict(lambda: [0, 0, 0, 0, 0, 0.0])
    n_records = 0
    n_arch = 0
    for f in files:
        is_arch = "archived_sessions" in f
        cwd = _codex_cwd(f)
        ws = _classify_workspace(cwd)
        m = re.match(r"rollout-(\d{4})-(\d{2})-(\d{2})", os.path.basename(f))
        day = f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else "?"
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                for ln in fh:
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        ev = json.loads(ln)
                    except Exception:
                        continue
                    if ev.get("type") != "token_usage_record":
                        continue
                    p = ev.get("payload") or {}
                    u = p.get("usage") or {}
                    ti = _int(u.get("input_tokens"))
                    to = _int(u.get("output_tokens"))
                    tc = _int(u.get("cached_input_tokens"))
                    model = p.get("model") or "codex"
                    c = cells[(day, ws, model)]
                    c[0] += 1
                    # Codex's input_tokens already includes cached_input_tokens
                    # (total_tokens = input_tokens + output_tokens), so do NOT
                    # add the cache on top again.
                    c[1] += ti + to
                    c[2] += ti
                    c[3] += to
                    c[4] += tc
                    c[5] += _codex_cost(model, ti, to, tc)
                    n_records += 1
            if is_arch:
                n_arch += 1
        except Exception:
            continue

    log(f"Codex: {len(files)} files ({n_arch} archived), {n_records:,} usage records")
    return {"files": len(files), "archived": n_arch, "records": n_records, "cells": cells}


# --------------------------------------------------------------------------- #
# Claude Code
# --------------------------------------------------------------------------- #
def collect_claude_code(log=print):
    """Scan ~/.claude/projects/**/*.jsonl for per-message usage.

    Claude Code may write several assistant content blocks for the same API
    response.  They share requestId/message.id, so usage is max-merged per
    request instead of summed, and cache writes/reads stay separate for cost.
    """
    if not os.path.isdir(CLAUDE_PROJECTS):
        log("Claude Code: projects dir not found, skipped")
        return None
    files = sorted(glob.glob(os.path.join(CLAUDE_PROJECTS, "**", "*.jsonl"), recursive=True))
    if not files:
        log("Claude Code: no session files, skipped")
        return None

    cells = defaultdict(lambda: [0, 0, 0, 0, 0, 0.0, 0.0])
    n_sessions = n_calls = failed = 0

    for f in files:
        n_sessions += 1
        msgs = {}
        file_cwd = ""
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                for idx, ln in enumerate(fh):
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        o = json.loads(ln)
                    except Exception:
                        continue
                    cwd = o.get("cwd")
                    if cwd:
                        file_cwd = cwd
                    msg = o.get("message") or {}
                    if o.get("type") != "assistant" and msg.get("role") != "assistant":
                        continue
                    usage = msg.get("usage") or o.get("usage") or {}
                    if not isinstance(usage, dict):
                        continue
                    fresh = _int(usage.get("input_tokens"))
                    out = _int(usage.get("output_tokens"))
                    cr = _int(usage.get("cache_read_input_tokens"))
                    cw = _int(usage.get("cache_creation_input_tokens"))
                    if not cw and isinstance(usage.get("cache_creation"), dict):
                        cc = usage["cache_creation"]
                        cw = _int(cc.get("ephemeral_5m_input_tokens")) + _int(cc.get("ephemeral_1h_input_tokens"))
                    if fresh + out + cr + cw <= 0:
                        continue
                    ident = o.get("requestId") or msg.get("id") or o.get("uuid") or f"{f}:{idx}"
                    model = msg.get("model") or o.get("model") or "unknown"
                    day = _day_from_any(o.get("timestamp") or msg.get("timestamp"))
                    cur = msgs.get(ident)
                    if cur is None:
                        msgs[ident] = {
                            "fresh": fresh, "out": out, "cr": cr, "cw": cw,
                            "model": model, "day": day, "cwd": cwd or "",
                        }
                    else:
                        cur["fresh"] = max(cur["fresh"], fresh)
                        cur["out"] = max(cur["out"], out)
                        cur["cr"] = max(cur["cr"], cr)
                        cur["cw"] = max(cur["cw"], cw)
                        if model and model != "unknown":
                            cur["model"] = model
                        if day != "?":
                            cur["day"] = day
                        if cwd:
                            cur["cwd"] = cwd
        except Exception:
            failed += 1

        ws = _classify_workspace(file_cwd)
        for m in msgs.values():
            total = m["fresh"] + m["out"] + m["cr"] + m["cw"]
            if total <= 0:
                continue
            day = m["day"] if m["day"] != "?" else _day_from_any(os.path.getmtime(f))
            c = cells[(day, ws, m["model"], "claude-code")]
            c[0] += 1
            c[1] += total
            c[2] += m["fresh"] + m["cw"]
            c[3] += m["out"]
            c[4] += m["cr"]
            c[5] += _claude_cost_usd(m["model"], m["fresh"], m["out"], m["cr"], m["cw"])
            n_calls += 1

    log(f"Claude Code: {n_sessions} files, {n_calls:,} calls, {failed} read failures")
    return {"files": n_sessions, "calls": n_calls, "cells": cells} if n_calls else None


# --------------------------------------------------------------------------- #
# Gemini CLI
# --------------------------------------------------------------------------- #
def _gemini_entries(path):
    """Yield (header, entries) from modern JSONL and legacy JSON session files."""
    if path.lower().endswith(".json"):
        with open(path, encoding="utf-8", errors="replace") as fh:
            try:
                obj = json.load(fh)
            except Exception:
                return
        if isinstance(obj, list):
            yield {}, obj
        elif isinstance(obj, dict):
            msgs = obj.get("messages") or obj.get("history") or obj.get("contents")
            if isinstance(msgs, list):
                yield obj, msgs
            else:
                yield obj, [obj]
        return
    header = {}
    entries = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for ln in fh:
            ln = ln.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            if not header and "type" not in obj and ("sessionId" in obj or "projectHash" in obj):
                header = obj
                continue
            entries.append(obj)
    yield header, entries


def _gemini_project_root(project_dir, header, ws_raw):
    if ws_raw:
        return ws_raw
    for key in ("projectRoot", "cwd", "workspace", "workspacePath"):
        if header.get(key):
            return header[key]
    for name in (".project_root", "project_root", "root"):
        p = os.path.join(project_dir, name)
        if os.path.isfile(p):
            try:
                with open(p, encoding="utf-8", errors="replace") as fh:
                    txt = fh.read().strip()
                if txt:
                    return txt
            except Exception:
                pass
    return project_dir


def collect_gemini_cli(log=print):
    """Scan Gemini CLI chats under ~/.gemini/tmp/<project>/chats/session-*.

    Gemini rewrites a message line while streaming, so lines with the same id
    are max-merged.  ``cached`` is a subset of input and ``thoughts`` is additive:
    total = input + output + thoughts.
    """
    if not os.path.isdir(GEMINI_TMP):
        log("Gemini CLI: tmp dir not found, skipped")
        return None
    files = []
    for pat in (
        os.path.join(GEMINI_TMP, "*", "chats", "session-*.jsonl"),
        os.path.join(GEMINI_TMP, "*", "chats", "session-*.json"),
    ):
        files.extend(glob.glob(pat))
    files = sorted(set(files))
    if not files:
        log("Gemini CLI: no chats/session-* files, skipped")
        return None

    cells = defaultdict(lambda: [0, 0, 0, 0, 0, 0.0, 0.0])
    n_sessions = n_calls = failed = 0
    for f in files:
        n_sessions += 1
        chat_dir = os.path.dirname(f)
        project_dir = os.path.dirname(chat_dir)
        session_id = os.path.basename(f)
        msgs = {}
        header = {}
        ws_raw = ""
        try:
            for hdr, entries in _gemini_entries(f):
                if hdr:
                    header = hdr
                    session_id = hdr.get("sessionId") or session_id
                    ws_raw = hdr.get("cwd") or hdr.get("projectRoot") or hdr.get("workspace") or ws_raw
                for o in entries:
                    if not isinstance(o, dict):
                        continue
                    if o.get("cwd"):
                        ws_raw = o["cwd"]
                    if o.get("type") != "gemini" and "tokens" not in o:
                        continue
                    tok = o.get("tokens") or {}
                    if not isinstance(tok, dict):
                        continue
                    ti = _int(tok.get("input"))
                    to = _int(tok.get("output"))
                    th = _int(tok.get("thoughts"))
                    cached = _int(tok.get("cached"))
                    total = _int(tok.get("total"))
                    out_all = to + th
                    if not total:
                        total = ti + out_all
                    total = max(total, ti + out_all)
                    if total <= 0:
                        continue
                    ident = o.get("id") or f"{session_id}:{len(msgs)}"
                    model = o.get("model") or header.get("model") or "gemini"
                    day = _day_from_any(o.get("timestamp") or o.get("ts"))
                    cur = msgs.get(ident)
                    if cur is None:
                        msgs[ident] = {
                            "in": ti, "out": out_all, "out_raw": to, "thoughts": th,
                            "cache": cached, "total": total, "model": model, "day": day,
                        }
                    else:
                        newvals = {
                            "in": ti, "out": out_all, "out_raw": to, "thoughts": th,
                            "cache": cached, "total": total,
                        }
                        for k, val in newvals.items():
                            cur[k] = max(cur[k], val)
                        if model:
                            cur["model"] = model
                        if day != "?":
                            cur["day"] = day
        except Exception:
            failed += 1

        ws = _classify_workspace(_gemini_project_root(project_dir, header, ws_raw))
        for m in msgs.values():
            day = m["day"] if m["day"] != "?" else _day_from_any(header.get("startTime") or os.path.getmtime(f))
            c = cells[(day, ws, m["model"], "gemini-cli")]
            c[0] += 1
            c[1] += m["total"]
            c[2] += m["in"]
            c[3] += m["out"]
            c[4] += m["cache"]
            c[5] += _gemini_cost_usd(m["model"], m["in"], m["out"], m["cache"])
            n_calls += 1

    log(f"Gemini CLI: {n_sessions} sessions, {n_calls:,} calls, {failed} read failures")
    return {"sessions": n_sessions, "calls": n_calls, "cells": cells} if n_calls else None


# --------------------------------------------------------------------------- #
# OpenCode (SQLite + JSON message store)
# --------------------------------------------------------------------------- #
def _opencode_message(o):
    if not isinstance(o, dict):
        return None
    if isinstance(o.get("tokens"), dict):
        return o
    for key in ("info", "data"):
        sub = o.get(key)
        if isinstance(sub, dict) and isinstance(sub.get("tokens"), dict):
            return sub
    return None


def _opencode_iter_records():
    """Yield (payload, source_tag) from all existing OpenCode stores."""
    seen_sources = set()
    for base in OPENCODE_DIRS:
        if not os.path.isdir(base) or base in seen_sources:
            continue
        seen_sources.add(base)
        # SQLite generations (opencode >= ~1.2)
        dbs = []
        for name in os.listdir(base):
            low = name.lower()
            if low == "opencode.db" or (low.startswith("opencode-") and low.endswith(".db")):
                dbs.append(os.path.join(base, name))
        for db in sorted(dbs, key=lambda p: (os.path.basename(p) != "opencode.db", p)):
            try:
                from urllib.parse import quote

                uri = "file:" + quote(os.path.abspath(db).replace("\\", "/")) + "?mode=ro"
                con = sqlite3.connect(uri, uri=True)
                con.execute("PRAGMA query_only=ON")
                try:
                    rows = con.execute("SELECT data FROM message").fetchall()
                except Exception:
                    rows = con.execute("SELECT data FROM messages").fetchall()
                for (raw,) in rows:
                    if not raw:
                        continue
                    try:
                        obj = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
                    except Exception:
                        continue
                    msg = _opencode_message(obj)
                    if msg is not None:
                        yield msg, f"sqlite:{db}"
                con.close()
            except Exception:
                continue
        # JSON tree generations
        msg_dir = os.path.join(base, "storage", "message")
        if os.path.isdir(msg_dir):
            for f in sorted(glob.glob(os.path.join(msg_dir, "**", "*.json"), recursive=True)):
                try:
                    with open(f, encoding="utf-8", errors="replace") as fh:
                        obj = json.load(fh)
                except Exception:
                    continue
                msg = _opencode_message(obj)
                if msg is not None:
                    yield msg, f"json:{f}"


def collect_opencode(log=print):
    """Read OpenCode message usage from SQLite and/or JSON storage."""
    cells = defaultdict(lambda: [0, 0, 0, 0, 0, 0.0, 0.0])
    seen = {}
    n_calls = n_sqlite = n_json = 0
    try:
        for msg, tag in _opencode_iter_records():
            tid = msg.get("id") or f"{tag}:{len(seen)}"
            if tid in seen:
                continue
            seen[tid] = True
            tok = msg.get("tokens") or {}
            if not isinstance(tok, dict):
                continue
            ti = _int(tok.get("input"))
            to = _int(tok.get("output"))
            reason = _int(tok.get("reasoning"))
            cache = tok.get("cache") or {}
            cr = _int(cache.get("read")) if isinstance(cache, dict) else 0
            cw = _int(cache.get("write")) if isinstance(cache, dict) else 0
            total = _int(tok.get("total")) or (ti + to + reason + cr + cw)
            if total <= 0 and ti + to + reason + cr + cw <= 0:
                continue
            day = _day_from_any((msg.get("time") or {}).get("created") if isinstance(msg.get("time"), dict) else msg.get("time"))
            path = msg.get("path") or {}
            ws = _classify_workspace(path.get("cwd") or path.get("root") if isinstance(path, dict) else "")
            model = msg.get("modelID") or msg.get("model") or "unknown"
            provider = msg.get("providerID") or "opencode"
            c = cells[(day, ws, model, provider)]
            c[0] += 1
            c[1] += total
            c[2] += ti + cw
            c[3] += to + reason
            c[4] += cr
            c[5] += _safe_float(msg.get("cost"))
            n_calls += 1
            if tag.startswith("sqlite:"):
                n_sqlite += 1
            else:
                n_json += 1
    except Exception as e:  # noqa: BLE001
        log(f"OpenCode: scan error ({e})")
    if not n_calls:
        log("OpenCode: no usage records, skipped")
        return None
    log(f"OpenCode: {n_calls:,} messages ({n_sqlite} sqlite, {n_json} json)")
    return {"calls": n_calls, "sqlite": n_sqlite, "json": n_json, "cells": cells}


# --------------------------------------------------------------------------- #
# Cline / Roo Code / Kilo Code (VS Code task logs)
# --------------------------------------------------------------------------- #
def _read_json_file(path, default=None):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return json.load(fh)
    except Exception:
        return default


def _vscode_global_storage_roots():
    roots = []
    for variant in VSCODE_VARIANTS:
        candidates = [
            os.path.join(APPDATA, variant, "User", "globalStorage"),
            os.path.join(HOME, "Library", "Application Support", variant, "User", "globalStorage"),
            os.path.join(HOME, ".config", variant, "User", "globalStorage"),
            os.path.join(HOME, ".vscode-server", "data", "User", "globalStorage"),
        ]
        for p in candidates:
            if p and os.path.isdir(p):
                roots.append(os.path.realpath(p))
    # stable unique
    return list(dict.fromkeys(roots))


def _vscode_task_history(ext_dir):
    raw = _read_json_file(os.path.join(ext_dir, "state", "taskHistory.json"), [])
    if isinstance(raw, dict):
        raw = raw.get("entries") or raw.get("tasks") or []
    out = {}
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and item.get("id"):
                out[str(item["id"])] = item
    return out


def _vscode_model_from_history(path):
    obj = _read_json_file(path, [])
    entries = obj if isinstance(obj, list) else (obj.get("messages") if isinstance(obj, dict) else [])
    if not isinstance(entries, list):
        return ""
    for item in reversed(entries):
        if not isinstance(item, dict):
            continue
        mi = item.get("modelInfo") or {}
        if isinstance(mi, dict) and mi.get("modelId"):
            return str(mi["modelId"])
        if item.get("model"):
            return str(item["model"])
        msg = item.get("message") or {}
        if isinstance(msg, dict) and msg.get("model"):
            return str(msg["model"])
    return ""


def collect_vscode_tasks(log=print):
    """Scan Cline / Roo Code / Kilo Code ui_messages.json task logs."""
    results = {}
    seen_tasks = set()
    for storage_root in _vscode_global_storage_roots():
        if not os.path.isdir(storage_root):
            continue
        try:
            children = os.listdir(storage_root)
        except Exception:
            continue
        for ext_name in children:
            meta = TASK_EXTENSIONS.get(ext_name.lower())
            if not meta:
                continue
            ext_dir = os.path.join(storage_root, ext_name)
            tasks_root = os.path.join(ext_dir, "tasks")
            if not os.path.isdir(tasks_root):
                tasks_root = ext_dir
            if not os.path.isdir(tasks_root):
                continue
            tool, provider = meta
            res = results.setdefault(tool, {
                "tool": tool, "provider": provider,
                "cells": defaultdict(lambda: [0, 0, 0, 0, 0, 0.0, 0.0]),
                "calls": 0, "tasks": 0, "files": 0,
            })
            history = _vscode_task_history(ext_dir)
            for task_id in os.listdir(tasks_root):
                task_dir = os.path.join(tasks_root, task_id)
                ui_path = os.path.join(task_dir, "ui_messages.json")
                if not os.path.isdir(task_dir) or not os.path.isfile(ui_path):
                    continue
                key = os.path.realpath(ui_path)
                if key in seen_tasks:
                    continue
                seen_tasks.add(key)
                res["tasks"] += 1
                res["files"] += 1
                ui = _read_json_file(ui_path, [])
                if isinstance(ui, dict):
                    ui = ui.get("messages") or ui.get("entries") or []
                if not isinstance(ui, list):
                    continue
                hist = history.get(str(task_id), {})
                meta_obj = _read_json_file(os.path.join(task_dir, "task_metadata.json"), {})
                task_model = str(hist.get("modelId") or "")
                if isinstance(meta_obj, dict):
                    usage = meta_obj.get("model_usage") or []
                    if isinstance(usage, list) and usage:
                        task_model = task_model or str((usage[-1] or {}).get("model_id") or "")
                if not task_model:
                    task_model = _vscode_model_from_history(
                        os.path.join(task_dir, "api_conversation_history.json")
                    )
                ws = _classify_workspace(
                    hist.get("cwdOnTaskInitialization")
                    or (meta_obj.get("cwd") if isinstance(meta_obj, dict) else "")
                )
                fallback_day = _day_from_any(task_id)
                if fallback_day == "?":
                    fallback_day = _day_from_any(os.path.getmtime(ui_path))
                for entry in ui:
                    if not isinstance(entry, dict):
                        continue
                    if entry.get("type") != "say" or entry.get("say") != "api_req_started":
                        continue
                    text = entry.get("text")
                    if not isinstance(text, str):
                        continue
                    text = text.strip()
                    if not text.startswith("{"):
                        continue
                    try:
                        p = json.loads(text)
                    except Exception:
                        continue
                    if not isinstance(p, dict):
                        continue
                    ti = _int(p.get("tokensIn"))
                    to = _int(p.get("tokensOut"))
                    cr = _int(p.get("cacheReads"))
                    cw = _int(p.get("cacheWrites"))
                    if ti + to + cr + cw <= 0:
                        continue
                    mi = entry.get("modelInfo") or p.get("modelInfo") or {}
                    if not isinstance(mi, dict):
                        mi = {}
                    model = str(mi.get("modelId") or p.get("model") or p.get("modelId") or task_model or "unknown")
                    day = _day_from_any(entry.get("ts") or p.get("ts"))
                    if day == "?":
                        day = fallback_day
                    c = res["cells"][(day, ws, model, provider)]
                    c[0] += 1
                    c[1] += ti + to + cr + cw
                    c[2] += ti + cw
                    c[3] += to
                    c[4] += cr
                    c[5] += _safe_float(p.get("cost") or entry.get("cost"))
                    res["calls"] += 1

    out = []
    for tool, res in results.items():
        if res["calls"]:
            log(f"{tool}: {res['tasks']} tasks, {res['calls']:,} API requests")
            out.append(res)
        else:
            log(f"{tool}: no token usage, skipped")
    return out


# --------------------------------------------------------------------------- #
# Continue
# --------------------------------------------------------------------------- #
def _continue_usage(usage):
    if not isinstance(usage, dict):
        return None
    prompt = usage.get("promptTokens", usage.get("inputTokens", usage.get("prompt_tokens")))
    completion = usage.get("completionTokens", usage.get("outputTokens", usage.get("completion_tokens")))
    cached = usage.get("cachedTokens", usage.get("cacheReadTokens", usage.get("cached_tokens", 0)))
    if prompt is None and completion is None:
        return None
    return _int(prompt), _int(completion), _int(cached)


def collect_continue(log=print):
    """Read Continue session aggregates/usage entries from ~/.continue/sessions."""
    sdir = os.path.join(CONTINUE_DIR, "sessions")
    if not os.path.isdir(sdir):
        log("Continue: sessions dir not found, skipped")
        return None
    files = sorted(glob.glob(os.path.join(sdir, "*.json")))
    cells = defaultdict(lambda: [0, 0, 0, 0, 0, 0.0, 0.0])
    n_sessions = n_calls = failed = 0
    seen_sessions = set()
    for f in files:
        if os.path.basename(f).lower() in ("sessions.json", "index.json"):
            continue
        obj = _read_json_file(f, None)
        if not isinstance(obj, dict):
            failed += 1
            continue
        sid = str(obj.get("sessionId") or obj.get("id") or os.path.basename(f))
        if sid in seen_sessions:
            continue
        seen_sessions.add(sid)
        n_sessions += 1
        ws = _classify_workspace(obj.get("workspaceDirectory") or obj.get("workspace") or obj.get("cwd"))
        created = obj.get("dateCreated") or obj.get("createdAt") or obj.get("lastMessageAt")
        fallback_day = _day_from_any(created) if created else _day_from_any(os.path.getmtime(f))
        top = _continue_usage(obj.get("usage"))
        model = str(obj.get("model") or obj.get("modelName") or "unknown")
        if top:
            total = top[0] + top[1]
            if total > 0:
                c = cells[(fallback_day, ws, model, "continue")]
                c[0] += 1
                c[1] += total
                c[2] += top[0]
                c[3] += top[1]
                c[4] += top[2]
                n_calls += 1
                continue

        # Older/fuller Continue sessions keep usage on individual history items.
        hist = obj.get("history") or obj.get("messages") or []
        if not isinstance(hist, list):
            continue
        for item in hist:
            if not isinstance(item, dict):
                continue
            u = _continue_usage(item.get("usage") or (item.get("message") or {}).get("usage"))
            if not u or u[0] + u[1] <= 0:
                continue
            msg = item.get("message") if isinstance(item.get("message"), dict) else {}
            m = str(item.get("model") or msg.get("model") or model or "unknown")
            day = _day_from_any(item.get("timestamp") or item.get("ts") or item.get("date"))
            if day == "?":
                day = fallback_day
            c = cells[(day, ws, m, "continue")]
            c[0] += 1
            c[1] += u[0] + u[1]
            c[2] += u[0]
            c[3] += u[1]
            c[4] += u[2]
            n_calls += 1

    if not n_calls:
        log("Continue: no token usage, skipped")
        return None
    log(f"Continue: {n_sessions} sessions, {n_calls:,} usage entries, {failed} read failures")
    return {"sessions": n_sessions, "calls": n_calls, "cells": cells}


# --------------------------------------------------------------------------- #
# WorkBuddy 积分 (official cache; no token transcript)
# --------------------------------------------------------------------------- #
def _wb_model_usage(item, total_usage):
    """Extract per-model 积分 from a daily usage item, defensively."""
    models = item.get("models")
    if isinstance(models, dict):
        pairs = list(models.items())
    elif isinstance(models, list):
        pairs = []
        for m in models:
            if isinstance(m, str):
                pairs.append((m, 0.0))
            elif isinstance(m, dict):
                pairs.append((
                    m.get("model") or m.get("modelId") or m.get("name") or m.get("id") or "unknown",
                    _safe_float(m.get("usage", m.get("credits", m.get("value", 0)))),
                ))
    else:
        pairs = []
    total = sum(max(0.0, v) for _, v in pairs)
    if total > 0 and (total_usage <= 0 or abs(total - total_usage) <= max(0.01, total_usage * 0.02)):
        return [(str(k), v) for k, v in pairs if v > 0]
    if total > 0:
        # Scale partial model details so the daily total stays exact.
        return [(str(k), v / total * total_usage) for k, v in pairs if v > 0]
    return [("unknown", total_usage)] if total_usage > 0 else []


def collect_workbuddy_credits(log=print):
    """Read WorkBuddy's official daily 积分 cache (when it has non-zero data)."""
    p = WB_USAGE_CACHE
    if not os.path.isfile(p):
        log("WorkBuddy: official usage cache not found, skipped")
        return None
    obj = _read_json_file(p, None)
    if not isinstance(obj, dict):
        log("WorkBuddy: usage cache unreadable, skipped")
        return None
    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj
    groups = []
    accounts = payload.get("accounts") if isinstance(payload, dict) else None
    if isinstance(accounts, list) and accounts:
        groups = [a for a in accounts if isinstance(a, dict)]
    elif isinstance(payload, dict) and isinstance(payload.get("daily"), list):
        groups = [payload]

    cells = defaultdict(lambda: [0, 0, 0, 0, 0, 0.0, 0.0])
    n_rows = 0
    for acct in groups:
        for item in acct.get("daily") or []:
            if not isinstance(item, dict):
                continue
            day = str(item.get("date") or "")[:10]
            usage = _safe_float(item.get("usage"))
            if usage <= 0:
                continue
            calls = _int(item.get("requests") or item.get("calls")) or 1
            for model, val in _wb_model_usage(item, usage):
                c = cells[(day, "WorkBuddy", model, "workbuddy")]
                c[0] += calls
                c[6] += val
                n_rows += 1
    if not cells:
        log("WorkBuddy: cache has no non-zero 积分 rows, skipped")
        return None
    total_credits = sum(v[6] for v in cells.values())
    log(f"WorkBuddy: {n_rows:,} daily model 积分 rows, total {total_credits:.2f}")
    return {
        "rows": n_rows,
        "credits": total_credits,
        "cells": cells,
    }


# --------------------------------------------------------------------------- #
# Wallet (DSH cost)
# --------------------------------------------------------------------------- #
def collect_wallet(log=print):
    if not os.path.exists(DSH_WALLET):
        log("Wallet: ledger not found, skipped")
        return None
    try:
        with open(DSH_WALLET, encoding="utf-8") as fh:
            d = json.load(fh)
    except Exception:
        log("Wallet: failed to read")
        return None
    events = d.get("events") or []
    by_day = defaultdict(lambda: [0, 0, 0.0])   # day -> calls,tokens,cost
    by_model = defaultdict(lambda: [0, 0, 0.0])
    by_day_model = defaultdict(lambda: [0, 0, 0.0])
    for e in events:
        day = e.get("day") or "?"
        m = e.get("model") or "?"
        tok = _int(e.get("tokens"))
        cost = _safe_float(e.get("cost"))
        a = by_day[day]
        a[0] += 1
        a[1] += tok
        a[2] += cost
        b = by_model[m]
        b[0] += 1
        b[1] += tok
        b[2] += cost
        c = by_day_model[(day, m)]
        c[0] += 1
        c[1] += tok
        c[2] += cost
    log(f"Wallet: {len(events):,} events, balance {d.get('lastBalance')}, date {d.get('date')}")
    return {
        "events": len(events),
        "balance": d.get("lastBalance"),
        "date": d.get("date"),
        "by_day": by_day,
        "by_model": by_model,
        "by_day_model": by_day_model,
        "currency": "CNY",
    }


# --------------------------------------------------------------------------- #
# imported sources (CSV/JSON from other machines) + merge
# --------------------------------------------------------------------------- #
IMPORT_DIR = os.path.join(DATA_DIR, "imports")
ROW_KEYS = ("date", "tool", "workspace", "model", "provider")
ROW_NUM = ("calls", "total", "input", "output", "cache", "costCNY", "costUSD", "credits")


def _row_key(r):
    return tuple(str(r.get(k, "")) for k in ROW_KEYS)


def _norm_row(r, source):
    out = {k: r.get(k, "") for k in ROW_KEYS}
    for k in ROW_NUM:
        try:
            out[k] = float(r.get(k) or 0)
        except Exception:
            out[k] = 0.0
    raw_est = r.get("costEst")
    out["costEst"] = raw_est is True or str(raw_est).strip().lower() in ("1", "true", "yes")
    out["source"] = source
    return out


def _merge_rows(target, incoming, source):
    """Merge rows into target keyed by ROW_KEYS, taking the MAX value per key.

    This makes imports idempotent: importing the same CSV twice does not
    double-count, and a newer export that contains larger cumulative numbers
    simply replaces the older ones for the same (date, tool, workspace, model,
    provider).  Incremental exports (newer days only) are added without
    overlapping the days already present.
    """
    index = {}
    for r in target:
        index[(r.get("source"), _row_key(r))] = r
    added = updated = 0
    for raw in incoming:
        r = _norm_row(raw, source)
        k = (source, _row_key(r))
        cur = index.get(k)
        if cur is None:
            target.append(r)
            index[k] = r
            added += 1
        else:
            changed = False
            for f in ROW_NUM:
                if r[f] > (cur.get(f) or 0):
                    cur[f] = r[f]
                    changed = True
            if changed:
                updated += 1
    return added, updated


def _read_import_file(path):
    """Read a CSV or JSON export; return a list of row dicts."""
    ext = os.path.splitext(path)[1].lower()
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        if ext == ".json":
            d = json.load(fh)
            if isinstance(d, dict):
                d = d.get("rows") or []
            return d if isinstance(d, list) else []
        import csv

        return list(csv.DictReader(fh))


def load_imports(log=print):
    """Load all previously imported CSV/JSON sources from data/imports/."""
    rows = []
    if not os.path.isdir(IMPORT_DIR):
        return rows
    for name in sorted(os.listdir(IMPORT_DIR)):
        p = os.path.join(IMPORT_DIR, name)
        if not os.path.isfile(p) or not name.lower().endswith((".csv", ".json")):
            continue
        source = os.path.splitext(name)[0]
        try:
            data = _read_import_file(p)
            added, updated = _merge_rows(rows, data, source)
            log(f"Import {name}: +{added} new, ~{updated} updated")
        except Exception as e:  # noqa: BLE001
            log(f"Import {name}: failed ({e})")
    return rows


def add_import(src_path, source=None, log=print):
    """Copy an external CSV/JSON into data/imports/ and merge it."""
    os.makedirs(IMPORT_DIR, exist_ok=True)
    src_path = os.path.abspath(src_path)
    base = os.path.basename(src_path)
    if not source:
        source = os.path.splitext(base)[0]
    source = re.sub(r"[^\w\u4e00-\u9fff.-]+", "_", source).strip("_") or "imported"
    dst = os.path.join(IMPORT_DIR, source + os.path.splitext(base)[1].lower())
    data = _read_import_file(src_path)
    if not data:
        raise ValueError("file has no rows")
    import shutil

    shutil.copyfile(src_path, dst)
    log(f"Import saved: {dst}  ({len(data)} rows, source={source})")
    return dst, source, len(data)


# --------------------------------------------------------------------------- #
# assemble
# --------------------------------------------------------------------------- #
def build(verbose=True):
    t0 = time.time()
    log = print if verbose else (lambda *a, **k: None)
    os.makedirs(DATA_DIR, exist_ok=True)

    dsh = collect_dsh(log)
    agy = collect_agy(log)
    cdx = collect_codex(log)
    wal = collect_wallet(log)
    rate = collect_agy_rate(log) or 6.72
    trae = collect_trae_standalone(log)
    claude = collect_claude_code(log)
    gemini_cli = collect_gemini_cli(log)
    opencode = collect_opencode(log)
    task_sources = collect_vscode_tasks(log) or []
    cont = collect_continue(log)
    wb_credits = collect_workbuddy_credits(log)

    # ---- DSH cost attribution -------------------------------------------------
    # The DSH wallet records CNY cost per (day, model) but no project/provider.
    # Distribute the wallet's per-model cost over the DSH rows of that model in
    # proportion to their token counts.  This keeps the model total exactly equal
    # to the wallet ledger while giving a reasonable per-project/per-day split.
    # (A per-(day,model) split was tried first, but the wallet's billing day can
    # differ from the session's creation day, which over-allocated the cost.)
    wbm = (wal or {}).get("by_model", {})

    rows = []   # date, tool, workspace, model, provider, calls, total, input, output, cache, costCNY, costUSD

    dsh_rows = []
    if dsh:
        for (day, ws, model, provider), c in dsh["cells"].items():
            r = {
                "date": day, "tool": "DSH", "workspace": ws, "model": model,
                "provider": provider or "unknown",
                "calls": c[0], "total": c[1], "input": c[2], "output": c[3],
                "cache": c[4], "costCNY": 0.0, "costUSD": 0.0,
            }
            dsh_rows.append(r)

    # group DSH rows by model to spread the wallet cost
    groups = defaultdict(list)
    for r in dsh_rows:
        groups[r["model"]].append(r)
    for model, rs in groups.items():
        w = wbm.get(model)
        if not w:
            continue
        wcost = w[2]
        wtok = w[1]
        if wcost <= 0:
            continue
        row_tok = sum(r["total"] for r in rs)
        if row_tok > 0:
            for r in rs:
                r["costCNY"] = round(wcost * (r["total"] / row_tok), 6)
        else:
            share = wcost / len(rs)
            for r in rs:
                r["costCNY"] = round(share, 6)
    rows.extend(dsh_rows)

    if agy:
        for (day, ws, model), c in agy["cells"].items():
            usd = round(c[5], 6)
            rows.append({
                "date": day, "tool": "Antigravity", "workspace": ws, "model": model,
                "provider": "antigravity",
                "calls": c[0], "total": c[1], "input": c[2], "output": c[3],
                "cache": c[4], "costUSD": usd, "costCNY": round(usd * rate, 6),
            })
    if cdx:
        for (day, ws, model), c in cdx["cells"].items():
            usd = round(c[5], 6)
            rows.append({
                "date": day, "tool": "Codex", "workspace": ws, "model": model,
                "provider": "codex",
                "calls": c[0], "total": c[1], "input": c[2], "output": c[3],
                "cache": c[4], "costUSD": usd, "costCNY": round(usd * rate, 6),
                # Codex uses a ChatGPT plan: this is an API-equivalent estimate
                "costEst": usd > 0,
            })
    if trae:
        for (day, ws, model, provider), c in trae["cells"].items():
            rows.append({
                "date": day, "tool": "Trae CN", "workspace": ws, "model": model,
                "provider": provider,
                "calls": c[0], "total": c[1], "input": c[2], "output": c[3],
                "cache": c[4], "costCNY": 0.0, "costUSD": 0.0,
            })

    # Additional scanners share a seven-field cell layout:
    # calls, total, input, output, cache, costUSD, credits
    extra_sources = [
        ("Claude Code", claude),
        ("Gemini CLI", gemini_cli),
        ("OpenCode", opencode),
        ("Continue", cont),
    ] + [(s["tool"], s) for s in task_sources]
    for tool, src in extra_sources:
        if not src:
            continue
        for (day, ws, model, provider), c in src["cells"].items():
            usd = round(c[5], 6)
            credits = round(c[6], 6) if c[6] else 0.0
            r = {
                "date": day, "tool": tool, "workspace": ws, "model": model,
                "provider": provider or tool.lower(), "calls": c[0],
                "total": c[1], "input": c[2], "output": c[3], "cache": c[4],
                "costUSD": usd, "costCNY": round(usd * rate, 6),
            }
            if credits:
                r["credits"] = credits
            if usd > 0:
                r["costEst"] = True
            rows.append(r)

    if wb_credits:
        for (day, ws, model, provider), c in wb_credits["cells"].items():
            rows.append({
                "date": day, "tool": "WorkBuddy", "workspace": ws,
                "model": model, "provider": provider,
                "calls": c[0], "total": 0, "input": 0, "output": 0, "cache": 0,
                "costUSD": 0.0, "costCNY": 0.0, "credits": round(c[6], 6),
            })

    rows.sort(key=lambda r: (r["date"], r["tool"], r["workspace"], -r["total"]))

    # tag local rows and merge imported sources (other machines)
    for r in rows:
        r["source"] = "local"
    imported = load_imports(log)
    rows.extend(imported)

    # Imported rows (and any local row without a real ledger price) carry no
    # cost: fill an estimated CNY cost and flag it (costEst=True).
    fill_estimated_costs(rows, wal, rate, log)

    # Aggregated summaries for the UI (kept in the JSON so the page opens instantly)
    def agg(keyfn):
        out = defaultdict(lambda: [0, 0, 0, 0, 0, 0.0, 0.0, 0, 0, 0.0])
        for r in rows:
            k = keyfn(r)
            if isinstance(k, list):
                k = tuple(k)
            a = out[k]
            a[0] += r["calls"]
            a[1] += r["total"]
            a[2] += r["input"]
            a[3] += r["output"]
            a[4] += r["cache"]
            a[5] += r["costCNY"]
            a[6] += r["costUSD"]
            a[7] += 1
            if r.get("costEst"):
                a[8] += 1
            a[9] += r.get("credits", 0) or 0
        return [
            {"key": list(k) if isinstance(k, tuple) else k,
             "calls": v[0], "total": v[1], "input": v[2], "output": v[3],
             "cache": v[4], "costCNY": round(v[5], 4), "costUSD": round(v[6], 4),
             "credits": round(v[9], 4), "costEst": bool(v[8])}
            for k, v in sorted(out.items(), key=lambda kv: -kv[1][1])
        ]

    # Source-specific counters are informative only; never fail a build if a
    # tool changes its on-disk schema.
    src_stats = {
        "DSH": dsh and {"sessions": dsh["sessions"], "unique": dsh["unique"]},
        "Antigravity": agy and {"calls": agy["calls"]},
        "Codex": cdx and {"files": cdx["files"], "archived": cdx["archived"], "records": cdx["records"]},
        "TraeCN": trae and {"calls": trae["calls"]},
        "ClaudeCode": claude and {"files": claude["files"], "calls": claude["calls"]},
        "GeminiCLI": gemini_cli and {"sessions": gemini_cli["sessions"], "calls": gemini_cli["calls"]},
        "OpenCode": opencode and {
            "calls": opencode["calls"], "sqlite": opencode["sqlite"], "json": opencode["json"],
        },
        "Continue": cont and {"sessions": cont["sessions"], "calls": cont["calls"]},
        "WorkBuddyCredits": wb_credits and {
            "rows": wb_credits["rows"], "credits": round(wb_credits["credits"], 4),
        },
    }
    for s in task_sources:
        src_stats[s["tool"].replace(" ", "")] = {
            "tasks": s["tasks"], "calls": s["calls"],
        }

    payload = {
        "generatedAt": _dt.datetime.now(TZ).isoformat(timespec="seconds"),
        "timezone": "Asia/Shanghai (UTC+8)",
        "usdToCny": rate,
        "hasEstimatedCost": any(r.get("costEst") for r in rows),
        "hasCredits": any((r.get("credits") or 0) > 0 for r in rows),
        "rows": rows,
        "summary": {
            "byDate": agg(lambda r: r["date"]),
            "byTool": agg(lambda r: r["tool"]),
            "byWorkspace": agg(lambda r: r["workspace"]),
            "byModel": agg(lambda r: [r["tool"], r["model"]]),
            "byToolWorkspace": agg(lambda r: [r["tool"], r["workspace"]]),
            "byProvider": agg(lambda r: r["provider"]),
            "bySource": agg(lambda r: r.get("source", "local")),
        },
        "wallet": (
            {
                "events": wal["events"],
                "balance": wal["balance"],
                "date": wal["date"],
                "currency": "CNY",
                "byDay": [
                    {"day": k, "calls": v[0], "tokens": v[1], "cost": round(v[2], 6)}
                    for k, v in sorted(wal["by_day"].items())
                ],
                "byModel": [
                    {"model": k, "calls": v[0], "tokens": v[1], "cost": round(v[2], 6)}
                    for k, v in sorted(wal["by_model"].items(), key=lambda kv: -kv[1][1])
                ],
            }
            if wal else None
        ),
        "sources": src_stats,
    }

    with open(OUT_FILE, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))

    if verbose:
        tot = sum(r["total"] for r in rows)
        cny = sum(r["costCNY"] for r in rows)
        credits = sum(r.get("credits", 0) or 0 for r in rows)
        print(f"\nTOTAL tokens: {tot:,}")
        print(f"TOTAL cost: CNY {cny:,.2f}  (USD->CNY rate {rate})")
        if credits:
            print(f"TOTAL credits: {credits:,.2f}")
        print(f"rows: {len(rows):,}  -> {OUT_FILE}  ({os.path.getsize(OUT_FILE)/1024:.0f} KB)")
        print(f"done in {time.time()-t0:.1f}s")
    return payload


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Collect local AI token usage into data/token-data.json")
    ap.add_argument("-q", "--quiet", action="store_true")
    ap.add_argument("--import", dest="import_file", metavar="FILE",
                    help="import a CSV/JSON export from another machine, then rebuild")
    ap.add_argument("--source", metavar="NAME",
                    help="source name for --import (default: file name)")
    ap.add_argument("--list-imports", action="store_true", help="list imported sources")
    args = ap.parse_args()

    if args.list_imports:
        if os.path.isdir(IMPORT_DIR):
            for name in sorted(os.listdir(IMPORT_DIR)):
                p = os.path.join(IMPORT_DIR, name)
                if os.path.isfile(p):
                    print(f"{os.path.splitext(name)[0]:<30} {os.path.getsize(p):>10,} bytes")
        else:
            print("no imports")
        sys.exit(0)

    if args.import_file:
        add_import(args.import_file, source=args.source)

    build(verbose=not args.quiet)
