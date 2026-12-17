// Node.js + SQLite 示例：一个极简留言板。需要 Node.js 22+（内置 node:sqlite）。
const http = require("http");
const fs = require("fs");
const path = require("path");
const { DatabaseSync } = require("node:sqlite");

const PORT = Number(process.env.PORT || 3000);
const DATA_DIR = process.env.DATA_DIR || path.join(__dirname, "data");
fs.mkdirSync(DATA_DIR, { recursive: true });
const BASE_DIR = __dirname;

const db = new DatabaseSync(path.join(DATA_DIR, "notes.db"));
db.exec(
  "CREATE TABLE IF NOT EXISTS notes (" +
    "id INTEGER PRIMARY KEY AUTOINCREMENT, " +
    "text TEXT NOT NULL, " +
    "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
);

function sendJson(res, status, obj) {
  const body = JSON.stringify(obj);
  res.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": Buffer.byteLength(body),
    "Cache-Control": "no-store",
  });
  res.end(body);
}

function readJson(req) {
  return new Promise((resolve) => {
    let raw = "";
    req.on("data", (chunk) => {
      raw += chunk;
      if (raw.length > 1024 * 1024) req.destroy();
    });
    req.on("end", () => {
      try {
        resolve(JSON.parse(raw || "{}"));
      } catch {
        resolve({});
      }
    });
    req.on("error", () => resolve({}));
  });
}

const server = http.createServer(async (req, res) => {
  const pathname = new URL(req.url, "http://localhost").pathname;

  if (req.method === "GET" && pathname === "/api/notes") {
    const notes = db.prepare("SELECT id, text, created_at FROM notes ORDER BY id DESC").all();
    sendJson(res, 200, { ok: true, notes });
    return;
  }

  if (req.method === "GET" && (pathname === "/" || pathname === "/index.html")) {
    try {
      const body = fs.readFileSync(path.join(BASE_DIR, "index.html"));
      res.writeHead(200, {
        "Content-Type": "text/html; charset=utf-8",
        "Content-Length": body.length,
        "Cache-Control": "no-store",
      });
      res.end(body);
    } catch {
      sendJson(res, 404, { ok: false, error: "index.html not found" });
    }
    return;
  }

  if (req.method === "POST" && pathname === "/api/notes") {
    const data = await readJson(req);
    const text = String(data.text || "").trim();
    if (!text) {
      sendJson(res, 400, { ok: false, error: "请输入内容" });
      return;
    }
    if (text.length > 500) {
      sendJson(res, 400, { ok: false, error: "内容太长了（最多 500 字）" });
      return;
    }
    const info = db.prepare("INSERT INTO notes(text) VALUES (?)").run(text);
    const note = db.prepare("SELECT id, text, created_at FROM notes WHERE id = ?").get(Number(info.lastInsertRowid));
    sendJson(res, 201, { ok: true, note });
    return;
  }

  if (req.method === "POST" && pathname === "/api/notes/delete") {
    const data = await readJson(req);
    const id = Number(data.id);
    if (!Number.isInteger(id)) {
      sendJson(res, 400, { ok: false, error: "缺少 id" });
      return;
    }
    db.prepare("DELETE FROM notes WHERE id = ?").run(id);
    sendJson(res, 200, { ok: true });
    return;
  }

  sendJson(res, 404, { ok: false, error: "not found" });
});

server.listen(PORT, "0.0.0.0", () => {
  console.log(`listening on 0.0.0.0:${PORT}, data dir: ${DATA_DIR}`);
});
