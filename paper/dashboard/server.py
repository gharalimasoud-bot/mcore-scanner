"""Loopback HTTP server for the read-only M-CORE comparison dashboard."""
import argparse
import gzip
import hashlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Event, Thread
from urllib.parse import parse_qs, urlsplit

from reader import PATHS, Reader

STATIC = Path(__file__).with_name("static")
PAGE = 20


def encode(data):
    return json.dumps(data, separators=(",", ":"), allow_nan=False).encode()


class Cache:
    def __init__(self, source):
        self.source = source
        self.stop = Event()
        self.current = None

    def refresh(self):
        while not self.stop.is_set():
            try:
                view = self.source.snapshot()
                summaries = {v: {k: value for k, value in item.items() if k != "history"}
                             for v, item in view["variants"].items()}
                body = encode({**view, "variants": summaries})
                self.current = (view, body, gzip.compress(body, compresslevel=3))
            except Exception as error:
                print(f"Dashboard sample failed: {error}", flush=True)
            self.stop.wait(6)


class HTTP(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urlsplit(self.path)
        path = url.path.removeprefix("/comparison")
        fixed = {"/": ("index.html", "text/html; charset=utf-8"),
                 "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
                 "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8")}
        if path in fixed:
            name, mime = fixed[path]
            return self.reply(self.server.files[name], mime)
        if path not in ("/api/state", "/api/history"):
            return self.send_error(HTTPStatus.NOT_FOUND)
        packet = self.server.cache.current
        if packet is None:
            return self.reply(b'{"error":"Waiting for first sample"}', "application/json", 503)
        view, plain, compressed = packet
        can_gzip = "gzip" in self.headers.get("Accept-Encoding", "")
        if path == "/api/state":
            return self.reply(compressed if can_gzip else plain, "application/json", encoded=can_gzip)
        parameters = parse_qs(url.query)
        source = parameters.get("variant", [""])[0]
        try:
            page = int(parameters.get("page", ["1"])[0])
            if not 1 <= page <= 1_000_000 or source not in (*PATHS, "all"):
                raise ValueError
        except ValueError:
            return self.send_error(HTTPStatus.BAD_REQUEST)
        variants = PATHS if source == "all" else (source,)
        items = []
        available = []
        for v in variants:
            account = view["variants"][v]
            if "history" in account:
                available.append(v)
                items.extend({**t, "variant": v} for t in account["history"])
        items.sort(key=lambda t: (t["closed_at_ms"] or 0, t["id"]), reverse=True)
        body = encode({"rows": items[(page - 1) * PAGE:page * PAGE], "total": len(items),
                       "page": page, "page_size": PAGE, "available": available})
        return self.reply(gzip.compress(body, compresslevel=3) if can_gzip else body,
                          "application/json", encoded=can_gzip)

    def reply(self, body, mime, status=200, *, encoded=False):
        etag = '"' + hashlib.sha256(body).hexdigest()[:20] + '"'
        if status == 200 and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("ETag", etag)
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        if encoded:
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        try:
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--port", type=int, default=8013)
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), HTTP) as server:
        server.cache = Cache(Reader(args.root))
        server.files = {path.name: path.read_bytes() for path in STATIC.iterdir() if path.is_file()}
        Thread(target=server.cache.refresh, daemon=True).start()
        try:
            server.serve_forever()
        finally:
            server.cache.stop.set()
