#!/usr/bin/env python3
"""Python + SQLite 示例：一个极简留言板。只依赖标准库。"""
import json
import os
import sqlite3
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8000"))
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "notes.db")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


@contextmanager
def database():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS notes ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "text TEXT NOT NULL, "
        "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


class Handler(BaseHTTPRequestHandler):
    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 1024 * 1024:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/notes":
            with database() as conn:
                rows = conn.execute("SELECT id, text, created_at FROM notes ORDER BY id DESC").fetchall()
            self.send_json({"ok": True, "notes": [dict(row) for row in rows]})
            return
        if path in ("/", "/index.html"):
            try:
                with open(os.path.join(BASE_DIR, "index.html"), "rb") as fh:
                    body = fh.read()
            except OSError:
                self.send_json({"ok": False, "error": "index.html not found"}, 404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_json({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        data = self.read_json()
        if path == "/api/notes":
            text = str(data.get("text") or "").strip()
            if not text:
                self.send_json({"ok": False, "error": "请输入内容"}, 400)
                return
            if len(text) > 500:
                self.send_json({"ok": False, "error": "内容太长了（最多 500 字）"}, 400)
                return
            with database() as conn:
                cursor = conn.execute("INSERT INTO notes(text) VALUES (?)", (text,))
                row = conn.execute(
                    "SELECT id, text, created_at FROM notes WHERE id=?", (cursor.lastrowid,)
                ).fetchone()
            self.send_json({"ok": True, "note": dict(row)}, 201)
            return
        if path == "/api/notes/delete":
            try:
                note_id = int(data.get("id"))
            except Exception:
                self.send_json({"ok": False, "error": "缺少 id"}, 400)
                return
            with database() as conn:
                conn.execute("DELETE FROM notes WHERE id=?", (note_id,))
            self.send_json({"ok": True})
            return
        self.send_json({"ok": False, "error": "not found"}, 404)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    print(f"listening on 0.0.0.0:{PORT}, data dir: {DATA_DIR}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
