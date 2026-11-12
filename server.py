"""Universal Log Monitor - local engine.

Indexes every *.log / *.txt file under the configured roots (default C:\\), skipping the excluded
paths, and serves a browser dashboard on http://127.0.0.1:<port>.  Python standard library only,
works fully offline, binds to localhost only and never uploads anything.

    python server.py                 (or double-click start.bat)
    python server.py --port 9000 --no-browser
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(HERE, "web")
CONFIG_PATH = os.path.join(HERE, "logmonitor.config.json")
# Kept outside the (OneDrive-synced) project folder so the list of local log paths never syncs to the cloud.
_CACHE_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "UniversalLogMonitor")
os.makedirs(_CACHE_DIR, exist_ok=True)
CACHE_PATH = os.path.join(_CACHE_DIR, "index_cache.json")

DEFAULT_CONFIG = {
    "roots": ["C:\\"],
    "exclude_paths": [
        "C:\\ProgramData",
        "C:\\inetpub",
        "C:\\Intel",
        "C:\\OneDriveTemp",
        "C:\\Program Files",
        "C:\\Program Files (x86)",
    ],
    # Folder names skipped anywhere (system folders that are never readable anyway).
    "exclude_dir_names": ["$Recycle.Bin", "System Volume Information", "$WinREAgent", "Config.Msi"],
    "extensions": [".log", ".txt"],
    "skip_cloud_only_files": True,   # never force OneDrive to download online-only files
    "follow_junctions": False,       # junctions/symlinks can loop (e.g. 'Documents and Settings')
    "max_read_mb": 300,              # larger files are read from the end (tail)
    "search_max_file_mb": 300,
    "search_max_results": 3000,
    "search_timeout_sec": 120,
    "port": 8765,
}

_CLOUD = 0x1000 | 0x40000 | 0x400000   # OFFLINE | RECALL_ON_OPEN | RECALL_ON_DATA_ACCESS


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if os.path.isfile(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8-sig") as f:
                cfg.update(json.load(f))
        except (OSError, ValueError) as e:
            print(f"[config] ignored ({e})")
    return cfg


def _norm(p: str) -> str:
    return os.path.normcase(os.path.normpath(p)).rstrip("\\/")


# ============================================================================
# Indexer
# ============================================================================

class Indexer:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.files: dict[str, list] = {}       # norm path -> [path, size, mtime]
        self.state = {"running": False, "started": None, "finished": None, "dirs": 0, "found": 0,
                      "denied": 0, "cloud_only": 0, "current": "", "from_cache": False}
        self._thread = None
        self._load_cache()

    # ---------------------------------------------------------------- filters
    def excluded(self, path: str) -> bool:
        n = _norm(path)
        for ex in self.cfg["exclude_paths"]:
            e = _norm(ex)
            if n == e or n.startswith(e + os.sep):
                return True
        return False

    def allowed_file(self, path: str) -> bool:
        if not path.lower().endswith(tuple(e.lower() for e in self.cfg["extensions"])):
            return False
        if self.excluded(path):
            return False
        n = _norm(path)
        return any(n == _norm(r) or n.startswith(_norm(r) + os.sep) for r in self.cfg["roots"])

    # ---------------------------------------------------------------- cache
    def _load_cache(self):
        if not os.path.isfile(CACHE_PATH):
            return
        try:
            with open(CACHE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            files = {_norm(r[0]): r for r in data.get("files", []) if self.allowed_file(r[0])}
            self.files = files
            self.state.update(data.get("state", {}))
            self.state.update({"running": False, "from_cache": True, "found": len(files)})
        except (OSError, ValueError):
            pass

    def _save_cache(self):
        try:
            with self.lock:
                data = {"files": list(self.files.values()), "state": {k: v for k, v in self.state.items() if k != "running"}}
            tmp = CACHE_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, CACHE_PATH)
        except OSError:
            pass

    # ---------------------------------------------------------------- scan
    def start(self):
        if self._thread and self._thread.is_alive():
            return False
        self._thread = threading.Thread(target=self._scan, daemon=True)
        self._thread.start()
        return True

    def _scan(self):
        exts = tuple(e.lower() for e in self.cfg["extensions"])
        skip_names = {n.lower() for n in self.cfg["exclude_dir_names"]}
        follow = self.cfg["follow_junctions"]
        skip_cloud = self.cfg["skip_cloud_only_files"]
        found: dict[str, list] = {}
        st = {"running": True, "started": time.time(), "finished": None, "dirs": 0, "found": 0,
              "denied": 0, "cloud_only": 0, "current": "", "from_cache": False}
        with self.lock:
            self.state = st
        stack = [r for r in self.cfg["roots"] if os.path.isdir(r)]
        last_publish = time.time()
        while stack:
            d = stack.pop()
            if self.excluded(d):
                continue
            st["dirs"] += 1
            st["current"] = d
            try:
                it = os.scandir(d)
            except OSError:
                st["denied"] += 1
                continue
            with it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if e.name.lower() in skip_names:
                                continue
                            if not follow and (e.is_symlink() or (hasattr(e, "is_junction") and e.is_junction())):
                                continue
                            stack.append(e.path)
                        elif e.name.lower().endswith(exts):
                            s = e.stat(follow_symlinks=False)
                            if skip_cloud and getattr(s, "st_file_attributes", 0) & _CLOUD:
                                st["cloud_only"] += 1
                                continue
                            found[_norm(e.path)] = [e.path, s.st_size, int(s.st_mtime)]
                            st["found"] = len(found)
                    except OSError:
                        st["denied"] += 1
            if time.time() - last_publish > 2:           # publish partial results while scanning
                with self.lock:
                    self.files.update(found)              # cached entries stay visible until the scan ends
                last_publish = time.time()
        with self.lock:
            self.files = found
            st.update({"running": False, "finished": time.time(), "current": "", "found": len(found)})
        self._save_cache()

    def snapshot(self):
        with self.lock:
            return list(self.files.values()), dict(self.state)

    def known(self, path: str) -> bool:
        with self.lock:
            return _norm(path) in self.files


# ============================================================================
# File reading helpers
# ============================================================================

def decode(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", "replace")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "replace")
    sample = data[:4000]
    if sample and sample.count(b"\x00") > len(sample) // 4:      # UTF-16 without BOM
        return data.decode("utf-16-le" if sample[1:2] == b"\x00" else "utf-16-be", "replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return data.decode("cp1256")
        except UnicodeDecodeError:
            return data.decode("latin-1")


def read_file(path: str, tail_mb: float | None, max_mb: float) -> tuple[str, dict]:
    size = os.path.getsize(path)
    limit = int((tail_mb if tail_mb else max_mb) * 1024 * 1024)
    truncated = size > limit
    with open(path, "rb") as f:
        if truncated:
            f.seek(size - limit)
            data = f.read(limit)
            nl = data.find(b"\n")                    # start at a full line
            if 0 <= nl < 4096:
                data = data[nl + 1:]
        else:
            data = f.read()
    return decode(data), {"size": size, "truncated": truncated, "read": len(data)}


# ============================================================================
# HTTP API
# ============================================================================

STATIC = {"/": "index.html", "/index.html": "index.html", "/app.js": "app.js", "/styles.css": "styles.css",
          "/extra.css": "extra.css", "/parser.js": "parser.js"}
MIME = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8", ".css": "text/css; charset=utf-8"}


def make_handler(indexer: Indexer, cfg: dict):
    port = cfg["port"]
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}", "127.0.0.1", "localhost"}

    class H(BaseHTTPRequestHandler):
        server_version = "UniversalLogMonitor/1.0"

        def log_message(self, fmt, *args):   # keep console quiet
            pass

        # -------------------------------------------------- helpers
        def _guard(self) -> bool:
            host = (self.headers.get("Host") or "").lower()
            if host not in allowed_hosts:               # blocks DNS-rebinding from web pages
                self._send(403, b"forbidden", "text/plain")
                return False
            return True

        def _send(self, code, body: bytes, ctype="application/json; charset=utf-8", extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

        def _path_ok(self, p: str) -> bool:
            return bool(p) and indexer.allowed_file(p) and (indexer.known(p) or os.path.isfile(p))

        # -------------------------------------------------- GET
        def do_GET(self):
            if not self._guard():
                return
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            if u.path in STATIC:
                fp = os.path.join(WEB, STATIC[u.path])
                with open(fp, "rb") as f:
                    self._send(200, f.read(), MIME[os.path.splitext(fp)[1]])
                return
            if u.path == "/api/status":
                files, st = indexer.snapshot()
                self._json({"state": st, "count": len(files), "roots": cfg["roots"], "exclude": cfg["exclude_paths"],
                            "extensions": cfg["extensions"], "max_read_mb": cfg["max_read_mb"]})
                return
            if u.path == "/api/files":
                files, st = indexer.snapshot()
                self._json({"files": files, "state": st})
                return
            if u.path == "/api/read":
                p = q.get("path", [""])[0]
                if not self._path_ok(p):
                    self._json({"error": "path not allowed"}, 403)
                    return
                tail = q.get("tail_mb", [""])[0]
                try:
                    text, meta = read_file(p, float(tail) if tail else None, cfg["max_read_mb"])
                except OSError as e:
                    self._json({"error": str(e)}, 500)
                    return
                self._send(200, text.encode("utf-8"), "text/plain; charset=utf-8",
                           {"X-File-Size": str(meta["size"]), "X-Truncated": "1" if meta["truncated"] else "0"})
                return
            if u.path == "/api/context":
                p = q.get("path", [""])[0]
                if not self._path_ok(p):
                    self._json({"error": "path not allowed"}, 403)
                    return
                line = int(q.get("line", ["1"])[0])
                n = min(200, int(q.get("n", ["15"])[0]))
                try:
                    text, _ = read_file(p, None, cfg["search_max_file_mb"])
                except OSError as e:
                    self._json({"error": str(e)}, 500)
                    return
                lines = text.split("\n")
                a, b = max(0, line - 1 - n), min(len(lines), line + n)
                self._json({"start": a + 1, "lines": [l.rstrip("\r")[:2000] for l in lines[a:b]]})
                return
            self._send(404, b"not found", "text/plain")

        # -------------------------------------------------- POST
        def do_POST(self):
            if not self._guard():
                return
            u = urllib.parse.urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}") if length else {}
            if u.path == "/api/rescan":
                self._json({"started": indexer.start()})
                return
            if u.path == "/api/search":
                self._json(search(indexer, cfg, body))
                return
            self._send(404, b"not found", "text/plain")

    return H


def search(indexer: Indexer, cfg: dict, body: dict) -> dict:
    query = body.get("q") or ""
    if not query:
        return {"error": "empty query", "results": []}
    flags = 0 if body.get("case") else re.IGNORECASE
    try:
        rx = re.compile(query if body.get("regex") else re.escape(query), flags)
    except re.error as e:
        return {"error": f"invalid regex: {e}", "results": []}
    files, _ = indexer.snapshot()
    wanted = body.get("paths")
    if wanted:
        wn = {_norm(p) for p in wanted}
        files = [f for f in files if _norm(f[0]) in wn]
    files.sort(key=lambda f: -f[2])                    # newest first
    max_results = min(int(body.get("max") or cfg["search_max_results"]), 20000)
    max_bytes = cfg["search_max_file_mb"] * 1024 * 1024
    deadline = time.time() + cfg["search_timeout_sec"]
    results, scanned, skipped, errors = [], 0, 0, 0
    timed_out = False
    for path, size, mtime in files:
        if time.time() > deadline:
            timed_out = True
            break
        if size > max_bytes:
            skipped += 1
            continue
        try:
            with open(path, "rb") as f:
                text = decode(f.read())
        except OSError:
            errors += 1
            continue
        scanned += 1
        last_pos, line_no, per_file, last_line = 0, 1, 0, -1
        for m in rx.finditer(text):
            line_no += text.count("\n", last_pos, m.start())
            last_pos = m.start()
            if line_no == last_line:                  # report each line once
                continue
            last_line = line_no
            ls = text.rfind("\n", 0, m.start()) + 1
            le = text.find("\n", m.end())
            le = len(text) if le < 0 else le
            results.append([path, line_no, text[ls:le].rstrip("\r")[:600]])
            per_file += 1
            if per_file >= 500 or len(results) >= max_results:
                break
        if len(results) >= max_results:
            break
    return {"results": results, "scanned": scanned, "skipped_large": skipped, "errors": errors,
            "timed_out": timed_out, "truncated": len(results) >= max_results, "total_files": len(files)}


def main():
    ap = argparse.ArgumentParser(description="Universal Log Monitor (offline)")
    ap.add_argument("--port", type=int)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--no-scan", action="store_true", help="use the cached index only")
    a = ap.parse_args()
    cfg = load_config()
    if a.port:
        cfg["port"] = a.port
    idx = Indexer(cfg)
    if not a.no_scan:
        idx.start()
    srv = ThreadingHTTPServer(("127.0.0.1", cfg["port"]), make_handler(idx, cfg))
    url = f"http://127.0.0.1:{cfg['port']}/"
    print("Universal Log Monitor")
    print(f"  Roots   : {', '.join(cfg['roots'])}")
    print(f"  Exclude : {', '.join(cfg['exclude_paths'])}")
    print(f"  Open    : {url}   (Ctrl+C to stop)")
    if not a.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        srv.server_close()


if __name__ == "__main__":
    sys.exit(main())
