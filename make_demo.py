#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generate a synthetic demo dataset at data/token-data.json.

Useful for previewing the dashboard without any real logs on the machine.
"""

import datetime as _dt
import json
import os
import random

TZ = _dt.timezone(_dt.timedelta(hours=8))
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "token-data.json")

TOOLS = [
    ("DSH", "demo-fast", 0.40),
    ("DSH", "demo-pro", 0.20),
    ("DSH", "demo-free", 0.16),
    ("Antigravity", "gemini-demo", 0.14),
    ("Codex", "gpt-demo", 0.10),
]
WORKSPACES = ["project-alpha", "project-beta", "project-gamma", "playground"]
RATE = 7.2


def main():
    random.seed(20260101)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    rows = []
    today = _dt.datetime.now(TZ).date()
    for i in range(30):
        day = (today - _dt.timedelta(days=29 - i)).isoformat()
        wave = 0.55 + 0.45 * __import__("math").sin(i / 4.2) + 0.2 * __import__("math").sin(i / 1.7)
        for mi, (tool, model, weight) in enumerate(TOOLS):
            total = int(20_000_000 * weight * max(0.15, wave) * (0.8 + 0.4 * random.random()))
            inp = int(total * 0.06)
            out = int(total * 0.02)
            rows.append({
                "date": day,
                "tool": tool,
                "workspace": WORKSPACES[(i + mi) % len(WORKSPACES)],
                "model": model,
                "provider": tool.lower(),
                "calls": int(30 + 60 * weight * (0.6 + 0.8 * random.random())),
                "total": total,
                "input": inp,
                "output": out,
                "cache": total - inp - out,
                "costCNY": round(total / 1e6 * 0.12, 4) if tool == "DSH" else 0.0,
                "costUSD": round(total / 1e6 * 0.25, 4) if tool == "Antigravity" else 0.0,
            })
    payload = {
        "generatedAt": _dt.datetime.now(TZ).isoformat(timespec="seconds"),
        "timezone": "Asia/Shanghai (UTC+8)",
        "usdToCny": RATE,
        "demo": True,
        "rows": rows,
        "summary": {
            "byDate": [], "byTool": [], "byWorkspace": [], "byModel": [], "byProvider": [],
        },
        "wallet": None,
    }
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
    print("demo data written:", OUT, "rows:", len(rows))


if __name__ == "__main__":
    main()
