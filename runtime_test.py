#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LAN Deploy 运行时（Node/Python + SQLite）端到端测试。需先启动 server.py。"""
import http.client
import io
import json
import os
import re
import sys
import time
import urllib.parse
import zipfile
from pathlib import Path

HOST = "127.0.0.1"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8787
ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("LAN_DEPLOY_DATA", str(ROOT / "data"))).resolve()
ADMIN_TOKEN = os.environ.get("LAN_DEPLOY_ADMIN_TOKEN") or (
    DATA_DIR / "admin_token.txt"
).read_text(encoding="utf-8").strip()
APP_PORT_MIN = int(os.environ.get("LAN_DEPLOY_APP_PORT_MIN", "20000"))
APP_PORT_MAX = int(os.environ.get("LAN_DEPLOY_APP_PORT_MAX", "20999"))
SUFFIX = str(int(time.time()))[-6:]
PASSED = 0


def check(name, cond, detail=""):
    global PASSED
    if not cond:
        print(f"FAIL  {name}  {detail}")
        raise SystemExit(1)
    PASSED += 1
    print(f"ok    {name}")


def request(host, port, method, path, body=None, headers=None, cookie=None):
    conn = http.client.HTTPConnection(host, port, timeout=320)
    hdrs = dict(headers or {})
    if cookie:
        hdrs["Cookie"] = cookie
    if isinstance(body, str):
        body = body.encode("utf-8")
    conn.request(method, path, body=body, headers=hdrs)
    res = conn.getresponse()
    data = res.read()
    result = (res.status, data, res.getheader("Set-Cookie"), res.getheader("Location"))
    conn.close()
    return result


def api(method, path, obj=None, token=None, cookie=None, expect_json=True):
    headers = {}
    body = None
    if obj is not None:
        body = json.dumps(obj).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    status, data, set_cookie, location = request(HOST, PORT, method, path, body, headers, cookie)
    parsed = None
    if expect_json:
        try:
            parsed = json.loads(data.decode("utf-8"))
        except Exception:
            parsed = None
    return status, parsed, set_cookie, location


def form(path, fields, cookie=None):
    body = urllib.parse.urlencode(fields)
    return request(HOST, PORT, "POST", path, body,
                   {"Content-Type": "application/x-www-form-urlencoded"}, cookie)


def admin_cookie():
    status, data, set_cookie, location = form("/admin/login", {"token": ADMIN_TOKEN})
    check("admin login", status == 303 and set_cookie and "ld_admin=" in set_cookie)
    return set_cookie.split(";", 1)[0]


def get_token(name):
    status, data, _, _ = api("POST", "/api/request-token", {"username": name})
    check(f"token for {name}", status == 200 and data.get("ok") and data.get("status") == "approved", str(data))
    return data["token"]


def deploy(token, files, raw=None, content_type="application/zip"):
    if raw is None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, content in files.items():
                zf.writestr(name, content)
        raw = buf.getvalue()
    status, data, _, _ = request(HOST, PORT, "POST", "/api/deploy", raw,
                                 {"Authorization": f"Bearer {token}", "Content-Type": content_type})
    return status, json.loads(data.decode("utf-8"))


def app_request(url, path="/"):
    m = re.match(r"^http://([^:/]+):(\d+)/$", url)
    if not m:
        raise AssertionError(f"unexpected url {url}")
    status, data, _, _ = request(m.group(1), int(m.group(2)), "GET", path)
    return status, data


PY_V1 = r'''
import json, os, sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8000"))
DATA_DIR = os.environ["DATA_DIR"]
DB = os.path.join(DATA_DIR, "app.db")
conn = sqlite3.connect(DB, check_same_thread=False)
conn.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
conn.commit()
VERSION = "py-v1"

class H(BaseHTTPRequestHandler):
    def send_obj(self, obj, code=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def do_GET(self):
        if self.path.startswith("/inc"):
            row = conn.execute("SELECT v FROM kv WHERE k='n'").fetchone()
            n = int(row[0]) + 1 if row else 1
            conn.execute("INSERT INTO kv(k, v) VALUES('n', ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (str(n),))
            conn.commit()
            self.send_obj({"count": n, "version": VERSION, "port": PORT})
        else:
            self.send_obj({"msg": "python app", "version": VERSION, "port": PORT, "data_dir": DATA_DIR})
    def log_message(self, *args):
        pass

ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
'''

PY_V2 = PY_V1.replace('VERSION = "py-v1"', 'VERSION = "py-v2"')

NODE_V1 = r'''
const http = require("http");
const path = require("path");
const { DatabaseSync } = require("node:sqlite");

const PORT = Number(process.env.PORT);
const DATA_DIR = process.env.DATA_DIR;
const db = new DatabaseSync(path.join(DATA_DIR, "app.db"));
db.exec("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)");
const VERSION = "node-v1";

const server = http.createServer((req, res) => {
  const send = (obj) => {
    const body = JSON.stringify(obj);
    res.writeHead(200, { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(body) });
    res.end(body);
  };
  if (req.url.startsWith("/inc")) {
    const row = db.prepare("SELECT v FROM kv WHERE k='n'").get();
    const n = row ? Number(row.v) + 1 : 1;
    db.prepare("INSERT INTO kv(k, v) VALUES('n', ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v").run(String(n));
    send({ count: n, version: VERSION, port: PORT });
  } else {
    send({ msg: "node app", version: VERSION, port: PORT, data_dir: DATA_DIR });
  }
});
server.listen(PORT, "0.0.0.0", () => console.log("listening", PORT));
'''

NODE_V2 = NODE_V1.replace('const VERSION = "node-v1";', 'const VERSION = "node-v2";')

FLASK_APP = r'''
import os
from flask import Flask, jsonify

app = Flask(__name__)

@app.get("/")
def index():
    return jsonify(version="flask-v1", port=os.environ.get("PORT"))
'''

FASTAPI_APP = r'''
import os
from fastapi import FastAPI

app = FastAPI()

@app.get("/")
def index():
    return {"version": "fastapi-v1", "port": os.environ.get("PORT")}
'''


def main():
    cookie = admin_cookie()
    status, _, _, location = form("/admin/mode", {"mode": "auto"}, cookie)
    check("set auto mode", status == 303)

    # ---------------- Python 后端 + SQLite ----------------
    py_user = f"pytest{SUFFIX}"
    py_token = get_token(py_user)
    py_files = {
        "app.py": PY_V1,
        "deploy.json": json.dumps({"runtime": "python", "start": "python app.py"}),
        "requirements.txt": "# no external deps\n",
    }
    status, data = deploy(py_token, py_files)
    check("python deploy", status == 200 and data.get("ok") and data.get("runtime") == "python", str(data))
    py_url = data.get("url", "")
    py_port = data.get("port")
    check("python port allocated", isinstance(py_port, int) and APP_PORT_MIN <= py_port <= APP_PORT_MAX, str(data))
    check("python url", py_url == f"http://{HOST}:{py_port}/", py_url)
    status, body = app_request(py_url)
    info = json.loads(body.decode())
    check("python app responds", status == 200 and info.get("version") == "py-v1" and info.get("port") == py_port, str(info))
    status, body = app_request(py_url, "/inc")
    check("python sqlite inc 1", json.loads(body.decode()).get("count") == 1)
    status, body = app_request(py_url, "/inc")
    check("python sqlite inc 2", json.loads(body.decode()).get("count") == 2)

    status, me, _, _ = api("GET", "/api/me", token=py_token)
    check("api me python", status == 200 and me.get("runtime") == "python" and me.get("port") == py_port and me.get("status") == "running", str(me))
    # 运行时用户走 /用户名/ 时应重定向到应用端口，而不是暴露源代码
    status, data, _, location = request(HOST, PORT, "GET", f"/{py_user}/")
    check("runtime redirect location", status == 302 and location == py_url, f"{status} {location}")
    status, data, _, _ = request(HOST, PORT, "GET", f"/{py_user}/app.py")
    check("runtime source not served at path", status == 302)

    # 重新部署 v2（不写 deploy.json，自动识别 python），SQLite 数据应保留
    status, data = deploy(py_token, {"app.py": PY_V2, "requirements.txt": "# no external deps\n"})
    check("python redeploy", status == 200 and data.get("ok") and data.get("runtime") == "python", str(data))
    check("python port reused", data.get("port") == py_port, f"{data.get('port')} vs {py_port}")
    status, body = app_request(py_url)
    check("python v2 served", json.loads(body.decode()).get("version") == "py-v2")
    status, body = app_request(py_url, "/inc")
    check("python sqlite persisted", json.loads(body.decode()).get("count") == 3)
    status, logs, _, _ = api("GET", "/api/logs?lines=50", token=py_token)
    check("api logs", status == 200 and "启动 python" in logs.get("logs", ""), str(logs)[:200])

    # 启动失败应回滚旧版本
    status, bad = deploy(py_token, {
        "deploy.json": json.dumps({"runtime": "python", "start": "python missing_entry.py"}),
    })
    check("bad python deploy fails", status == 500 and bad.get("ok") is False and "启动失败" in bad.get("error", ""), str(bad)[:300])
    time.sleep(0.5)
    status, body = app_request(py_url)
    check("python old version restored", status == 200 and json.loads(body.decode()).get("version") == "py-v2", body[:200])

    # ---------------- Flask：依赖安装（uv/pip）+ 自动识别 ----------------
    flask_user = f"flasktest{SUFFIX}"
    flask_token = get_token(flask_user)
    flask_files = {
        "app.py": FLASK_APP,
        "requirements.txt": "flask\n",
        "deploy.json": json.dumps({"runtime": "python", "install": "pip install -r requirements.txt"}),
    }
    status, data = deploy(flask_token, flask_files)
    check("flask deploy with deps", status == 200 and data.get("ok") and data.get("runtime") == "python", str(data)[:500])
    flask_url = data.get("url", "")
    status, body = app_request(flask_url)
    info = json.loads(body.decode())
    check("flask auto-detected and running", status == 200 and info.get("version") == "flask-v1", str(info))

    # ---------------- FastAPI：依赖安装 + uvicorn 自动识别 ----------------
    fastapi_user = f"fastapitest{SUFFIX}"
    fastapi_token = get_token(fastapi_user)
    fastapi_files = {
        "app.py": FASTAPI_APP,
        "requirements.txt": "fastapi\nuvicorn\n",
    }
    status, data = deploy(fastapi_token, fastapi_files)
    check("fastapi deploy with deps", status == 200 and data.get("ok") and data.get("runtime") == "python", str(data)[:500])
    fastapi_url = data.get("url", "")
    status, body = app_request(fastapi_url)
    info = json.loads(body.decode())
    check("fastapi auto-detected and running", status == 200 and info.get("version") == "fastapi-v1", str(info))

    # ---------------- Node 后端 + SQLite ----------------
    node_user = f"nodetest{SUFFIX}"
    node_token = get_token(node_user)
    pkg = {
        "name": "node-test-app",
        "version": "1.0.0",
        "private": True,
        "scripts": {"start": "node server.js"},
        "dependencies": {},
    }
    node_files = {
        "server.js": NODE_V1,
        "package.json": json.dumps(pkg),
    }
    status, data = deploy(node_token, node_files)
    check("node deploy", status == 200 and data.get("ok") and data.get("runtime") == "node", str(data)[:500])
    node_url = data.get("url", "")
    node_port = data.get("port")
    check("node port allocated", isinstance(node_port, int) and APP_PORT_MIN <= node_port <= APP_PORT_MAX and node_port != py_port, f"{node_port} vs {py_port}")
    status, body = app_request(node_url)
    info = json.loads(body.decode())
    check("node app responds", status == 200 and info.get("version") == "node-v1" and info.get("port") == node_port, str(info))
    status, body = app_request(node_url, "/inc")
    check("node sqlite inc 1", json.loads(body.decode()).get("count") == 1)
    status, body = app_request(node_url, "/inc")
    check("node sqlite inc 2", json.loads(body.decode()).get("count") == 2)
    # 用户间数据隔离：py 的数据仍是 3
    status, body = app_request(py_url, "/inc")
    check("sqlite isolated between users", json.loads(body.decode()).get("count") == 4)

    status, data = deploy(node_token, {"server.js": NODE_V2, "package.json": json.dumps(pkg)})
    check("node redeploy", status == 200 and data.get("ok") and data.get("port") == node_port, str(data)[:300])
    status, body = app_request(node_url)
    check("node v2 served", json.loads(body.decode()).get("version") == "node-v2")
    status, body = app_request(node_url, "/inc")
    check("node sqlite persisted", json.loads(body.decode()).get("count") == 3)

    # 管理后台能看到运行时用户、日志页、重启
    status, data, _, _ = request(HOST, PORT, "GET", "/admin", cookie=cookie)
    check("admin sees runtime users", status == 200 and py_user.encode() in data and b"Python" in data and b"Node.js" in data)
    status, data, _, _ = request(HOST, PORT, "GET", f"/admin/logs?username={node_user}", cookie=cookie)
    check("admin logs page", status == 200 and b"node app" in data or b"listening" in data)
    status, _, _, location = form("/admin/restart", {"username": node_user}, cookie)
    check("admin restart", status == 303 and location == "/admin")
    time.sleep(0.5)
    status, body = app_request(node_url)
    check("node after restart", status == 200 and json.loads(body.decode()).get("version") == "node-v2")
    status, body = app_request(node_url, "/inc")
    check("node sqlite after restart", json.loads(body.decode()).get("count") == 4)

    # 静态恢复：运行时用户部署静态站点后，旧应用应停止、走 /用户名/ 路径
    status, data = deploy(node_token, {"index.html": "<h1>node-static-now</h1>"})
    check("static over runtime", status == 200 and data.get("runtime") == "static", str(data))
    status, data, _, _ = request(HOST, PORT, "GET", f"/{node_user}/")
    check("static path works after", status == 200 and b"node-static-now" in data)
    status, _, _, _ = request(HOST, PORT, "GET", f"/{node_user}/")
    # 旧端口应已释放
    try:
        conn = http.client.HTTPConnection(HOST, node_port, timeout=1)
        conn.request("GET", "/")
        conn.getresponse()
        old_running = True
        conn.close()
    except OSError:
        old_running = False
    check("old node process stopped", not old_running)
    status, me, _, _ = api("GET", "/api/me", token=node_token)
    check("api me static now", status == 200 and me.get("runtime") == "static" and me.get("url", "").endswith(f"/{node_user}/"), str(me))

    # ---------------- 项目自带子目录（deploy.json dir） ----------------
    nested_py_user = f"nestedpy{SUFFIX}"
    nested_py_token = get_token(nested_py_user)
    nested_py_files = {
        "deploy.json": json.dumps({
            "runtime": "python", "dir": "backend",
            "start": "python app.py", "install": "pip install -r requirements.txt",
        }),
        "backend/app.py": PY_V1,
        "backend/requirements.txt": "# no external deps\n",
        "frontend/index.html": "<h1>frontend placeholder</h1>",
    }
    status, data = deploy(nested_py_token, nested_py_files)
    check("nested python deploy", status == 200 and data.get("ok") and data.get("runtime") == "python", str(data)[:400])
    nested_py_url = data.get("url", "")
    nested_py_port = data.get("port")
    status, body = app_request(nested_py_url)
    check("nested python app responds", status == 200 and json.loads(body.decode()).get("version") == "py-v1")
    status, body = app_request(nested_py_url, "/inc")
    check("nested python sqlite", json.loads(body.decode()).get("count") == 1)
    check("nested project dirs preserved",
          (DATA_DIR / "sites" / nested_py_user / "backend" / "app.py").is_file()
          and (DATA_DIR / "sites" / nested_py_user / "frontend" / "index.html").is_file())

    nested_node_user = f"nestednode{SUFFIX}"
    nested_node_token = get_token(nested_node_user)
    nested_node_files = {
        "deploy.json": json.dumps({"dir": "backend"}),
        "backend/server.js": NODE_V1,
        "backend/package.json": json.dumps(pkg),
    }
    status, data = deploy(nested_node_token, nested_node_files)
    check("nested node deploy", status == 200 and data.get("ok") and data.get("runtime") == "node", str(data)[:400])
    nested_node_url = data.get("url", "")
    status, body = app_request(nested_node_url)
    check("nested node app responds", status == 200 and json.loads(body.decode()).get("version") == "node-v1")

    # ---------------- 删除运行时用户：进程停止、数据清理、令牌失效 ----------------
    status, data, _, location = form("/admin/delete", {"username": nested_py_user}, cookie)
    check("admin delete runtime user", status == 303 and location == "/admin", f"{status} {location}")
    status, me, _, _ = api("GET", "/api/me", token=nested_py_token)
    check("deleted runtime token invalid", status == 401)
    time.sleep(0.6)
    try:
        conn = http.client.HTTPConnection(HOST, nested_py_port, timeout=1)
        conn.request("GET", "/")
        conn.getresponse()
        still_running = True
        conn.close()
    except OSError:
        still_running = False
    check("deleted runtime process stopped", not still_running)
    check("deleted runtime data dir removed", not (DATA_DIR / "app-data" / nested_py_user).exists())
    check("deleted runtime site dir removed", not (DATA_DIR / "sites" / nested_py_user).exists())
    status, data, _, _ = request(HOST, PORT, "GET", "/admin", cookie=cookie)
    check("deleted runtime user not in admin", nested_py_user.encode() not in data)
    # 清理 nested node 用户，避免留测试进程
    status, data, _, location = form("/admin/delete", {"username": nested_node_user}, cookie)
    check("admin delete nested node user", status == 303 and location == "/admin")

    print(f"\n全部通过：{PASSED} 项检查")
    print(f"Python 用户: {py_user} ({py_url})")
    print(f"Node 用户:   {node_user} ({node_url})")


if __name__ == "__main__":
    main()
