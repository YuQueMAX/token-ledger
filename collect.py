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

Notes
-----
* DSH usage is deduplicated by (turn, step, message content, usage) because
  seeded/replayed sessions contain byte-identical copies of earlier turns.
* Token convention used everywhere: totalTokens = inputTokens + outputTokens + cacheReadTokens
  (i.e. cached reads count as tokens).  This matches the per-tool "totalTokens".
* Codex total = input_tokens + output_tokens + cached_input_tokens
  (Codex's own "total_tokens" excludes cache reads).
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
ROW_NUM = ("calls", "total", "input", "output", "cache", "costCNY", "costUSD")


def _row_key(r):
    return tuple(str(r.get(k, "")) for k in ROW_KEYS)


def _norm_row(r, source):
    out = {k: r.get(k, "") for k in ROW_KEYS}
    for k in ROW_NUM:
        try:
            out[k] = float(r.get(k) or 0)
        except Exception:
            out[k] = 0.0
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
        out = defaultdict(lambda: [0, 0, 0, 0, 0, 0.0, 0.0, 0, 0])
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
        return [
            {"key": list(k) if isinstance(k, tuple) else k,
             "calls": v[0], "total": v[1], "input": v[2], "output": v[3],
             "cache": v[4], "costCNY": round(v[5], 4), "costUSD": round(v[6], 4),
             "costEst": bool(v[8])}
            for k, v in sorted(out.items(), key=lambda kv: -kv[1][1])
        ]

    payload = {
        "generatedAt": _dt.datetime.now(TZ).isoformat(timespec="seconds"),
        "timezone": "Asia/Shanghai (UTC+8)",
        "usdToCny": rate,
        "hasEstimatedCost": any(r.get("costEst") for r in rows),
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
        "sources": {
            "DSH": dsh and {"sessions": dsh["sessions"], "unique": dsh["unique"]},
            "Antigravity": agy and {"calls": agy["calls"]},
            "Codex": cdx and {"files": cdx["files"], "archived": cdx["archived"], "records": cdx["records"]},
            "TraeCN": trae and {"calls": trae["calls"]},
        },
    }

    with open(OUT_FILE, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))

    if verbose:
        tot = sum(r["total"] for r in rows)
        cny = sum(r["costCNY"] for r in rows)
        print(f"\nTOTAL tokens: {tot:,}")
        print(f"TOTAL cost: CNY {cny:,.2f}  (USD->CNY rate {rate})")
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
