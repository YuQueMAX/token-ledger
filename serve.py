#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Token Ledger local server.

Usage:
    python serve.py            # http://127.0.0.1:8791
    python serve.py --port 9000
    python serve.py --open     # also open the browser

Routes:
    /                 -> index.html
    /data/token-data.json -> generated data
    /api/refresh      -> re-run collect.py and return {ok, total, generatedAt}
    /api/status       -> basic info about the data file
"""

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(BASE, "data", "token-data.json")
COLLECT = os.path.join(BASE, "collect.py")

_refresh_lock = threading.Lock()
_refreshing = False
_last_error = None


def _run_collect():
    global _refreshing, _last_error
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        p = subprocess.run(
            [sys.executable, COLLECT, "-q"],
            cwd=BASE, env=env, capture_output=True, text=True, timeout=1800,
        )
        if p.returncode != 0:
            _last_error = (p.stderr or p.stdout or "collect failed")[-2000:]
            return False
    except Exception as e:  # noqa: BLE001
        _last_error = repr(e)
        return False
    finally:
        _refreshing = False
    _last_error = None
    return True


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=BASE, **kw)

    def log_message(self, fmt, *args):
        pass

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        global _refreshing
        path = self.path.split("?")[0]
        if path == "/api/status":
            if not os.path.exists(DATA_FILE):
                self._json(200, {"ok": False, "generatedAt": None, "total": None})
                return
            try:
                with open(DATA_FILE, encoding="utf-8") as fh:
                    d = json.load(fh)
                self._json(200, {
                    "ok": True,
                    "generatedAt": d.get("generatedAt"),
                    "total": sum(r["total"] for r in d.get("rows", [])),
                    "rows": len(d.get("rows", [])),
                    "refreshing": _refreshing,
                    "error": _last_error,
                })
            except Exception as e:  # noqa: BLE001
                self._json(500, {"ok": False, "error": repr(e)})
            return

        if path == "/api/refresh":
            if not _refresh_lock.acquire(blocking=False):
                self._json(200, {"ok": False, "busy": True})
                return
            try:
                if _refreshing:
                    self._json(200, {"ok": False, "busy": True})
                    return
                _refreshing = True
                ok = _run_collect()
                if not ok:
                    self._json(500, {"ok": False, "error": _last_error})
                    return
                with open(DATA_FILE, encoding="utf-8") as fh:
                    d = json.load(fh)
                self._json(200, {
                    "ok": True,
                    "generatedAt": d.get("generatedAt"),
                    "total": sum(r["total"] for r in d.get("rows", [])),
                })
            finally:
                _refresh_lock.release()
            return

        if path == "/data/token-data.json":
            if not os.path.exists(DATA_FILE):
                self._json(404, {"error": "no data yet; run collect.py"})
                return
            self.path = "/data/token-data.json"
        return super().do_GET()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8791)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--open", action="store_true")
    args = ap.parse_args()

    if not os.path.exists(DATA_FILE):
        print("No data yet, running collect.py ...")
        _run_collect()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}/"
    print(f"Token Ledger  ->  {url}")
    print("Ctrl+C to stop")
    if args.open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
