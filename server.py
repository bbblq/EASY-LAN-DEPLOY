#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LAN Deploy — 面向 AI 生成 Web 工具的局域网静态站点部署服务。

功能：
  * 人类访问 / ：输入用户名申请部署令牌（自动通过 / 管理员审核 / 后台批量创建）
  * AI 访问 / 或 /skill.md ：拿到机器可读的部署说明（skill）
  * POST /api/deploy ：用令牌上传 zip / tar.gz / json 文件，部署到 /<username>/
  * /admin ：管理员后台，切换审核模式、通过/拒绝申请、批量创建、重置令牌

仅使用 Python 标准库；只托管静态文件，不执行后端代码。
"""
from __future__ import annotations

import hashlib
import hmac
import html
import http.client
import io
import json
import mimetypes
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tarfile
import threading
import time
import traceback
import urllib.parse
import zipfile
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_NAME = "Web 应用快速上线测试平台"
VERSION = "0.1.0"

ROOT = Path(__file__).resolve().parent
ASSETS_DIR = ROOT / "assets"
DATA_DIR = Path(os.environ.get("LAN_DEPLOY_DATA", str(ROOT / "data"))).resolve()
SITES_DIR = DATA_DIR / "sites"
TMP_DIR = DATA_DIR / "tmp"
APP_DATA_DIR = DATA_DIR / "app-data"
VENVS_DIR = DATA_DIR / "venvs"
LOGS_DIR = DATA_DIR / "logs"
CACHE_DIR = DATA_DIR / "cache"
DB_PATH = DATA_DIR / "state.db"
ADMIN_TOKEN_FILE = DATA_DIR / "admin_token.txt"
SESSION_SECRET_FILE = DATA_DIR / "session_secret.txt"

BIND_HOST = os.environ.get("LAN_DEPLOY_HOST", "0.0.0.0")
BIND_PORT = int(os.environ.get("LAN_DEPLOY_PORT", "8787"))
PUBLIC_URL = (os.environ.get("LAN_DEPLOY_PUBLIC_URL") or "").strip().rstrip("/")
MAX_UPLOAD = int(os.environ.get("LAN_DEPLOY_MAX_UPLOAD_MB", "256")) * 1024 * 1024
MAX_UNPACKED = int(os.environ.get("LAN_DEPLOY_MAX_UNPACKED_MB", "1024")) * 1024 * 1024
MAX_FILES = int(os.environ.get("LAN_DEPLOY_MAX_FILES", "20000"))
MAX_FORM = 1024 * 1024
COOKIE_NAME = "ld_admin"
APP_PORT_MIN = int(os.environ.get("LAN_DEPLOY_APP_PORT_MIN", "20000"))
APP_PORT_MAX = int(os.environ.get("LAN_DEPLOY_APP_PORT_MAX", "20999"))
APP_START_TIMEOUT = float(os.environ.get("LAN_DEPLOY_APP_START_TIMEOUT", "60"))
APP_INSTALL_TIMEOUT = float(os.environ.get("LAN_DEPLOY_APP_INSTALL_TIMEOUT", "900"))
APP_LOG_TAIL_LINES = 200
AUTO_RESTART_ENABLED = os.environ.get("LAN_DEPLOY_AUTO_RESTART", "1").strip().lower() not in ("0", "false", "no", "off")
AUTO_RESTART_MAX_ATTEMPTS = max(1, int(os.environ.get("LAN_DEPLOY_AUTO_RESTART_MAX_ATTEMPTS", "5")))
AUTO_RESTART_STABLE_SECONDS = max(5.0, float(os.environ.get("LAN_DEPLOY_AUTO_RESTART_STABLE_SECONDS", "120")))
AUTO_RESTART_INTERVAL = max(1.0, float(os.environ.get("LAN_DEPLOY_AUTO_RESTART_INTERVAL", "2")))
# 默认使用国内镜像；设为官方源可在环境变量中覆盖（例如 https://pypi.org/simple、https://registry.npmjs.org）。
PYPI_INDEX = (os.environ.get("LAN_DEPLOY_PYPI_INDEX", "https://pypi.tuna.tsinghua.edu.cn/simple") or "").strip()
NPM_REGISTRY = (os.environ.get("LAN_DEPLOY_NPM_REGISTRY", "https://registry.npmmirror.com") or "").strip()

USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")
RESERVED = {
    "admin", "api", "assets", "static", "favicon.ico", "skill.md", "skill",
    "llms.txt", "robots.txt", "healthz", "login", "logout", "u", "docs",
    "readme.md", "agents.md", "admin_token.txt",
}
INVALID_FILENAME_CHARS = '<>:"|?*'
WIN_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}

DB_LOCK = threading.Lock()
USER_LOCKS_GUARD = threading.Lock()
USER_LOCKS: dict[str, threading.Lock] = {}
APP_PROCS: dict[str, subprocess.Popen] = {}
APP_PROCS_LOCK = threading.Lock()
AUTO_RESTART_STATE: dict[str, dict] = {}
AUTO_RESTART_STATE_LOCK = threading.Lock()
BOOTSTRAP_DONE = threading.Event()
SHUTDOWN_EVENT = threading.Event()


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def esc(value) -> str:
    return html.escape(str(value), quote=True)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_deploy_token() -> str:
    return "ld_" + secrets.token_urlsafe(32)


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


@contextmanager
def db():
    with DB_LOCK:
        conn = sqlite3.connect(DB_PATH, timeout=20)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def init_storage() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SITES_DIR.mkdir(parents=True, exist_ok=True)
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
    VENVS_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    (CACHE_DIR / "uv").mkdir(parents=True, exist_ok=True)
    (CACHE_DIR / "npm").mkdir(parents=True, exist_ok=True)
    for p in TMP_DIR.iterdir():
        shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                username TEXT PRIMARY KEY,
                token_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS requests (
                id TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                status TEXT NOT NULL,
                token_plain TEXT,
                created_at TEXT NOT NULL,
                decided_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_requests_username ON requests(username);
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS apps (
                username TEXT PRIMARY KEY,
                runtime TEXT NOT NULL,
                port INTEGER,
                entry TEXT,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        if not conn.execute("SELECT 1 FROM settings WHERE key='approval_mode'").fetchone():
            conn.execute("INSERT INTO settings(key, value) VALUES ('approval_mode', 'auto')")


def load_or_create_secret(path: Path, prefix: str, env_name: str) -> str:
    env_value = os.environ.get(env_name)
    if env_value:
        return env_value.strip()
    if path.exists():
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    value = prefix + secrets.token_urlsafe(24)
    path.write_text(value + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return value


def validate_username(raw) -> str:
    username = (raw or "").strip().lower()
    if not username:
        raise ApiError("请输入用户名或项目名")
    if username in RESERVED:
        raise ApiError("该用户名或项目名为系统保留，请换一个")
    if not USERNAME_RE.match(username):
        raise ApiError("用户名或项目名需为 2-32 位小写字母、数字、- 或 _，并以字母或数字开头")
    return username


def get_mode() -> str:
    with db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='approval_mode'").fetchone()
        return row["value"] if row else "auto"


def set_mode(mode: str) -> None:
    if mode not in ("auto", "manual"):
        raise ApiError("无效的审核模式")
    with db() as conn:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES ('approval_mode', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (mode,),
        )


# ---------------------------------------------------------------------------
# 令牌与用户逻辑
# ---------------------------------------------------------------------------

def request_token(raw_username) -> dict:
    username = validate_username(raw_username)
    with db() as conn:
        if conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
            raise ApiError("该用户名或项目名已经领过令牌。请使用已有令牌；忘记的话让管理员在后台重置。", 409)
        existing = conn.execute(
            "SELECT id FROM requests WHERE username=? AND status='pending' ORDER BY created_at DESC LIMIT 1",
            (username,),
        ).fetchone()
        if existing:
            return {"ok": True, "status": "pending", "username": username, "request_id": existing["id"]}
        mode_row = conn.execute("SELECT value FROM settings WHERE key='approval_mode'").fetchone()
        mode = mode_row["value"] if mode_row else "auto"
        conn.execute("DELETE FROM requests WHERE username=?", (username,))
        reqid = "req_" + secrets.token_urlsafe(12)
        now = utcnow()
        if mode == "auto":
            token = new_deploy_token()
            conn.execute(
                "INSERT INTO users(username, token_hash, created_at) VALUES (?,?,?)",
                (username, token_hash(token), now),
            )
            conn.execute(
                "INSERT INTO requests(id, username, status, token_plain, created_at, decided_at) "
                "VALUES (?,?,?,?,?,?)",
                (reqid, username, "approved", None, now, now),
            )
            return {"ok": True, "status": "approved", "username": username, "token": token}
        conn.execute(
            "INSERT INTO requests(id, username, status, created_at) VALUES (?,?,?,?)",
            (reqid, username, "pending", now),
        )
        return {"ok": True, "status": "pending", "username": username, "request_id": reqid}


def poll_request(reqid: str) -> dict:
    reqid = (reqid or "").strip()
    if not reqid:
        raise ApiError("缺少申请编号", 400)
    with db() as conn:
        row = conn.execute("SELECT * FROM requests WHERE id=?", (reqid,)).fetchone()
        if not row:
            raise ApiError("申请不存在", 404)
        status = row["status"]
        if status == "pending":
            return {"ok": True, "status": "pending", "request_id": reqid, "username": row["username"]}
        if status == "approved":
            token = row["token_plain"]
            if token:
                conn.execute(
                    "UPDATE requests SET token_plain=NULL, status='claimed' WHERE id=?",
                    (reqid,),
                )
                return {"ok": True, "status": "approved", "username": row["username"], "token": token}
            return {
                "ok": True,
                "status": "claimed",
                "username": row["username"],
                "message": "令牌已经显示过。请让管理员在后台重置令牌。",
            }
        if status == "claimed":
            return {
                "ok": True,
                "status": "claimed",
                "username": row["username"],
                "message": "令牌已经显示过。请让管理员在后台重置令牌。",
            }
        return {"ok": True, "status": status, "username": row["username"]}


def approve_request(reqid: str) -> str:
    reqid = (reqid or "").strip()
    if not reqid:
        raise ApiError("缺少申请编号", 400)
    with db() as conn:
        row = conn.execute("SELECT * FROM requests WHERE id=?", (reqid,)).fetchone()
        if not row:
            raise ApiError("申请不存在", 404)
        if row["status"] != "pending":
            raise ApiError("该申请已处理", 409)
        username = row["username"]
        if conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
            raise ApiError("该用户名或项目名已被占用", 409)
        token = new_deploy_token()
        now = utcnow()
        conn.execute(
            "INSERT INTO users(username, token_hash, created_at) VALUES (?,?,?)",
            (username, token_hash(token), now),
        )
        conn.execute(
            "UPDATE requests SET status='approved', token_plain=?, decided_at=? WHERE id=?",
            (token, now, reqid),
        )
        return username


def reject_request(reqid: str) -> str:
    reqid = (reqid or "").strip()
    if not reqid:
        raise ApiError("缺少申请编号", 400)
    with db() as conn:
        row = conn.execute("SELECT * FROM requests WHERE id=?", (reqid,)).fetchone()
        if not row:
            raise ApiError("申请不存在", 404)
        if row["status"] != "pending":
            raise ApiError("该申请已处理", 409)
        conn.execute("UPDATE requests SET status='rejected', decided_at=? WHERE id=?", (utcnow(), reqid))
        return row["username"]


def batch_create(text: str) -> list[dict]:
    names = [x for x in re.split(r"[\s,，;；]+", text or "") if x.strip()]
    results: list[dict] = []
    seen: set[str] = set()
    with db() as conn:
        for raw in names:
            try:
                username = validate_username(raw)
            except ApiError as exc:
                results.append({"ok": False, "input": raw, "error": exc.message})
                continue
            if username in seen:
                results.append({"ok": False, "username": username, "error": "输入中重复"})
                continue
            seen.add(username)
            if conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                results.append({"ok": False, "username": username, "error": "已存在，已跳过"})
                continue
            token = new_deploy_token()
            conn.execute(
                "INSERT INTO users(username, token_hash, created_at) VALUES (?,?,?)",
                (username, token_hash(token), utcnow()),
            )
            conn.execute("DELETE FROM requests WHERE username=?", (username,))
            results.append({"ok": True, "username": username, "token": token})
    return results


def reset_user_token(raw_username) -> tuple[str, str]:
    username = validate_username(raw_username)
    with db() as conn:
        if not conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
            raise ApiError("用户不存在", 404)
        token = new_deploy_token()
        conn.execute("UPDATE users SET token_hash=? WHERE username=?", (token_hash(token), username))
        return username, token


def authenticate_token(token: str | None) -> str | None:
    if not token:
        return None
    with db() as conn:
        row = conn.execute("SELECT username FROM users WHERE token_hash=?", (token_hash(token),)).fetchone()
    return row["username"] if row else None


def user_exists(username: str) -> bool:
    with db() as conn:
        return bool(conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone())


def list_pending() -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            "SELECT id, username, created_at FROM requests WHERE status='pending' ORDER BY created_at"
        ).fetchall()
    return [dict(r) for r in rows]


def list_users() -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            "SELECT u.username, u.created_at, a.runtime, a.port, a.status, a.updated_at "
            "FROM users u LEFT JOIN apps a ON a.username = u.username ORDER BY u.username"
        ).fetchall()
    return [dict(r) for r in rows]


def get_app(username: str) -> dict | None:
    with db() as conn:
        row = conn.execute("SELECT * FROM apps WHERE username=?", (username,)).fetchone()
    return dict(row) if row else None


def upsert_app(username: str, runtime: str, port: int | None, entry: str | None, status: str) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO apps(username, runtime, port, entry, status, updated_at) "
            "VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(username) DO UPDATE SET runtime=excluded.runtime, port=excluded.port, "
            "entry=excluded.entry, status=excluded.status, updated_at=excluded.updated_at",
            (username, runtime, port, entry, status, utcnow()),
        )


def set_app_status(username: str, status: str) -> None:
    with db() as conn:
        conn.execute(
            "UPDATE apps SET status=?, updated_at=? WHERE username=?",
            (status, utcnow(), username),
        )


def delete_app_row(username: str) -> None:
    with db() as conn:
        conn.execute("DELETE FROM apps WHERE username=?", (username,))


def list_runtime_apps() -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM apps WHERE runtime IN ('python','node') ORDER BY username"
        ).fetchall()
    return [dict(r) for r in rows]


def get_app_proc(username: str) -> subprocess.Popen | None:
    with APP_PROCS_LOCK:
        return APP_PROCS.get(username)


# ---------------------------------------------------------------------------
# 上传解析与站点存储
# ---------------------------------------------------------------------------

def clean_parts(name: str):
    """把压缩包内路径拆成安全的相对路径分段；隐藏/系统文件返回 None 表示跳过。"""
    name = (name or "").replace("\\", "/")
    if "\x00" in name:
        raise ValueError("文件名包含非法字符")
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise ValueError("不允许绝对路径")
    parts: list[str] = []
    for part in name.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError("不允许 .. 路径")
        if part.startswith(".") or part == "__MACOSX":
            return None
        if any(ch in part for ch in INVALID_FILENAME_CHARS):
            raise ValueError("文件名包含非法字符")
        if part.endswith(" ") or part.endswith("."):
            raise ValueError("文件名不能以空格或点结尾")
        if part.split(".")[0].upper() in WIN_RESERVED:
            raise ValueError("文件名是系统保留名")
        parts.append(part)
    return parts or None


def extract_zip(data: bytes, dest: Path) -> None:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ApiError("不是有效的 zip 文件", 400)
    with zf:
        total = 0
        count = 0
        for info in zf.infolist():
            try:
                parts = clean_parts(info.filename)
            except ValueError as exc:
                raise ApiError(f"压缩包路径不安全：{exc}", 400)
            if parts is None:
                continue
            if info.is_dir():
                dest.joinpath(*parts).mkdir(parents=True, exist_ok=True)
                continue
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise ApiError("压缩包中不允许符号链接", 400)
            count += 1
            if count > MAX_FILES:
                raise ApiError("压缩包内文件数量过多", 413)
            total += info.file_size
            if total > MAX_UNPACKED:
                raise ApiError("压缩包解压后过大", 413)
            target = dest.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out, 64 * 1024)


def extract_tar(data: bytes, dest: Path) -> None:
    try:
        tf = tarfile.open(fileobj=io.BytesIO(data), mode="r:*")
    except tarfile.TarError:
        raise ApiError("不是有效的 tar / tar.gz 文件", 400)
    with tf:
        total = 0
        count = 0
        for member in tf:
            try:
                parts = clean_parts(member.name)
            except ValueError as exc:
                raise ApiError(f"压缩包路径不安全：{exc}", 400)
            if parts is None:
                continue
            if member.isdir():
                dest.joinpath(*parts).mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                continue
            count += 1
            if count > MAX_FILES:
                raise ApiError("压缩包内文件数量过多", 413)
            total += member.size
            if total > MAX_UNPACKED:
                raise ApiError("压缩包解压后过大", 413)
            src = tf.extractfile(member)
            if src is None:
                continue
            target = dest.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with src, open(target, "wb") as out:
                shutil.copyfileobj(src, out, 64 * 1024)


def extract_json(data: bytes, dest: Path) -> None:
    try:
        obj = json.loads(data.decode("utf-8"))
    except Exception:
        raise ApiError("JSON 格式错误", 400)
    files = obj.get("files") if isinstance(obj, dict) else None
    if not isinstance(files, dict) or not files:
        raise ApiError('JSON 格式应为 {"files": {"index.html": "...", ...}}', 400)
    count = 0
    total = 0
    for name, content in files.items():
        if not isinstance(name, str) or not isinstance(content, str):
            raise ApiError("files 的键和值都必须是字符串", 400)
        try:
            parts = clean_parts(name)
        except ValueError as exc:
            raise ApiError(f"文件路径不安全：{exc}", 400)
        if parts is None:
            continue
        count += 1
        if count > MAX_FILES:
            raise ApiError("文件数量过多", 413)
        raw = content.encode("utf-8")
        total += len(raw)
        if total > MAX_UNPACKED:
            raise ApiError("内容过大", 413)
        target = dest.joinpath(*parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)


def get_user_lock(username: str) -> threading.RLock:
    with USER_LOCKS_GUARD:
        lock = USER_LOCKS.get(username)
        if lock is None:
            lock = threading.RLock()
            USER_LOCKS[username] = lock
        return lock


def _tail_text(text: str, limit: int = 4000) -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    return "…(前略)…\n" + text[-limit:]


def port_is_listening(port: int | None) -> bool:
    if not port:
        return False
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.2):
            return True
    except OSError:
        return False


def port_is_free(port: int) -> bool:
    if port_is_listening(port):
        return False
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name != "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", int(port)))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def choose_free_port(username: str | None = None) -> int:
    with db() as conn:
        rows = conn.execute(
            "SELECT port FROM apps WHERE port IS NOT NULL AND username<>?", (username or "",)
        ).fetchall()
    used = {r["port"] for r in rows}
    for port in range(APP_PORT_MIN, APP_PORT_MAX + 1):
        if port in used:
            continue
        if port_is_free(port):
            return port
    raise ApiError(
        f"没有可用的应用端口（范围 {APP_PORT_MIN}-{APP_PORT_MAX}），"
        "请调整 LAN_DEPLOY_APP_PORT_MIN / LAN_DEPLOY_APP_PORT_MAX",
        503,
    )


def runtime_url(base: str, port: int) -> str:
    parts = urllib.parse.urlsplit(base)
    scheme = parts.scheme or "http"
    host = parts.hostname or "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{scheme}://{host}:{port}/"


def log_path(username: str) -> Path:
    return LOGS_DIR / f"{username}.log"


def read_log_tail(username: str, lines: int = APP_LOG_TAIL_LINES) -> str:
    path = log_path(username)
    if not path.is_file():
        return ""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 512 * 1024))
            data = fh.read().decode("utf-8", "replace")
    except OSError:
        return ""
    lines = max(1, min(int(lines), 1000))
    return "\n".join(data.splitlines()[-lines:])


def append_app_log(username: str, text: str) -> None:
    """追加应用日志（用于自动重启记录，不截断已有日志）。"""
    try:
        path = log_path(username)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text if text.endswith("\n") else text + "\n")
    except OSError:
        pass


def app_data_dir(username: str) -> Path:
    path = APP_DATA_DIR / username
    path.mkdir(parents=True, exist_ok=True)
    return path


def venv_dir(username: str) -> Path:
    return VENVS_DIR / username


def venv_bin_dir(username: str) -> Path:
    return venv_dir(username) / ("Scripts" if os.name == "nt" else "bin")


def venv_python(username: str) -> Path:
    return venv_bin_dir(username) / ("python.exe" if os.name == "nt" else "python")


def _run_capture(cmd, cwd: Path, env: dict, timeout: float) -> tuple[int, str]:
    kwargs = {
        "cwd": str(cwd),
        "env": env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if isinstance(cmd, str):
        kwargs["shell"] = True
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    try:
        result = subprocess.run(cmd, **kwargs)
        return result.returncode, result.stdout or ""
    except subprocess.TimeoutExpired as exc:
        out = ""
        if exc.stdout:
            out = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else str(exc.stdout)
        return 124, out + f"\n[执行超时 {timeout:g}s]"
    except OSError as exc:
        return 127, f"无法执行命令：{exc}"


def ensure_python_venv(username: str) -> Path:
    py = venv_python(username)
    if py.exists():
        return py
    with get_user_lock(username):
        if py.exists():
            return py
        VENVS_DIR.mkdir(parents=True, exist_ok=True)
        # 用 --without-pip 避免 ensurepip 在受限环境中因临时目录权限失败；
        # 依赖安装通过 uv 或基座 pip 的 --python 参数直接装进这个 venv。
        code, out = _run_capture(
            [sys.executable, "-m", "venv", "--without-pip", str(venv_dir(username))],
            DATA_DIR,
            os.environ.copy(),
            APP_INSTALL_TIMEOUT,
        )
        if code != 0 or not py.exists():
            raise ApiError("创建 Python 虚拟环境失败：\n" + _tail_text(out), 500)
    return py


def find_npm() -> str:
    for name in (("npm.cmd", "npm") if os.name == "nt" else ("npm",)):
        path = shutil.which(name)
        if path:
            return path
    raise ApiError("服务器上没有找到 npm（Node 应用需要安装 Node.js）", 500)


def find_node() -> str:
    path = shutil.which("node")
    if path:
        return path
    raise ApiError("服务器上没有找到 node（Node 应用需要安装 Node.js）", 500)


def build_app_env(username: str, runtime: str, port: int | None = None) -> dict:
    env = os.environ.copy()
    for key in list(env):
        upper = key.upper()
        if upper.startswith("LAN_DEPLOY_") or upper.startswith("DSH_"):
            env.pop(key, None)
    data_dir = str(app_data_dir(username))
    env.update({
        "HOST": "0.0.0.0",
        "DATA_DIR": data_dir,
        "APP_DATA_DIR": data_dir,
        "LANDEPLOY_USER": username,
        "PYTHONUNBUFFERED": "1",
        "PYTHONUTF8": "1",
        "PIP_NO_INPUT": "1",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    })
    if PYPI_INDEX:
        env["PIP_INDEX_URL"] = PYPI_INDEX
        env["UV_INDEX_URL"] = PYPI_INDEX
        env["UV_DEFAULT_INDEX"] = PYPI_INDEX
    if NPM_REGISTRY:
        env["npm_config_registry"] = NPM_REGISTRY
        env["NPM_CONFIG_REGISTRY"] = NPM_REGISTRY
    if port is not None:
        env["PORT"] = str(port)
    if runtime == "python":
        env["VIRTUAL_ENV"] = str(venv_dir(username))
        env["PATH"] = str(venv_bin_dir(username)) + os.pathsep + env.get("PATH", "")
        env["UV_CACHE_DIR"] = str(CACHE_DIR / "uv")
        env["UV_LINK_MODE"] = "copy"
    if runtime == "node":
        env["npm_config_cache"] = str(CACHE_DIR / "npm")
        env["npm_config_fund"] = "false"
        env["npm_config_audit"] = "false"
    return env


def requirements_has_packages(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return True
    return False


def python_install(username: str, root: Path, args: list[str]) -> tuple[int, str, str]:
    py = venv_python(username)
    env = build_app_env(username, "python")
    uv = shutil.which("uv")
    if uv:
        cmd = [uv, "pip", "install", "--python", str(py), "--link-mode", "copy", *args]
        label = "uv pip install " + " ".join(args)
    else:
        try:
            import pip  # noqa: F401
        except Exception:
            return 1, "服务器上没有 uv，也没有可用的 pip，无法安装 Python 依赖", "pip install"
        cmd = [
            sys.executable, "-m", "pip", "--python", str(py),
            "install", "--disable-pip-version-check", "--no-input", *args,
        ]
        label = "pip install " + " ".join(args)
    code, out = _run_capture(cmd, root, env, APP_INSTALL_TIMEOUT)
    return code, out, label


def load_manifest(root: Path) -> dict:
    path = root / "deploy.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ApiError(f"deploy.json 不是有效的 JSON：{exc}", 400)
    if not isinstance(data, dict):
        raise ApiError("deploy.json 必须是 JSON 对象", 400)
    for key in ("runtime", "start", "install", "build", "dir"):
        if key in data and not isinstance(data[key], str):
            raise ApiError(f"deploy.json 的 {key} 必须是字符串", 400)
    runtime = (data.get("runtime") or "").strip().lower()
    if runtime and runtime not in ("static", "python", "node"):
        raise ApiError("deploy.json 的 runtime 只能是 static、python 或 node", 400)
    if runtime:
        data["runtime"] = runtime
    return data


def manifest_workdir(root: Path, manifest: dict) -> Path:
    raw = (manifest.get("dir") or "").strip()
    if not raw:
        return root
    if os.path.isabs(raw) or ".." in Path(raw).parts:
        raise ApiError("deploy.json 的 dir 必须是项目内的相对目录", 400)
    base = root.resolve()
    target = (root / raw).resolve()
    if target != base and base not in target.parents:
        raise ApiError("deploy.json 的 dir 指向了项目外", 400)
    if not target.is_dir():
        raise ApiError(f"deploy.json 的 dir 目录不存在：{raw}", 400)
    return target


def detect_runtime(root: Path, manifest: dict) -> str:
    runtime = (manifest.get("runtime") or "").strip().lower()
    if runtime in ("static", "python", "node"):
        return runtime
    if (root / "package.json").is_file():
        return "node"
    if (
        (root / "requirements.txt").is_file()
        or (root / "pyproject.toml").is_file()
        or any(root.glob("*.py"))
    ):
        return "python"
    return "static"


def _prepare_node(username: str, root: Path, manifest: dict, outputs: list[str]) -> None:
    npm = None
    pkg = None
    pkg_path = root / "package.json"
    if pkg_path.is_file():
        try:
            pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ApiError(f"package.json 解析失败：{exc}", 400)
        if not isinstance(pkg, dict):
            raise ApiError("package.json 必须是 JSON 对象", 400)
        npm = find_npm()

    def run(label: str, cmd, timeout: float = APP_INSTALL_TIMEOUT) -> None:
        code, out = _run_capture(cmd, root, build_app_env(username, "node"), timeout)
        outputs.append(f"$ {label}\n{out}")
        if code != 0:
            raise ApiError(f"{label} 失败（退出码 {code}）：\n{_tail_text(out)}", 500)

    install_cmd = manifest.get("install")
    if install_cmd:
        if "npm" in install_cmd.split() and npm is None:
            npm = find_npm()
        run(install_cmd, install_cmd)
    elif pkg is not None:
        run("npm install", [npm, "install", "--no-audit", "--no-fund"])

    build_cmd = manifest.get("build")
    scripts = pkg.get("scripts") if isinstance(pkg, dict) else None
    if build_cmd:
        run(build_cmd, build_cmd)
    elif isinstance(scripts, dict) and scripts.get("build"):
        if npm is None:
            npm = find_npm()
        run("npm run build", [npm, "run", "build"])


def prepare_runtime(username: str, runtime: str, root: Path, manifest: dict) -> str:
    outputs: list[str] = []
    if runtime == "python":
        ensure_python_venv(username)
        env = build_app_env(username, "python")

        def run(label: str, cmd, timeout: float = APP_INSTALL_TIMEOUT) -> None:
            code, out = _run_capture(cmd, root, env, timeout)
            outputs.append(f"$ {label}\n{out}")
            if code != 0:
                raise ApiError(f"{label} 失败（退出码 {code}）：\n{_tail_text(out)}", 500)

        def run_pip(args: list[str], label: str) -> None:
            code, out, display = python_install(username, root, args)
            outputs.append(f"$ {display}\n{out}")
            if code != 0:
                raise ApiError(f"Python 依赖安装失败（退出码 {code}）：\n{_tail_text(out)}", 500)

        def pip_args_from_install(text: str) -> list[str] | None:
            try:
                tokens = shlex.split(text)
            except ValueError:
                return None
            if len(tokens) >= 2 and tokens[0] in ("pip", "pip3") and tokens[1] == "install":
                return tokens[2:]
            if len(tokens) >= 4 and tokens[0] in ("python", "python3") and tokens[1] == "-m" \
                    and tokens[2] == "pip" and tokens[3] == "install":
                return tokens[4:]
            if len(tokens) >= 3 and tokens[0] == "uv" and tokens[1] == "pip" and tokens[2] == "install":
                return tokens[3:]
            return None

        install_cmd = manifest.get("install")
        if install_cmd:
            args = pip_args_from_install(install_cmd)
            if args is not None:
                run_pip(args, install_cmd)
            else:
                run(install_cmd, install_cmd)
        elif (root / "requirements.txt").is_file():
            if requirements_has_packages(root / "requirements.txt"):
                run_pip(["-r", "requirements.txt"], "pip install -r requirements.txt")
        elif (root / "pyproject.toml").is_file():
            run_pip(["."], "pip install .")
        if manifest.get("build"):
            run(manifest["build"], manifest["build"])
    elif runtime == "node":
        _prepare_node(username, root, manifest, outputs)
    return "\n\n".join(outputs)


def build_start_command(username: str, runtime: str, root: Path, manifest: dict, port: int):
    if manifest.get("start"):
        return manifest["start"]
    if runtime == "python":
        py = str(venv_python(username))
        candidates = sorted(
            [p for p in root.glob("*.py") if p.is_file()],
            key=lambda p: (p.name not in ("app.py", "main.py", "server.py", "run.py", "wsgi.py"), p.name),
        )
        for path in candidates:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")[:300000]
            except OSError:
                continue
            match = re.search(r"^\s*([A-Za-z_]\w*)\s*=\s*(?:FastAPI|Starlette)\s*\(", text, re.M)
            if match:
                return [py, "-m", "uvicorn", f"{path.stem}:{match.group(1)}", "--host", "0.0.0.0", "--port", str(port)]
            match = re.search(r"^\s*([A-Za-z_]\w*)\s*=\s*Flask\s*\(", text, re.M)
            if match:
                return [py, "-m", "flask", "--app", f"{path.stem}:{match.group(1)}", "run",
                        "--host", "0.0.0.0", "--port", str(port)]
        for name in ("app.py", "main.py", "server.py", "run.py"):
            if (root / name).is_file():
                return [py, name]
        raise ApiError("无法确定 Python 启动方式：请在 deploy.json 中填写 start（例如 python app.py）", 400)
    if runtime == "node":
        pkg_path = root / "package.json"
        if pkg_path.is_file():
            try:
                pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
            except Exception as exc:
                raise ApiError(f"package.json 解析失败：{exc}", 400)
            scripts = pkg.get("scripts") if isinstance(pkg, dict) else None
            if isinstance(scripts, dict) and scripts.get("start"):
                return [find_npm(), "start"]
        node = find_node()
        for name in ("server.js", "index.js", "app.js", "main.js", "server.mjs", "index.mjs", "app.mjs", "main.mjs"):
            if (root / name).is_file():
                return [node, name]
        raise ApiError("无法确定 Node 启动方式：请在 package.json 的 scripts.start 或 deploy.json 的 start 中指定", 400)
    raise ApiError("未知运行时", 400)


def entry_label(cmd) -> str:
    if isinstance(cmd, str):
        return cmd
    return " ".join(str(part) for part in cmd)


def wait_for_http(proc: subprocess.Popen, port: int, timeout: float) -> tuple[bool, str]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False, f"进程提前退出（退出码 {proc.returncode}）"
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.0)
            try:
                conn.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
                response = conn.getresponse()
                response.read(256)
                return True, ""
            finally:
                conn.close()
        except (OSError, http.client.HTTPException):
            pass
        time.sleep(0.25)
    return False, f"启动超时（{timeout:g}s 内端口 {port} 没有 HTTP 响应）"


def _spawn_process(username: str, cmd, cwd: Path, env: dict) -> subprocess.Popen:
    path = log_path(username)
    path.parent.mkdir(parents=True, exist_ok=True)
    kwargs = {
        "cwd": str(cwd),
        "env": env,
        "stdout": None,
        "stderr": subprocess.STDOUT,
    }
    if isinstance(cmd, str):
        kwargs["shell"] = True
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    with open(path, "ab") as log_file:
        kwargs["stdout"] = log_file
        proc = subprocess.Popen(cmd, **kwargs)
    return proc


def stop_app(username: str) -> None:
    with APP_PROCS_LOCK:
        proc = APP_PROCS.pop(username, None)
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=10,
            )
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
    except Exception:
        traceback.print_exc()


def start_app(
    username: str,
    runtime: str,
    root: Path,
    port: int,
    install_output: str = "",
    append_log: bool = False,
) -> subprocess.Popen:
    manifest = load_manifest(root)
    work_root = manifest_workdir(root, manifest)
    env = build_app_env(username, runtime, port)
    cmd = build_start_command(username, runtime, work_root, manifest, port)
    label = entry_label(cmd)
    path = log_path(username)
    path.parent.mkdir(parents=True, exist_ok=True)
    header = []
    if install_output:
        header.append(install_output)
    header.append(f"[{utcnow()}] 启动 {runtime}：{label}（PORT={port}）")
    header_text = "\n\n".join(header) + "\n"
    try:
        if append_log and path.exists() and path.stat().st_size > 0:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write("\n" + header_text)
        else:
            path.write_text(header_text, encoding="utf-8")
    except OSError:
        pass
    upsert_app(username, runtime, port, label, "starting")
    try:
        proc = _spawn_process(username, cmd, work_root, env)
    except OSError as exc:
        set_app_status(username, "failed")
        raise ApiError(f"应用启动失败：{exc}", 500)
    with APP_PROCS_LOCK:
        APP_PROCS[username] = proc
    ok, reason = wait_for_http(proc, port, APP_START_TIMEOUT)
    if not ok:
        log_text = read_log_tail(username)
        stop_app(username)
        set_app_status(username, "failed")
        raise ApiError(f"应用启动失败：{reason}\n--- 日志尾部 ---\n{log_text}", 500)
    set_app_status(username, "running")
    return proc


def restart_app(username: str) -> dict:
    with get_user_lock(username):
        app = get_app(username)
        if not app or app.get("runtime") not in ("python", "node"):
            raise ApiError("该用户没有 Node/Python 后端应用", 400)
        root = SITES_DIR / username
        if not root.is_dir():
            raise ApiError("应用代码目录不存在", 400)
        runtime = app["runtime"]
        port = int(app["port"]) if app.get("port") else None
        stop_app(username)
        if not port:
            port = choose_free_port(username)
        else:
            deadline = time.time() + 5
            while port_is_listening(port) and time.time() < deadline:
                time.sleep(0.2)
            if port_is_listening(port):
                port = choose_free_port(username)
        start_app(username, runtime, root, port, "", append_log=True)
        return {"ok": True, "username": username, "runtime": runtime, "port": port, "status": "running"}


AUTO_RESTART_MAX_DELAY = 60.0


def _new_restart_state() -> dict:
    return {
        "fails": 0,
        "next_attempt": 0.0,
        "started_at": 0.0,
        "pid": None,
        "auto_started": False,
        "in_progress": False,
    }


def _restart_log(username: str, text: str) -> None:
    append_app_log(username, f"[{utcnow()}] {text}")


def _auto_restart_worker(username: str, runtime: str, crash_code, attempt_no: int) -> None:
    """自动重启一个崩溃的运行时应用；失败时按指数退避重试，超过上限交给管理员。"""
    stop_retry = False
    fails = 0
    delay = 0.0
    try:
        with get_user_lock(username):
            if SHUTDOWN_EVENT.is_set():
                return
            app = get_app(username)
            if not app or app.get("runtime") != runtime or app.get("status") == "failed":
                return
            current = get_app_proc(username)
            if current is not None and current.poll() is None:
                return
            # 端口仍在响应时不要重复拉起，避免出现两个实例争抢同一个端口。
            if app.get("port") and port_is_listening(int(app["port"])):
                return
            root = SITES_DIR / username
            if not root.is_dir():
                raise ApiError("应用代码目录不存在", 400)
            stop_app(username)
            port = int(app["port"]) if app.get("port") else choose_free_port(username)
            if app.get("port"):
                deadline = time.time() + 5
                while port_is_listening(port) and time.time() < deadline:
                    time.sleep(0.2)
                if port_is_listening(port):
                    port = choose_free_port(username)
            code_text = "未知" if crash_code is None else str(crash_code)
            _restart_log(
                username,
                f"检测到应用进程异常退出（退出码 {code_text}），开始自动重启"
                f"（第 {attempt_no}/{AUTO_RESTART_MAX_ATTEMPTS} 次）",
            )
            set_app_status(username, "restarting")
            print(f"[{APP_NAME}] 自动重启 {username}（第 {attempt_no}/{AUTO_RESTART_MAX_ATTEMPTS} 次）", flush=True)
            proc = start_app(username, runtime, root, port, "", append_log=True)
            _restart_log(username, f"自动重启成功（PID {proc.pid}，端口 {port}）")
            print(f"[{APP_NAME}] 自动重启成功：{username}（PID {proc.pid}，端口 {port}）", flush=True)
            with AUTO_RESTART_STATE_LOCK:
                state = AUTO_RESTART_STATE.setdefault(username, _new_restart_state())
                state.update(pid=proc.pid, started_at=time.time(), next_attempt=0.0, auto_started=True)
    except Exception as exc:
        msg = exc.message if isinstance(exc, ApiError) else str(exc)
        first_line = (msg.splitlines()[0] if msg else repr(exc))[:300]
        traceback.print_exc()
        with AUTO_RESTART_STATE_LOCK:
            state = AUTO_RESTART_STATE.setdefault(username, _new_restart_state())
            fails = int(state.get("fails", 0)) + 1
            state["fails"] = fails
            if fails >= AUTO_RESTART_MAX_ATTEMPTS:
                stop_retry = True
                state["next_attempt"] = float("inf")
            else:
                delay = min(AUTO_RESTART_MAX_DELAY, 2.0 ** fails)
                state["next_attempt"] = time.time() + delay
        if stop_retry:
            _restart_log(
                username,
                f"自动重启失败（第 {fails}/{AUTO_RESTART_MAX_ATTEMPTS} 次）：{first_line}；"
                "已达最大重试次数，停止自动重启。请在管理后台手动重启或重新部署。",
            )
            set_app_status(username, "failed")
            print(f"[{APP_NAME}] 自动重启失败，已停止重试：{username}（{first_line}）", flush=True)
        else:
            _restart_log(
                username,
                f"自动重启失败（第 {fails}/{AUTO_RESTART_MAX_ATTEMPTS} 次）：{first_line}；"
                f"将在 {delay:g}s 后重试。",
            )
            set_app_status(username, "restarting")
            print(
                f"[{APP_NAME}] 自动重启失败：{username}，{delay:g}s 后重试"
                f"（{fails}/{AUTO_RESTART_MAX_ATTEMPTS}）",
                flush=True,
            )
    finally:
        with AUTO_RESTART_STATE_LOCK:
            state = AUTO_RESTART_STATE.get(username)
            if state is not None:
                state["in_progress"] = False


def auto_restart_tick() -> None:
    """检查运行中的应用进程；发现意外退出时交给后台线程自动拉起。"""
    now = time.time()
    rows = list_runtime_apps()
    active = {row["username"] for row in rows}
    actions: list[tuple] = []
    with AUTO_RESTART_STATE_LOCK:
        for username in list(AUTO_RESTART_STATE):
            if username not in active:
                AUTO_RESTART_STATE.pop(username, None)
        for row in rows:
            username = row["username"]
            state = AUTO_RESTART_STATE.setdefault(username, _new_restart_state())
            if state.get("in_progress"):
                continue
            if row.get("status") in ("starting", "failed"):
                continue
            if now < float(state.get("next_attempt") or 0.0):
                continue
            proc = get_app_proc(username)
            if proc is not None and proc.poll() is None:
                if state.get("pid") != proc.pid:
                    state.update(pid=proc.pid, started_at=now, fails=0, next_attempt=0.0, auto_started=False)
                elif state.get("started_at") and now - float(state["started_at"]) >= AUTO_RESTART_STABLE_SECONDS:
                    state["fails"] = 0
                continue
            if proc is None and row.get("port") and port_is_listening(int(row["port"])):
                # 端口仍然有响应，通常是控制面重启前遗留的进程（已由 bootstrap 接管），不要重复拉起。
                continue
            crash_code = proc.returncode if proc is not None else None
            if proc is not None and state.get("pid") == proc.pid and state.get("auto_started"):
                uptime = now - float(state.get("started_at") or 0.0)
                state["fails"] = 0 if uptime >= AUTO_RESTART_STABLE_SECONDS else int(state.get("fails", 0)) + 1
            elif proc is not None:
                # 初次部署或管理员手动启动的进程崩溃，不计入“连续自动重启失败”次数。
                state["fails"] = 0
            fails = int(state.get("fails", 0))
            if fails >= AUTO_RESTART_MAX_ATTEMPTS:
                state["next_attempt"] = float("inf")
                actions.append(("giveup", username, crash_code, fails))
                continue
            state["in_progress"] = True
            actions.append(("restart", username, row.get("runtime"), crash_code, fails + 1))
    for action in actions:
        if action[0] == "giveup":
            _, username, crash_code, fails = action
            code_text = "未知" if crash_code is None else str(crash_code)
            _restart_log(
                username,
                f"检测到应用进程连续快速退出（退出码 {code_text}），自动重启已累计失败 "
                f"{fails}/{AUTO_RESTART_MAX_ATTEMPTS} 次，停止自动恢复。请在管理后台手动重启或重新部署。",
            )
            set_app_status(username, "failed")
            print(f"[{APP_NAME}] 自动重启达到上限：{username}，已标记为启动失败", flush=True)
        else:
            _, username, runtime, crash_code, attempt_no = action
            threading.Thread(
                target=_auto_restart_worker,
                args=(username, runtime, crash_code, attempt_no),
                daemon=True,
                name=f"auto-restart-{username}",
            ).start()


def auto_restart_loop() -> None:
    while not BOOTSTRAP_DONE.is_set():
        if SHUTDOWN_EVENT.wait(0.25):
            return
    while not SHUTDOWN_EVENT.wait(AUTO_RESTART_INTERVAL):
        try:
            auto_restart_tick()
        except Exception:
            traceback.print_exc()


def extract_upload(body: bytes, content_type: str, dest: Path) -> Path:
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype in ("application/zip", "application/x-zip-compressed") or (
        not ctype and body.startswith(b"PK\x03\x04")
    ):
        extract_zip(body, dest)
    elif ctype in (
        "application/gzip", "application/x-gzip", "application/x-tar",
        "application/tar", "application/x-compressed-tar",
    ) or (not ctype and body[:2] == b"\x1f\x8b"):
        extract_tar(body, dest)
    elif ctype in ("application/json", "text/json") or (
        not ctype and body.lstrip()[:1] == b"{"
    ):
        extract_json(body, dest)
    elif ctype in ("text/html", "application/xhtml+xml"):
        (dest / "index.html").write_bytes(body)
    else:
        raise ApiError(
            "不支持的上传类型。请使用 application/zip、application/gzip、"
            "application/json（files 对象），或 text/html 单页。",
            415,
        )
    entries = [p for p in dest.iterdir() if p.name != "__MACOSX"]
    root = dest
    if len(entries) == 1 and entries[0].is_dir():
        root = entries[0]
    return root


def _replace_retry(src: Path, dst: Path, attempts: int = 40) -> None:
    last: Exception | None = None
    for _ in range(attempts):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            last = exc
            time.sleep(0.15)
    if last:
        raise last


def swap_in_site(root: Path, username: str) -> Path | None:
    target = SITES_DIR / username
    backup = SITES_DIR / (".bak-" + username)
    if backup.exists():
        shutil.rmtree(backup, ignore_errors=True)
        if backup.exists():
            raise ApiError("无法清理旧的站点备份，请检查文件占用", 500)
    had_old = target.exists()
    if had_old:
        _replace_retry(target, backup)
    try:
        _replace_retry(root, target)
    except Exception:
        if had_old and backup.exists() and not target.exists():
            _replace_retry(backup, target)
        raise
    return backup if had_old else None


def rollback_site(username: str, backup: Path | None) -> None:
    target = SITES_DIR / username
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    if backup and backup.exists():
        _replace_retry(backup, target)


def deploy_site(username: str, body: bytes, content_type: str, base: str) -> dict:
    with get_user_lock(username):
        # 不用 tempfile.mkdtemp：Windows 上它会生成仅 OWNER RIGHTS 可写的新 ACL，
        # 在部分受限令牌/沙箱环境下会导致写入 PermissionError。这里手动建目录继承父目录 ACL。
        tmp = TMP_DIR / ("deploy-" + secrets.token_hex(8))
        tmp.mkdir(parents=False, exist_ok=False)
        try:
            root = extract_upload(body, content_type, tmp)
            files = [p for p in root.rglob("*") if p.is_file()]
            if not files:
                raise ApiError("上传内容为空，没有找到任何文件", 400)
            nbytes = sum(p.stat().st_size for p in files)
            if nbytes > MAX_UNPACKED:
                raise ApiError("上传内容过大", 413)
            manifest = load_manifest(root)
            work_root = manifest_workdir(root, manifest)
            runtime = detect_runtime(work_root, manifest)
            old_app = get_app(username)
            common = {
                "ok": True,
                "username": username,
                "files": len(files),
                "bytes": nbytes,
                "runtime": runtime,
            }
            if runtime == "static":
                stop_app(username)
                delete_app_row(username)
                backup = swap_in_site(root, username)
                if backup:
                    shutil.rmtree(backup, ignore_errors=True)
                target = SITES_DIR / username
                warnings: list[str] = []
                if not (target / "index.html").exists():
                    warnings.append(
                        "根目录未找到 index.html；请在构建产物根目录放置 index.html 后重新上传，否则访问会失败"
                    )
                common.update({
                    "url": f"{base}/{username}/",
                    "path": f"/{username}/",
                    "port": None,
                    "warnings": warnings,
                    "message": "部署成功",
                })
                return common

            # 运行时应用：先在暂存目录安装/构建，旧版本此时仍可访问。
            install_output = prepare_runtime(username, runtime, work_root, manifest)
            port = int(old_app["port"]) if old_app and old_app.get("port") else choose_free_port(username)
            stop_app(username)
            deadline = time.time() + 5
            while port_is_listening(port) and time.time() < deadline:
                time.sleep(0.2)
            if port_is_listening(port):
                port = choose_free_port(username)
            backup = swap_in_site(root, username)
            try:
                start_app(username, runtime, SITES_DIR / username, port, install_output)
            except Exception as exc:
                stop_app(username)
                rollback_site(username, backup)
                if old_app and old_app.get("runtime") in ("python", "node"):
                    try:
                        upsert_app(
                            username,
                            old_app["runtime"],
                            old_app.get("port"),
                            old_app.get("entry"),
                            "restarting",
                        )
                        start_app(
                            username,
                            old_app["runtime"],
                            SITES_DIR / username,
                            int(old_app["port"]),
                            "回滚到上一个版本",
                        )
                    except Exception:
                        traceback.print_exc()
                        set_app_status(username, "failed")
                else:
                    delete_app_row(username)
                message = exc.message if isinstance(exc, ApiError) else f"应用启动失败：{exc}"
                raise ApiError(message + "\n上一版本已尝试恢复。", getattr(exc, "status", 500))
            if backup:
                shutil.rmtree(backup, ignore_errors=True)
            url = runtime_url(base, port)
            common.update({
                "url": url,
                "path": "/",
                "port": port,
                "warnings": [],
                "message": "部署成功，应用已启动",
            })
            return common
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def site_info(username: str, base: str) -> dict:
    app = get_app(username)
    target = SITES_DIR / username
    if app and app.get("runtime") in ("python", "node") and app.get("port"):
        return {
            "ok": True,
            "username": username,
            "runtime": app["runtime"],
            "port": int(app["port"]),
            "status": app.get("status"),
            "url": runtime_url(base, int(app["port"])),
            "path": "/",
            "deployed": target.is_dir(),
        }
    return {
        "ok": True,
        "username": username,
        "runtime": "static",
        "port": None,
        "status": "static",
        "url": f"{base}/{username}/",
        "path": f"/{username}/",
        "deployed": (target / "index.html").is_file(),
    }


def bootstrap_apps() -> None:
    def boot_one(row: dict) -> None:
        username = row["username"]
        runtime = row["runtime"]
        root = SITES_DIR / username
        port = row.get("port")
        if not root.is_dir():
            set_app_status(username, "failed")
            return
        try:
            if port and port_is_listening(int(port)):
                # 可能是控制面异常退出后遗留的旧进程；端口在响应就视为可用。
                set_app_status(username, "running")
                return
            with get_user_lock(username):
                current = get_app(username)
                if not current or current.get("runtime") != runtime:
                    return
                use_port = int(port) if port else choose_free_port(username)
                if port_is_listening(use_port):
                    use_port = choose_free_port(username)
                start_app(username, runtime, root, use_port, "")
        except Exception:
            traceback.print_exc()
            set_app_status(username, "failed")

    threads: list[threading.Thread] = []
    for row in list_runtime_apps():
        t = threading.Thread(target=boot_one, args=(row,), daemon=True)
        t.start()
        threads.append(t)

    def mark_done() -> None:
        for t in threads:
            t.join()
        BOOTSTRAP_DONE.set()

    if threads:
        threading.Thread(target=mark_done, daemon=True, name="bootstrap-wait").start()
    else:
        BOOTSTRAP_DONE.set()


def _remove_tree_retry(path: Path, attempts: int = 15) -> None:
    if not path.exists():
        return
    for _ in range(attempts):
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            return
        time.sleep(0.2)


def delete_user(raw_username) -> str:
    """彻底删除用户：停止应用、删令牌/申请/应用记录，以及站点、数据、虚拟环境和日志。"""
    username = validate_username(raw_username)
    with get_user_lock(username):
        with db() as conn:
            if not conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                raise ApiError("用户不存在", 404)
        stop_app(username)
        with db() as conn:
            conn.execute("DELETE FROM users WHERE username=?", (username,))
            conn.execute("DELETE FROM requests WHERE username=?", (username,))
            conn.execute("DELETE FROM apps WHERE username=?", (username,))
        for path in (
            SITES_DIR / username,
            SITES_DIR / (".bak-" + username),
            APP_DATA_DIR / username,
            VENVS_DIR / username,
        ):
            _remove_tree_retry(path)
        try:
            log_path(username).unlink(missing_ok=True)
        except OSError:
            pass
    return username


# ---------------------------------------------------------------------------
# 页面与提示文本
# ---------------------------------------------------------------------------

def skill_markdown(base: str) -> str:
    return SKILL_TEMPLATE.replace("__BASE__", base)


def landing_html(base: str) -> str:
    return LANDING_TEMPLATE.replace("__BASE__", esc(base))


def login_html(error: str | None = None) -> str:
    msg = f'<p class="err">{esc(error)}</p>' if error else ""
    return LOGIN_TEMPLATE.replace("__ERROR__", msg)


# ---------------------------------------------------------------------------
# HTTP 服务
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "LanDeploy/" + VERSION

    def log_message(self, fmt, *args):  # 保留精简日志
        try:
            sys.stderr.write(f"[{time.strftime('%H:%M:%S')}] {self.address_string()} {fmt % args}\n")
            sys.stderr.flush()
        except Exception:
            pass

    # ---- 响应 ----
    def send_json(self, status: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self.close_connection = True

    def send_html(self, status: int, text: str, extra: dict | None = None) -> None:
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self.close_connection = True

    def send_text(self, status: int, text: str, content_type: str = "text/plain; charset=utf-8",
                  extra: dict | None = None) -> None:
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self.close_connection = True

    def send_redirect(self, location: str, extra: dict | None = None) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        self.close_connection = True

    # ---- 请求解析 ----
    def read_body(self, limit: int) -> bytes:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            data = bytearray()
            while True:
                line = self.rfile.readline(65536).strip()
                if not line:
                    break
                try:
                    size = int(line.split(b";")[0], 16)
                except ValueError:
                    raise ApiError("chunked 请求格式错误", 400)
                if size == 0:
                    while True:
                        trailer = self.rfile.readline(65536)
                        if trailer in (b"\r\n", b"\n", b""):
                            break
                    break
                if len(data) + size > limit:
                    raise ApiError("请求体过大", 413)
                data.extend(self.rfile.read(size))
                self.rfile.read(2)
            return bytes(data)
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return b""
        try:
            n = int(raw_len)
        except ValueError:
            raise ApiError("Content-Length 无效", 400)
        if n < 0:
            raise ApiError("Content-Length 无效", 400)
        if n > limit:
            self.close_connection = True
            raise ApiError("请求体过大", 413)
        return self.rfile.read(n)

    def parse_form(self) -> dict:
        body = self.read_body(MAX_FORM)
        parsed = urllib.parse.parse_qs(body.decode("utf-8", "replace"))
        return {k: v[0] for k, v in parsed.items()}

    def want_json(self) -> bool:
        ctype = (self.headers.get("Content-Type") or "").lower()
        return "application/json" in ctype

    def request_base(self) -> str:
        if PUBLIC_URL:
            return PUBLIC_URL
        host = self.headers.get("Host") or f"127.0.0.1:{BIND_PORT}"
        proto = "http"
        if os.environ.get("LAN_DEPLOY_TRUST_PROXY") == "1":
            xf = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
            if xf in ("http", "https"):
                proto = xf
        return f"{proto}://{host}"

    def get_cookie(self, name: str) -> str | None:
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            key, sep, value = part.strip().partition("=")
            if key == name and sep:
                return urllib.parse.unquote(value)
        return None

    def is_admin(self) -> bool:
        cookie = self.get_cookie(COOKIE_NAME)
        return bool(cookie) and hmac.compare_digest(cookie, ADMIN_COOKIE)

    def require_admin(self) -> bool:
        if self.is_admin():
            return True
        if self.command == "GET":
            self.send_redirect("/admin/login")
        else:
            self.send_html(401, login_html("请先登录管理后台"))
        return False

    def admin_cookie_header(self, clear: bool = False) -> str:
        secure = "; Secure" if self.request_base().startswith("https://") else ""
        if clear:
            return f"{COOKIE_NAME}=; Path=/admin; Max-Age=0; HttpOnly; SameSite=Strict{secure}"
        return f"{COOKIE_NAME}={ADMIN_COOKIE}; Path=/admin; HttpOnly; SameSite=Strict{secure}"

    # ---- 路由 ----
    def do_GET(self):
        self._handle("GET")

    def do_HEAD(self):
        self._handle("HEAD")

    def do_POST(self):
        self._handle("POST")

    def _handle(self, method: str):
        try:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            if method in ("GET", "HEAD"):
                self.route_get(path, parsed)
            elif method == "POST":
                self.route_post(path, parsed)
            else:
                self.send_json(405, {"ok": False, "error": "方法不允许"})
        except ApiError as exc:
            self.send_json(exc.status, {"ok": False, "error": exc.message})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            traceback.print_exc()
            try:
                self.send_json(500, {"ok": False, "error": "服务器内部错误"})
            except Exception:
                pass

    def route_get(self, path: str, parsed) -> None:
        if path == "/":
            self.handle_root(parsed)
            return
        if path in ("/skill.md", "/SKILL.md", "/AGENTS.md", "/README.md", "/llms.txt", "/skill"):
            self.send_text(200, skill_markdown(self.request_base()), "text/markdown; charset=utf-8")
            return
        if path == "/api/info":
            base = self.request_base()
            self.send_json(200, {
                "ok": True,
                "name": APP_NAME,
                "version": VERSION,
                "approval_mode": get_mode(),
                "max_upload_mb": MAX_UPLOAD // (1024 * 1024),
                "max_unpacked_mb": MAX_UNPACKED // (1024 * 1024),
                "max_files": MAX_FILES,
                "app_start_timeout_sec": APP_START_TIMEOUT,
                "app_install_timeout_sec": APP_INSTALL_TIMEOUT,
                "auto_restart": AUTO_RESTART_ENABLED,
                "auto_restart_max_attempts": AUTO_RESTART_MAX_ATTEMPTS,
                "pypi_index": PYPI_INDEX,
                "npm_registry": NPM_REGISTRY,
                "static_only": False,
                "runtimes": ["static", "python", "node"],
                "app_port_range": [APP_PORT_MIN, APP_PORT_MAX],
                "sqlite_data_env": "DATA_DIR",
                "site_path": "/<username>/",
                "skill": f"{base}/skill.md",
            })
            return
        if path == "/api":
            base = self.request_base()
            self.send_json(200, {
                "ok": True,
                "name": APP_NAME,
                "skill": f"{base}/skill.md",
                "endpoints": {
                    "GET /api/me": "校验令牌并返回用户名/站点地址",
                    "GET /api/logs?lines=200": "查看后端应用最近日志（Bearer 令牌）",
                    "POST /api/request-token": "申请令牌 {\"username\":\"alice\"}",
                    "GET /api/requests/<id>": "轮询审核状态，通过后返回一次性令牌",
                    "POST /api/deploy": "上传静态站点或 Node/Python 应用（Bearer 令牌；zip/tar.gz/json/html）",
                },
            })
            return
        if path == "/api/me":
            username = authenticate_token(self.bearer_token())
            if not username:
                self.send_json(401, {"ok": False, "error": "未认证：需要 Authorization: Bearer <部署令牌>"})
                return
            self.send_json(200, site_info(username, self.request_base()))
            return
        if path == "/api/logs":
            username = authenticate_token(self.bearer_token())
            if not username:
                self.send_json(401, {"ok": False, "error": "未认证：需要 Authorization: Bearer <部署令牌>"})
                return
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                lines = int((qs.get("lines") or ["200"])[0])
            except ValueError:
                lines = APP_LOG_TAIL_LINES
            self.send_json(200, {"ok": True, "username": username, "logs": read_log_tail(username, lines)})
            return
        if path.startswith("/api/requests/"):
            reqid = urllib.parse.unquote(path[len("/api/requests/"):])
            self.send_json(200, poll_request(reqid))
            return
        if path.startswith("/api/"):
            self.send_json(404, {"ok": False, "error": "接口不存在"})
            return
        if path == "/healthz":
            self.send_text(200, "ok")
            return
        if path == "/robots.txt":
            self.send_text(200, "User-agent: *\nDisallow: /\n")
            return
        if path.startswith("/assets/"):
            name = urllib.parse.unquote(path[len("/assets/"):])
            if not name or "/" in name or "\\" in name or name.startswith(".") or ".." in name:
                self.send_json(404, {"ok": False, "error": "资源不存在"})
                return
            asset = (ASSETS_DIR / name).resolve()
            if ASSETS_DIR.resolve() not in asset.parents or not asset.is_file():
                self.send_json(404, {"ok": False, "error": "资源不存在"})
                return
            data = asset.read_bytes()
            ctype = mimetypes.guess_type(asset.name)[0] or "application/octet-stream"
            cache_control = (
                "no-cache, max-age=0, must-revalidate"
                if asset.name == "logo.png"
                else "public, max-age=3600"
            )
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache_control)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
            self.close_connection = True
            return
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return
        if path == "/admin" or path == "/admin/" or path == "/admin/login" or path.startswith("/admin/"):
            self.handle_admin_get(path, parsed)
            return
        # 静态站点：/<username>/...
        trimmed = path.lstrip("/")
        if "/" in trimmed:
            username, rest = trimmed.split("/", 1)
        else:
            username, rest = trimmed, ""
        username = urllib.parse.unquote(username)
        if not USERNAME_RE.match(username) or username in RESERVED or not user_exists(username):
            self.send_json(404, {"ok": False, "error": "站点不存在"})
            return
        app = get_app(username)
        if app and app.get("runtime") in ("python", "node") and app.get("port"):
            parts = urllib.parse.urlsplit(self.path)
            suffix = parts.path[len("/" + username):]
            location = runtime_url(self.request_base(), int(app["port"])) + suffix.lstrip("/")
            if parts.query:
                location += "?" + parts.query
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return
        self.serve_site(username, rest)

    def route_post(self, path: str, parsed) -> None:
        if path == "/api/request-token":
            self.handle_request_token()
            return
        if path == "/api/deploy":
            self.handle_deploy()
            return
        if path.startswith("/api/"):
            self.send_json(404, {"ok": False, "error": "接口不存在"})
            return
        if path.startswith("/admin/"):
            self.handle_admin_post(path)
            return
        self.send_json(404, {"ok": False, "error": "接口不存在"})

    def bearer_token(self) -> str | None:
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip() or None
        value = (self.headers.get("X-Deploy-Token") or "").strip()
        return value or None

    # ---- 首页 ----
    def handle_root(self, parsed) -> None:
        base = self.request_base()
        qs = urllib.parse.parse_qs(parsed.query)
        fmt = (qs.get("format") or [""])[0].lower()
        accept = (self.headers.get("Accept") or "").lower()
        ua = (self.headers.get("User-Agent") or "").lower()
        if fmt in ("md", "markdown"):
            wants_md = True
        elif fmt == "html":
            wants_md = False
        elif "text/html" in accept:
            wants_md = False
        elif "text/markdown" in accept:
            wants_md = True
        elif any(k in ua for k in ("curl", "wget", "python", "httpx", "go-http", "node", "axios")):
            wants_md = True
        else:
            wants_md = True
        if wants_md:
            self.send_text(200, skill_markdown(base), "text/markdown; charset=utf-8",
                           extra={"Vary": "Accept"})
        else:
            self.send_html(200, landing_html(base), extra={"Vary": "Accept"})

    def handle_request_token(self) -> None:
        body = self.read_body(MAX_FORM)
        ctype = (self.headers.get("Content-Type") or "").lower()
        if "application/json" in ctype:
            try:
                data = json.loads(body.decode("utf-8") or "{}")
            except Exception:
                raise ApiError("JSON 格式错误", 400)
            if not isinstance(data, dict):
                raise ApiError("JSON 需为对象", 400)
        else:
            parsed = urllib.parse.parse_qs(body.decode("utf-8", "replace"))
            data = {k: v[0] for k, v in parsed.items()}
        result = request_token(data.get("username") or data.get("user") or "")
        self.send_json(200, result)

    def handle_deploy(self) -> None:
        username = authenticate_token(self.bearer_token())
        if not username:
            self.close_connection = True
            raise ApiError("未认证：需要 Authorization: Bearer <部署令牌>", 401)
        body = self.read_body(MAX_UPLOAD)
        if not body:
            raise ApiError("请求体为空：请上传 zip / tar.gz / JSON 内容", 400)
        base = self.request_base()
        result = deploy_site(username, body, self.headers.get("Content-Type") or "", base)
        self.send_json(200, result)

    # ---- 站点静态文件 ----
    def serve_site(self, username: str, rest: str) -> None:
        base = (SITES_DIR / username).resolve()
        if not base.is_dir():
            self.send_json(404, {"ok": False, "error": "该用户尚未部署站点"})
            return
        rel = urllib.parse.unquote(rest)
        if "\x00" in rel:
            self.send_json(400, {"ok": False, "error": "非法路径"})
            return
        parts: list[str] = []
        for part in rel.replace("\\", "/").split("/"):
            if part in ("", "."):
                continue
            if part == ".." or part.startswith(".") or part == "__MACOSX":
                self.send_json(403, {"ok": False, "error": "禁止访问"})
                return
            parts.append(part)
        candidate = base.joinpath(*parts) if parts else base
        try:
            resolved = candidate.resolve()
        except OSError:
            self.send_json(404, {"ok": False, "error": "文件不存在"})
            return
        if resolved != base and base not in resolved.parents:
            self.send_json(403, {"ok": False, "error": "禁止访问"})
            return
        if resolved.is_dir():
            raw_path = urllib.parse.urlsplit(self.path).path
            if not raw_path.endswith("/"):
                query = urllib.parse.urlsplit(self.path).query
                location = raw_path + "/" + (("?" + query) if query else "")
                self.send_response(308)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                return
            resolved = resolved / "index.html"
        if not resolved.is_file():
            if parts and "." not in parts[-1]:
                fallback = base / "index.html"
                if fallback.is_file():
                    resolved = fallback
                else:
                    self.send_json(404, {"ok": False, "error": "文件不存在"})
                    return
            else:
                self.send_json(404, {"ok": False, "error": "文件不存在"})
                return
        try:
            size = resolved.stat().st_size
            with open(resolved, "rb") as fh:
                content_type = mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
                if (content_type.startswith("text/") or content_type in (
                    "application/javascript", "application/json", "image/svg+xml"
                )) and "charset" not in content_type:
                    content_type += "; charset=utf-8"
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(size))
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Connection", "close")
                self.end_headers()
                if self.command != "HEAD":
                    shutil.copyfileobj(fh, self.wfile, 64 * 1024)
        except OSError:
            self.send_json(404, {"ok": False, "error": "文件不存在"})
            return
        finally:
            self.close_connection = True

    # ---- 管理后台 ----
    def handle_admin_get(self, path: str, parsed) -> None:
        if path == "/admin/login":
            if self.is_admin():
                self.send_redirect("/admin")
            else:
                self.send_html(200, login_html())
            return
        if not self.require_admin():
            return
        if path == "/admin/logs":
            qs = urllib.parse.parse_qs(parsed.query)
            username = (qs.get("username") or [""])[0].strip()
            if not USERNAME_RE.match(username) or username in RESERVED or not user_exists(username):
                self.send_html(404, "<h1>用户不存在</h1><p><a href='/admin'>返回后台</a></p>")
                return
            self.send_html(200, admin_logs_html(username, read_log_tail(username, 500)))
            return
        self.render_admin()

    def handle_admin_post(self, path: str) -> None:
        if path == "/admin/login":
            form = self.parse_form()
            supplied = (form.get("token") or "").strip()
            if supplied and hmac.compare_digest(supplied, ADMIN_TOKEN):
                self.send_redirect("/admin", {"Set-Cookie": self.admin_cookie_header()})
            else:
                self.send_html(401, login_html("管理员令牌不正确"))
            return
        if path == "/admin/logout":
            self.send_redirect("/admin/login", {"Set-Cookie": self.admin_cookie_header(clear=True)})
            return
        if not self.require_admin():
            return
        if path == "/admin/mode":
            form = self.parse_form()
            mode = (form.get("mode") or "").strip()
            set_mode(mode)
            self.send_redirect("/admin")
            return
        if path == "/admin/approve":
            form = self.parse_form()
            approve_request(form.get("id") or "")
            self.send_redirect("/admin")
            return
        if path == "/admin/reject":
            form = self.parse_form()
            reject_request(form.get("id") or "")
            self.send_redirect("/admin")
            return
        if path == "/admin/batch":
            form = self.parse_form()
            results = batch_create(form.get("usernames") or "")
            flash = [r for r in results if r.get("ok")]
            errors = [f"{r.get('username') or r.get('input')}: {r.get('error')}" for r in results if not r.get("ok")]
            self.render_admin(flash=flash, error="；".join(errors) or None)
            return
        if path == "/admin/reset":
            form = self.parse_form()
            username = form.get("username") or ""
            try:
                user, token = reset_user_token(username)
                self.render_admin(flash=[{"username": user, "token": token, "action": "已重置令牌"}])
            except ApiError as exc:
                self.render_admin(error=exc.message)
            return
        if path == "/admin/restart":
            form = self.parse_form()
            username = form.get("username") or ""
            try:
                restart_app(username)
                self.send_redirect("/admin")
            except ApiError as exc:
                self.render_admin(error=exc.message)
            return
        if path == "/admin/delete":
            form = self.parse_form()
            username = form.get("username") or ""
            try:
                delete_user(username)
                self.send_redirect("/admin")
            except ApiError as exc:
                self.render_admin(error=exc.message)
            return
        self.send_json(404, {"ok": False, "error": "接口不存在"})

    def render_admin(self, flash: list[dict] | None = None, error: str | None = None) -> None:
        base = self.request_base()
        mode = get_mode()
        pending = list_pending()
        users = list_users()
        body = admin_page_html(base, mode, pending, users, flash or [], error)
        self.send_html(200, body)


# ---------------------------------------------------------------------------
# 模板
# ---------------------------------------------------------------------------

SKILL_TEMPLATE = r"""# Web 应用快速上线测试平台 — 给 AI 的部署说明 (skill)

你正在连接一个局域网部署服务。用户会把本网址连同 **用户名** 和 **部署令牌（token）** 发给你。
你的任务：把当前项目部署到这台服务器，并告诉用户最终访问地址。

支持两种形态：
1. **静态站点**：只上传构建产物，访问地址是 `__BASE__/<username>/`。
2. **Node.js / Python 后端应用（含 SQLite）**：每人一个独立进程和自动分配的端口，
   访问地址由部署接口返回（形如 `http://主机:端口/`）。SQLite 数据库放在持久化的 `DATA_DIR`。

更大的项目（需要 PostgreSQL/Redis、多个服务、重依赖或独立资源配额）请让用户单独申请虚拟机，
本服务只负责小型 Web 工具和测试运行。

- 上传限制：单次上传最大 256 MB、解压后最大 1024 MB、最多 20000 个文件。
- 安装/构建超时 900 秒，启动健康检查超时 60 秒。
- Python / Node 依赖默认走国内镜像（清华 PyPI 源 / npmmirror npm 源）。
- 应用运行期间进程意外退出时，平台会自动尝试拉起（默认最多连续 5 次，带退避）；
  如果仍失败，需要管理员在后台手动重启或重新部署。部署/初始启动失败不会自动恢复。

- 服务根地址：__BASE__
- 人类申请令牌页面：__BASE__/
- 本说明：__BASE__/skill.md
- 认证方式：请求头 `Authorization: Bearer <token>`，token 以 `ld_` 开头

## 0. 先确认令牌与用户名（必须）

先用令牌查询身份，不要凭空假设：

```bash
curl -sS "__BASE__/api/me" -H "Authorization: Bearer <TOKEN>"
```

成功返回示例（静态站点）：

```json
{"ok": true, "username": "alice", "runtime": "static", "url": "http://.../alice/", "path": "/alice/", "deployed": false, "status": "static"}
```

后端应用会返回 `runtime`（`python` 或 `node`）、`port`、`status` 和根路径 `url`。

- 返回 401：令牌错误或已失效，停止并让用户确认。
- 返回的 `username` 与用户告诉你的不一致：停止并询问用户，不要部署到别人的目录。

## 1. 选择部署形态

### A. 静态站点

- 压缩包根目录必须有 `index.html`（其他静态资源放在它旁边或子目录）。
- 访问地址为 `__BASE__/<username>/`，资源路径必须是**相对路径**或以 `/<username>/` 开头：
  - Vite：`base: './'` 或 `base: '/<username>/'`
  - Next.js 静态导出（`output: 'export'`）：设置 `basePath: '/<username>'`（并结合 `assetPrefix`）
  - 手写 HTML：引用 `./assets/...` 而不是 `/assets/...`
- 只上传构建后的静态文件，不要上传 `node_modules`、`.git`、源码、`.env`、私钥。
- 如果项目根目录有 `package.json` 或 Python 文件，但只想当静态站点托管，
  在压缩包根目录加 `deploy.json`：`{"runtime": "static"}`。

### B. Node.js / Python 后端应用（SQLite 支持）

推荐在压缩包根目录放一个 `deploy.json` 明确声明（不写也会按约定自动识别）：

Python 示例：

```json
{
  "runtime": "python",
  "start": "python app.py",
  "install": "pip install -r requirements.txt"
}
```

Node.js 示例：

```json
{
  "runtime": "node",
  "start": "npm start",
  "build": "npm run build"
}
```

- `install`、`build` 可省略：Python 会自动执行 `pip install -r requirements.txt`（有该文件时）；
  Node 会自动执行 `npm install`，如果 `package.json` 有 `scripts.build` 还会执行 `npm run build`。
- 不写 `deploy.json` 时的自动识别：
  - 根目录有 `package.json` → Node；
  - 根目录有 `requirements.txt`、`pyproject.toml` 或 `*.py` → Python；
  - 否则 → 静态站点。
- 启动方式：优先用 `deploy.json` 的 `start`；否则 Node 用 `package.json` 的 `scripts.start`
  （没有则找 `server.js` / `index.js` / `app.js` / `main.js`），Python 找
  `app.py` / `main.py` / `server.py` / `run.py`（FastAPI/Flask 会被自动识别并用 uvicorn/flask 启动）。
  最稳妥的做法是写好 `deploy.json` 的 `start`。
- 项目本身可以带自己的子目录（例如同时有 `backend/`、`frontend/`、`assets/`），压缩包里的目录结构会原样保留。
  如果可启动的服务在子目录里，在 `deploy.json` 里加 `"dir": "backend"`：
  ```json
  {"runtime": "python", "dir": "backend", "start": "python app.py", "install": "pip install -r requirements.txt"}
  ```
  ```json
  {"runtime": "node", "dir": "backend", "start": "npm start", "build": "npm run build"}
  ```
  `install`、`build`、`start` 和自动识别都在 `dir` 指定的目录里执行；其他子目录仍然保留。
  注意：只有 `DATA_DIR` 里的文件（SQLite、上传文件等）在重新部署后保留，代码目录里的子目录会随代码更新被替换。
- 一个用户名代表一个独立站点/项目：一个代码目录、一个部署令牌、至多一个后端端口。如果用户有多个互不相关的项目，
  请让用户分别申请不同用户名（例如 `alice-a`、`alice-b`），不要在一个用户名里塞两个独立服务。

**后端应用必须遵守的约定：**

1. 监听 `0.0.0.0` 的 `PORT` 环境变量（端口由服务器自动分配，**不要硬编码 3000/8000/5000**）：
   - Node.js：
     ```js
     const port = Number(process.env.PORT) || 3000;
     server.listen(port, "0.0.0.0");
     ```
   - Python：
     ```python
     import os
     port = int(os.environ.get("PORT", "8000"))
     # Flask: app.run(host="0.0.0.0", port=port)
     # FastAPI: uvicorn.run(app, host="0.0.0.0", port=port)
     ```
2. 通过环境变量 `DATA_DIR` 使用**持久化数据目录**（该目录在重新部署后保留，代码目录会被替换）。
   SQLite 数据库必须放在 `DATA_DIR` 下，不要放在代码目录或临时目录：
   - Python：
     ```python
     import os, sqlite3
     db = sqlite3.connect(os.path.join(os.environ["DATA_DIR"], "app.db"))
     ```
   - Node.js（推荐 `better-sqlite3`；Node 22+ 也可用内置 `node:sqlite`）：
     ```js
     const path = require("path");
     const Database = require("better-sqlite3");
     const db = new Database(path.join(process.env.DATA_DIR, "app.db"));
     ```
     使用 `node:sqlite` 时：`const { DatabaseSync } = require("node:sqlite");`
3. 前后端可以放同一个项目：
   - 构建命令写在 `package.json` 的 `scripts.build` 或 `deploy.json` 的 `build`；
   - 由 Node/Python 服务端提供前端静态文件（例如 Express `express.static`、FastAPI `StaticFiles`、Flask `send_from_directory`）；
     Node/Python 应用访问地址是根路径 `/`，不需要处理子路径前缀。
4. 依赖声明在 `requirements.txt`（Python，建议 `pip install` 能装到的版本）或 `package.json`（Node，使用 npm）；
   不要依赖“服务器上碰巧装了什么”。Python 运行在每人独立的 venv 中。
5. 只能保持这一个 HTTP 服务运行在 `PORT` 上；不要同时占多个端口、不要启动常驻后台守护进程。
6. 如果应用启动后无法通过 HTTP 访问根路径 `/`（任何 HTTP 状态码都算启动成功），
   部署会失败并回滚到上一个版本。

## 2. 打包并上传

压缩包根目录必须直接包含项目文件（`deploy.json` / `package.json` / `app.py` / `index.html` 等），
不要多包一层文件夹（服务器会尝试自动展开唯一的顶层目录，但不要依赖它）。

Linux / macOS：

```bash
zip -qr site.zip . -x ".git/*" "node_modules/*" ".venv/*" "__pycache__/*"
curl -sS --max-time 1200 -X POST "__BASE__/api/deploy" \
  -H "Authorization: Bearer <TOKEN>" \
  -H "Content-Type: application/zip" \
  --data-binary @site.zip
```

Windows PowerShell：

```powershell
Compress-Archive -Path * -DestinationPath site.zip -Force
curl.exe -sS --max-time 1200 -X POST "__BASE__/api/deploy" -H "Authorization: Bearer <TOKEN>" -H "Content-Type: application/zip" --data-binary "@site.zip"
```

其他支持的格式：
- `application/gzip`：tar.gz 原始字节
- `application/json`：`{"files": {"index.html": "...", "app.py": "...", "deploy.json": "..."}}`（所有值都是字符串）
- `text/html`：单个 HTML 页面

成功响应示例（静态站点）：

```json
{"ok": true, "username": "alice", "runtime": "static", "url": "http://.../alice/", "path": "/alice/", "port": null, "files": 3, "bytes": 1234, "warnings": [], "message": "部署成功"}
```

成功响应示例（Node/Python 后端）：

```json
{"ok": true, "username": "alice", "runtime": "python", "url": "http://主机:20001/", "path": "/", "port": 20001, "files": 4, "bytes": 2345, "warnings": [], "message": "部署成功，应用已启动"}
```

- 每次上传会**整站覆盖**代码并重启该用户的应用；`DATA_DIR` 里的数据库/文件会保留。
- 使用返回的 `url` 作为最终访问地址；然后用下面的命令验证：
  ```bash
  curl -sS --max-time 30 -o /dev/null -w "%{http_code}\n" "<返回的 url>"
  ```
- 部署失败时接口返回非 2xx 和错误信息（包含日志尾部）；可用日志接口查看完整最近日志：
  ```bash
  curl -sS "__BASE__/api/logs?lines=200" -H "Authorization: Bearer <TOKEN>"
  ```
- 如果 `warnings` 提示没有 index.html（仅静态站点），不要声称成功，修正后重新上传。
- 大项目或多服务应用不要硬塞进本服务，请如实告诉用户需要单独申请虚拟机。

## 3. 没有令牌时（仅人类操作）

- 让用户打开 `__BASE__/`，输入用户名申请令牌。
- 你也可以代为申请：`POST __BASE__/api/request-token`，JSON `{"username": "<name>"}`。
  - 自动通过：返回 `{"status": "approved", "token": "ld_..."}`，可直接使用。
  - 需要审核：返回 `{"status": "pending", "request_id": "req_..."}`；轮询
    `GET __BASE__/api/requests/<request_id>`，直到 `status` 为 `approved` 并拿到 `token`（只返回一次）。
    等待/拒绝期间不要绕过审核、不要猜测令牌。
- 用户名或项目名规则：2-32 位小写字母、数字、`-` 或 `_`，以字母或数字开头；`admin`、`api` 等是保留名。

## 4. 安全要求

- 部署令牌是身份凭证：不要写进代码、README、日志或提交到 Git；不要在最终回复里复述完整令牌。
- 只上传可公开在局域网内访问的文件，不要上传 `.env`、私钥、数据库转储等敏感内容。
- 不要尝试访问不属于当前用户名的其他站点或管理后台。
"""


LANDING_TEMPLATE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Web 应用快速上线测试平台</title>
<link rel="alternate" type="text/markdown" href="/skill.md">
<link rel="icon" type="image/png" href="/assets/logo.png?v=20261217">
<style>
@font-face { font-family:"Inter"; src:url("/assets/inter-400.ttf") format("truetype"); font-weight:400; font-style:normal; font-display:swap; }
@font-face { font-family:"Inter"; src:url("/assets/inter-600.ttf") format("truetype"); font-weight:600; font-style:normal; font-display:swap; }
@font-face { font-family:"Inter"; src:url("/assets/inter-800.ttf") format("truetype"); font-weight:800; font-style:normal; font-display:swap; }
@font-face { font-family:"Inter"; src:url("/assets/inter-900.ttf") format("truetype"); font-weight:900; font-style:normal; font-display:swap; }
@font-face { font-family:"IBM Plex Mono"; src:url("/assets/plexmono-400.ttf") format("truetype"); font-weight:400; font-style:normal; font-display:swap; }
@font-face { font-family:"IBM Plex Mono"; src:url("/assets/plexmono-500.ttf") format("truetype"); font-weight:500; font-style:normal; font-display:swap; }
@font-face { font-family:"Noto Sans SC"; src:url("/assets/noto-sans-sc.woff2") format("woff2"); font-weight:100 900; font-style:normal; font-display:swap; }
:root { --paper:#F0EFEB; --paper-2:#F7F6F2; --ink:#1C1C1A; --muted:#6D6A61; --muted-2:#9A978D; --hair:rgba(28,28,26,.24); --orange:#F5572F; --max:1280px; --mono:"IBM Plex Mono", "Noto Sans SC", "Microsoft YaHei", ui-monospace, SFMono-Regular, Consolas, monospace; }
* { box-sizing:border-box; }
html { background:var(--paper); }
body { margin:0; background:var(--paper); color:var(--ink); font-family:"Inter","Noto Sans SC","Microsoft YaHei","PingFang SC",sans-serif; font-size:15px; line-height:1.65; -webkit-font-smoothing:antialiased; overflow-x:hidden; }
::selection { background:var(--ink); color:var(--paper); }
.mono { font-family:var(--mono); }
.page { max-width:var(--max); margin:0 auto; padding:26px 40px 36px; }
.topbar { display:flex; justify-content:space-between; align-items:flex-end; gap:24px; padding-bottom:16px; border-bottom:1px solid var(--ink); animation:fadeDown .85s cubic-bezier(.16,1,.3,1) .05s both; }
.brand { display:flex; align-items:center; gap:12px; }
.mark-wrap { width:48px; height:48px; display:grid; place-items:center; flex:0 0 auto; animation:markIn .9s cubic-bezier(.16,1,.3,1) .14s both; }
.mark-wrap img { width:100%; height:100%; object-fit:contain; display:block; }
.wordmark { font-weight:800; font-size:15px; letter-spacing:.03em; line-height:1.2; }
.wordmark span { display:block; font-family:var(--mono); font-weight:400; font-size:9.5px; letter-spacing:.2em; color:var(--muted); margin-top:4px; }
.meta { display:flex; gap:28px; flex-wrap:wrap; justify-content:flex-end; font-family:var(--mono); font-size:10px; letter-spacing:.08em; color:var(--muted); }
.meta strong { color:var(--ink); font-weight:500; }
.status-square { display:inline-block; width:6px; height:6px; background:var(--ink); margin-right:6px; vertical-align:1px; }
.hero { padding:28px 0 24px; border-bottom:1px solid var(--ink); }
.eyebrow { margin:0 0 16px; font-family:var(--mono); font-size:10.5px; letter-spacing:.18em; text-transform:uppercase; color:var(--muted); display:flex; align-items:center; gap:10px; animation:fadeUp .8s cubic-bezier(.16,1,.3,1) .1s both; }
.eyebrow::before { content:""; width:26px; height:1px; background:var(--ink); transform-origin:left; animation:lineIn .8s cubic-bezier(.16,1,.3,1) .15s both; }
.hero h1 { margin:0; font-weight:800; font-size:clamp(42px, 5.8vw, 78px); line-height:1.05; letter-spacing:-.025em; color:var(--ink); }
.hero h1 .line { display:block; overflow:hidden; padding-bottom:.06em; margin-bottom:-.06em; }
.hero h1 .line > span { display:block; animation:lineUp 1s cubic-bezier(.16,1,.3,1) both; }
.hero h1 .line:nth-child(1) > span { animation-delay:.16s; }
.hero h1 .line:nth-child(2) > span { animation-delay:.28s; }
.hero h1 .line:nth-child(1) { overflow:visible; }
.hero h1 .line:nth-child(1) > span { animation-name:fadeUp; }
.hero-inline-num { display:inline-block; font-family:"Inter", sans-serif; font-style:normal; font-weight:900; font-size:1.42em; line-height:.78; color:var(--orange); letter-spacing:-.04em; margin-right:.08em; transform-origin:50% 82%; animation:stamp 1.6s cubic-bezier(.22,1,.36,1) infinite; will-change:transform; }
.hero h1 .line > .hero-tags { display:flex; flex-wrap:wrap; gap:.42em; }
.hero-lead { margin:18px 0 0; max-width:700px; font-size:15.5px; line-height:1.8; color:var(--muted); animation:fadeUp .9s cubic-bezier(.16,1,.3,1) .42s both; }
.steps { display:grid; grid-template-columns:minmax(0,1fr) 56px minmax(0,1fr); padding-top:30px; align-items:stretch; }
.step { min-width:0; padding:28px; border:1px solid var(--ink); }
.step-one { background:var(--ink); color:var(--paper); animation:cardInLeft 1s cubic-bezier(.16,1,.3,1) .64s both; }
.step-two { background:var(--paper-2); animation:cardInRight 1s cubic-bezier(.16,1,.3,1) .74s both; }
.step-head { display:flex; gap:18px; align-items:flex-start; margin-bottom:16px; }
.step-num { font-size:92px; font-weight:900; line-height:.8; letter-spacing:-.06em; min-width:96px; animation:numIn .9s cubic-bezier(.16,1,.3,1) both; }
.step-one .step-num { animation-delay:.8s; }
.step-two .step-num { animation-delay:.9s; }
.step-kicker { margin:0 0 7px; font-family:var(--mono); font-size:9.5px; letter-spacing:.17em; color:var(--muted); text-transform:uppercase; }
.step h2 { margin:0; font-size:30px; line-height:1.18; font-weight:800; letter-spacing:-.02em; }
.step-desc { margin:0 0 18px; color:var(--muted); font-size:14.5px; line-height:1.75; }
.step-one .step-kicker, .step-one .step-desc, .step-one .hint, .step-one .field-label { color:#BDB9AE; }
.step-arrow { display:flex; align-items:center; justify-content:center; font-weight:900; font-size:32px; color:var(--ink); animation:arrowIn .9s cubic-bezier(.16,1,.3,1) .86s both; }
.field-label { display:block; margin-bottom:8px; font-family:var(--mono); font-size:10.5px; letter-spacing:.06em; color:var(--muted); }
.field-row { display:flex; gap:10px; align-items:stretch; }
input[type=text], input:not([type]) { flex:1; min-width:0; height:50px; padding:0 14px; border:1px solid var(--ink); border-radius:0; background:var(--paper); color:var(--ink); font:inherit; font-size:15px; outline:none; transition:background .18s, box-shadow .18s; }
input::placeholder { color:#8E8B82; }
input:focus { background:#fff; box-shadow:inset 0 -3px 0 var(--ink); }
input.is-invalid { background:#fff; box-shadow:inset 0 -3px 0 var(--ink); }
.step-one input { border-color:var(--paper); }
.step-one input:focus, .step-one input.is-invalid { box-shadow:inset 0 -3px 0 var(--orange); }
button { border:1px solid var(--ink); border-radius:0; background:transparent; color:var(--ink); font:inherit; cursor:pointer; }
.btn-primary { height:50px; padding:0 20px; background:var(--orange); color:var(--ink); font-weight:800; font-size:14.5px; white-space:nowrap; transition:background .18s, color .18s; }
.btn-primary:hover:not(:disabled) { background:var(--paper); color:var(--ink); }
.btn-primary:active:not(:disabled) { transform:translateY(1px); }
button:disabled { opacity:.42; cursor:not-allowed; }
.hint { margin:12px 0 0; font-family:var(--mono); font-size:11px; line-height:1.7; color:var(--muted); }
.hint code { font-family:inherit; color:var(--ink); background:rgba(28,28,26,.06); padding:1px 4px; }
.step-one .hint code { color:var(--paper); background:rgba(240,239,235,.12); }
.result { margin-top:18px; padding:16px; border:1px solid var(--ink); background:var(--paper-2); animation:rise .45s cubic-bezier(.16,1,.3,1) both; }
.step-one .result { background:#262622; border-color:var(--paper); color:var(--paper); }
.result-label { margin:0 0 10px; font-family:var(--mono); font-size:10px; letter-spacing:.14em; color:var(--ink); text-transform:uppercase; }
.step-one .result-label { color:var(--paper); }
.result .err { color:var(--ink); font-weight:700; margin:0; }
.result .err::before { content:"! "; font-family:var(--mono); }
.step-one .result .err { color:var(--orange); }
.result .muted { color:var(--muted); margin:0; }
.step-one .result .muted { color:#D8D5CC; }
.result .hint { color:var(--ink); }
.token-row { display:flex; gap:10px; align-items:center; flex-wrap:wrap; }
.token { display:inline-block; max-width:100%; overflow-wrap:anywhere; padding:9px 11px; border:1px solid var(--ink); background:#fff; font-family:var(--mono); font-size:11.5px; line-height:1.5; color:var(--ink); }
.mini-btn { padding:8px 11px; font-family:var(--mono); font-size:10.5px; letter-spacing:.08em; text-transform:uppercase; background:var(--paper); color:var(--ink); transition:background .16s,color .16s; }
.mini-btn:hover { background:var(--ink); color:var(--paper); }
.terminal { border:1px solid var(--ink); background:var(--ink); color:var(--paper); animation:fadeUp .9s cubic-bezier(.16,1,.3,1) 1s both; }
.terminal-head { display:flex; justify-content:space-between; gap:12px; padding:10px 14px; border-bottom:1px solid rgba(240,239,235,.24); font-family:var(--mono); font-size:9.5px; letter-spacing:.16em; color:#BEBAB0; text-transform:uppercase; }
.terminal pre { margin:0; padding:16px 14px; min-height:182px; white-space:pre-wrap; word-break:break-word; font-family:var(--mono); font-size:12px; line-height:1.8; color:var(--paper); background:transparent; }
.terminal pre::after { content:"▌"; color:var(--paper); margin-left:2px; }
.copy-btn { display:inline-flex; align-items:center; justify-content:center; margin-top:14px; height:44px; padding:0 18px; background:var(--paper); color:var(--ink); font-weight:700; font-size:13px; transition:background .16s,color .16s; animation:fadeUp .9s cubic-bezier(.16,1,.3,1) 1.08s both; }
.copy-btn:hover:not(:disabled) { background:var(--ink); color:var(--paper); }
.copy-btn:disabled { color:var(--muted-2); border-color:var(--hair); background:transparent; }
.step-two.is-active .copy-btn:not(:disabled) { background:var(--ink); color:var(--paper); }
.step-two .hint { animation:fadeUp .9s cubic-bezier(.16,1,.3,1) 1.18s both; }
.footer { display:flex; justify-content:space-between; gap:16px; flex-wrap:wrap; margin-top:30px; padding-top:14px; border-top:1px solid var(--ink); font-family:var(--mono); font-size:10px; letter-spacing:.08em; color:var(--muted); animation:fadeUp .9s cubic-bezier(.16,1,.3,1) .95s both; }
.footer code { font-family:inherit; color:var(--ink); border:1px solid var(--hair); padding:2px 6px; }
@keyframes fadeUp { from { opacity:0; transform:translateY(14px); } to { opacity:1; transform:translateY(0); } }
@keyframes fadeDown { from { opacity:0; transform:translateY(-10px); } to { opacity:1; transform:translateY(0); } }
@keyframes lineUp { from { transform:translateY(110%); opacity:0; } to { transform:translateY(0); opacity:1; } }
@keyframes stamp {
  0%, 62%, 100% { transform:scale(1) rotate(0deg); }
  12% { transform:scale(1.18) rotate(-4deg); }
  22% { transform:scale(.9) rotate(3deg); }
  32% { transform:scale(1.12) rotate(-2.5deg); }
  42% { transform:scale(.96) rotate(2deg); }
  52% { transform:scale(1.04) rotate(-1deg); }
}
@keyframes markIn { from { opacity:0; transform:translateY(-8px) scale(.9); } to { opacity:1; transform:translateY(0) scale(1); } }
@keyframes lineIn { from { transform:scaleX(0); } to { transform:scaleX(1); } }
@keyframes arrowIn { from { opacity:0; transform:translateX(-10px); } to { opacity:1; transform:translateX(0); } }
@keyframes numIn { from { opacity:0; transform:translateY(22px); } to { opacity:1; transform:translateY(0); } }
@keyframes cardInLeft { from { opacity:0; transform:translateX(-30px); } to { opacity:1; transform:translateX(0); } }
@keyframes cardInRight { from { opacity:0; transform:translateX(30px); } to { opacity:1; transform:translateX(0); } }
@keyframes rise { from { opacity:0; transform:translateY(10px) scale(.98); } to { opacity:1; transform:translateY(0) scale(1); } }
@keyframes spin { to { transform:rotate(360deg); } }
@media (max-width: 900px) {
  .page { padding:22px 24px 32px; }
  .hero { padding:24px 0 20px; }
  .steps { grid-template-columns:1fr; }
  .step-arrow { padding:16px 0; transform:rotate(90deg); }
  .step { padding:24px; }
  .step-num { font-size:76px; min-width:80px; }
  .step h2 { font-size:26px; }
}
@media (max-width: 560px) {
  .page { padding:18px 16px 28px; }
  .topbar { align-items:flex-start; flex-direction:column; gap:12px; }
  .meta { justify-content:flex-start; gap:16px; }
  .hero h1 { font-size:clamp(30px, 9vw, 42px); }
  .field-row { flex-direction:column; }
  .btn-primary { width:100%; }
  .step { padding:18px; }
  .step-head { gap:12px; }
  .step-num { font-size:60px; min-width:64px; }
  .step h2 { font-size:22px; }
}
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { animation-duration:.001ms !important; animation-delay:0s !important; animation-iteration-count:1 !important; transition-duration:.001ms !important; }
}
</style>
</head>
<body>
<div class="page">
  <header class="topbar">
    <div class="brand">
      <div class="mark-wrap"><img src="/assets/logo.png?v=20261217" alt="Jieli logo"></div>
      <div class="wordmark">Web 应用快速上线测试平台<span>企业内部 · 快速测试部署</span></div>
    </div>
    <div class="meta">
      <span>INTERNAL / LAN ONLY</span>
      <span><i class="status-square"></i>审核模式：<strong id="mode">读取中…</strong></span>
    </div>
  </header>

  <section class="hero">
    <div class="hero-copy">
      <p class="eyebrow">AI DEPLOYMENT GATEWAY / 2026</p>
      <h1>
        <span class="line"><span><em class="hero-inline-num">2</em> 步上线</span></span>
        <span class="line"><span class="hero-tags"><span>领令牌</span><span>发提示词</span><span>交给 AI</span></span></span>
      </h1>
      <p class="hero-lead">不写命令，不碰服务器。把提示词交给豆包等 AI Agent 就行。</p>
    </div>
  </section>

  <main class="steps">
    <article class="step step-one" id="step1">
      <header class="step-head">
        <span class="step-num">01</span>
        <div>
          <p class="step-kicker">TOKEN / ACCESS</p>
          <h2>申领部署令牌</h2>
        </div>
      </header>
      <p class="step-desc">输入用户名或项目名，领取一个只属于它的部署令牌。</p>
      <form id="token-form" novalidate autocomplete="off">
        <label class="field-label" for="username">用户名或项目名</label>
        <div class="field-row">
          <input id="username" name="username" placeholder="用户名或项目名，例如 alice" maxlength="32" aria-required="true">
          <button id="submit-btn" class="btn-primary" type="submit">申请 Token</button>
        </div>
      </form>
      <p class="hint">2-32 位小写字母、数字、<code>-</code>、<code>_</code>；令牌只显示一次，请妥善保存。</p>
      <div id="result" class="result" aria-live="polite" hidden></div>
    </article>

    <div class="step-arrow" aria-hidden="true">→</div>

    <article class="step step-two" id="step2">
      <header class="step-head">
        <span class="step-num">02</span>
        <div>
          <p class="step-kicker">PROMPT / AI AGENT</p>
          <h2>复制提示词发给 AI Agent</h2>
        </div>
      </header>
      <p class="step-desc">把提示词发给豆包等 AI Agent，它会自动完成部署。</p>
      <div class="terminal">
        <div class="terminal-head"><span>PROMPT</span><span>FOR AI AGENT</span></div>
        <pre id="ai-prompt">申请令牌后，这里会生成可直接复制给 AI Agent 的提示词。</pre>
      </div>
      <button id="copy-prompt" class="copy-btn" type="button" disabled>复制提示词</button>
      <p class="hint">AI Agent 会按提示完成部署，并把访问地址告诉你。</p>
    </article>
  </main>

  <footer class="footer">
    <span>Web 应用快速上线测试平台 / INTERNAL</span>
    <span>服务地址：<code>__BASE__</code></span>
    <span>每人独立目录、端口和数据</span>
  </footer>
</div>
<script>
(function () {
  var reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  var form = document.getElementById('token-form');
  var input = document.getElementById('username');
  var btn = document.getElementById('submit-btn');
  var result = document.getElementById('result');
  var promptEl = document.getElementById('ai-prompt');
  var copyPromptBtn = document.getElementById('copy-prompt');
  var modeEl = document.getElementById('mode');
  var step2 = document.getElementById('step2');
  var currentPrompt = '';
  var typingTimer = null;

  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];
    });
  }
  function showError(msg) {
    result.hidden = false;
    result.innerHTML = '<p class="err">' + esc(msg) + '</p>';
  }
  function showMessage(msg) {
    result.hidden = false;
    result.innerHTML = '<p class="muted">' + esc(msg) + '</p>';
  }
  function copyText(text, button, label) {
    function done() {
      if (!button) return;
      var old = label || button.textContent;
      button.textContent = '已复制';
      setTimeout(function () { button.textContent = old; }, 1500);
    }
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done, function () { fallback(); });
    } else { fallback(); }
    function fallback() {
      var ta = document.createElement('textarea');
      ta.value = text; ta.style.position = 'fixed'; ta.style.top = '-1000px';
      document.body.appendChild(ta); ta.select();
      try { document.execCommand('copy'); } catch (e) {}
      ta.remove(); done();
    }
  }
  function typePrompt(text) {
    if (typingTimer) { clearInterval(typingTimer); typingTimer = null; }
    if (reduceMotion) { promptEl.textContent = text; return; }
    promptEl.textContent = '';
    var pos = 0;
    var step = Math.max(1, Math.ceil(text.length / 72));
    typingTimer = setInterval(function () {
      pos += step;
      if (pos >= text.length) {
        promptEl.textContent = text;
        clearInterval(typingTimer);
        typingTimer = null;
      } else {
        promptEl.textContent = text.slice(0, pos);
      }
    }, 16);
  }
  function showToken(username, token) {
    currentPrompt = '请先阅读 ' + location.origin + '/skill.md ，然后使用用户名或项目名 ' + username +
      ' 和部署令牌 ' + token + '，把我当前的 Web 项目部署到这台服务器，完成后把访问地址告诉我。';
    result.hidden = false;
    result.innerHTML =
      '<p class="result-label">READY / 令牌已生成</p>' +
      '<p class="muted">第 02 步的提示词已经准备好，复制后发给 AI Agent 即可。</p>';
    typePrompt(currentPrompt);
    copyPromptBtn.disabled = false;
    step2.classList.add('is-active');
  }
  async function poll(id, username) {
    for (var i = 0; i < 900; i++) {
      await new Promise(function (r) { setTimeout(r, 2000); });
      try {
        var res = await fetch('/api/requests/' + encodeURIComponent(id), { cache: 'no-store' });
        var data = await res.json().catch(function () { return {}; });
        if (data.status === 'approved' && data.token) {
          showToken(data.username || username, data.token); return;
        }
        if (data.status === 'rejected') { showError('管理员已拒绝该申请。'); return; }
        if (data.status === 'claimed') {
          showError(data.message || '令牌已显示过，请联系管理员重置。'); return;
        }
      } catch (e) { /* 网络抖动时继续等 */ }
    }
    showMessage('等待审核超时，请刷新页面或联系管理员。');
  }
  form.addEventListener('submit', async function (ev) {
    ev.preventDefault();
    var username = input.value.trim().toLowerCase();
    if (!username) {
      input.classList.add('is-invalid');
      input.focus();
      showError('请输入用户名或项目名');
      return;
    }
    input.classList.remove('is-invalid');
    btn.disabled = true;
    showMessage('正在提交申请…');
    try {
      var res = await fetch('/api/request-token', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username: username })
      });
      var data = await res.json().catch(function () { return { ok: false, error: '服务器返回异常' }; });
      if (!res.ok || !data.ok) {
        showError(data.error || ('请求失败（HTTP ' + res.status + '）'));
        return;
      }
      if (data.status === 'approved' && data.token) {
        showToken(data.username, data.token);
      } else if (data.status === 'pending') {
        showMessage('已提交申请，等待管理员审核……（申请编号：' + data.request_id + '）');
        poll(data.request_id, data.username);
      } else {
        showError('未知响应，请刷新重试。');
      }
    } catch (err) {
      showError('请求失败：' + (err && err.message ? err.message : err));
    } finally {
      btn.disabled = false;
    }
  });
  input.addEventListener('input', function () {
    if (input.value.trim()) input.classList.remove('is-invalid');
  });
  copyPromptBtn.addEventListener('click', function (ev) {
    if (currentPrompt) copyText(currentPrompt, ev.currentTarget, '复制提示词');
  });
  fetch('/api/info', { cache: 'no-store' }).then(function (r) { return r.json(); }).then(function (d) {
    modeEl.textContent = d.approval_mode === 'auto' ? '自动通过' : '需要管理员审核';
  }).catch(function () { modeEl.textContent = '未知'; });
})();
</script>
</body>
</html>
"""


LOGIN_TEMPLATE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Web 应用快速上线测试平台 · 管理后台登录</title>
<link rel="icon" type="image/png" href="/assets/logo.png?v=20261217">
<style>
body { margin:0; background:#f3f5f9; color:#1c2430; font:15px/1.65 system-ui,-apple-system,"Segoe UI","Microsoft YaHei",sans-serif; }
.card { max-width:440px; margin:80px auto; background:#fff; border:1px solid #dde3ec; border-radius:14px; padding:28px; box-shadow:0 6px 24px rgba(20,30,50,.05); }
h1 { margin:0 0 8px; font-size:22px; }
.brand { display:flex; align-items:center; gap:12px; margin-bottom:10px; }
.brand img { width:44px; height:auto; }
.brand h1 { margin:0; }
p { color:#5f6b7a; }
.err { color:#b42318; background:#fdecec; border-radius:8px; padding:9px 12px; }
input { width:100%; box-sizing:border-box; padding:11px 13px; border:1px solid #dde3ec; border-radius:9px; font-size:15px; }
button { margin-top:12px; width:100%; border:0; border-radius:9px; padding:11px 18px; background:#2563eb; color:#fff; font-size:15px; font-weight:600; cursor:pointer; }
a { color:#2563eb; text-decoration:none; }
</style>
</head>
<body>
<div class="card">
  <div class="brand"><img src="/assets/logo.png?v=20261217" alt="Jieli logo"><h1>Web 应用快速上线测试平台</h1></div>
  <p>管理后台登录 · 请输入管理员令牌。它保存在服务端的 <code>data/admin_token.txt</code>，首次启动时也会打印在日志里。</p>
  __ERROR__
  <form method="post" action="/admin/login">
    <input type="password" name="token" placeholder="管理员令牌" autocomplete="current-password" required autofocus>
    <button type="submit">登录</button>
  </form>
  <p style="margin-top:16px"><a href="/">← 返回首页</a></p>
</div>
</body>
</html>
"""


ADMIN_TEMPLATE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Web 应用快速上线测试平台 · 管理后台</title>
<link rel="icon" type="image/png" href="/assets/logo.png?v=20261217">
<style>
body { margin:0; background:#f3f5f9; color:#1c2430; font:14px/1.6 system-ui,-apple-system,"Segoe UI","Microsoft YaHei",sans-serif; }
.wrap { max-width:1040px; margin:0 auto; padding:26px 16px 64px; }
header { display:flex; justify-content:space-between; align-items:center; gap:12px; margin-bottom:18px; }
h1 { margin:0; font-size:23px; }
.brand { display:flex; align-items:center; gap:10px; }
.brand img { width:40px; height:auto; }
.brand h1 { margin:0; }
h2 { margin:22px 0 10px; font-size:17px; }
.card { background:#fff; border:1px solid #dde3ec; border-radius:12px; padding:18px 20px; margin-bottom:16px; }
table { width:100%; border-collapse:collapse; }
th, td { text-align:left; padding:9px 8px; border-bottom:1px solid #eef1f6; vertical-align:middle; }
th { color:#5f6b7a; font-weight:600; font-size:13px; }
code { background:#f1f4f9; border-radius:5px; padding:2px 6px; font-family:ui-monospace,SFMono-Regular,Consolas,monospace; font-size:12.5px; word-break:break-all; }
button { border:0; border-radius:8px; padding:8px 13px; background:#2563eb; color:#fff; font-size:13px; font-weight:600; cursor:pointer; }
button.secondary { background:#eef2f8; color:#283548; }
button.danger { background:#fdecec; color:#b42318; }
button.approve { background:#e7f6ec; color:#0f7b3f; }
.tag { display:inline-block; padding:2px 7px; border-radius:999px; background:#eef2f8; color:#283548; font-size:12px; font-weight:600; }
input[type=password], input[type=text], textarea, select { box-sizing:border-box; padding:9px 11px; border:1px solid #dde3ec; border-radius:8px; font-size:14px; font-family:inherit; }
textarea { width:100%; min-height:92px; resize:vertical; }
.flash { border:1px solid #dde3ec; background:#fbfcfe; border-radius:10px; padding:12px 14px; margin-bottom:14px; }
.flash.err { border-color:#f4c7c3; background:#fdecec; color:#b42318; }
.flash .ok { color:#0f7b3f; font-weight:600; margin:0 0 6px; }
.hint { color:#5f6b7a; font-size:13px; }
.row { display:flex; gap:10px; align-items:center; flex-wrap:wrap; }
.inline { display:inline; }
.right { text-align:right; }
a { color:#2563eb; text-decoration:none; }
a:hover { text-decoration:underline; }
.muted { color:#5f6b7a; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand"><img src="/assets/logo.png?v=20261217" alt="Jieli logo"><h1>Web 应用快速上线测试平台 管理后台</h1></div>
    <div class="row">
      <a href="/" target="_blank" rel="noopener">打开首页</a>
      <form method="post" action="/admin/logout" class="inline"><button class="secondary" type="submit">退出登录</button></form>
    </div>
  </header>
  __FLASH__
  <div class="card">
    <h2>审核模式（当前：__MODE_LABEL__）</h2>
    <form method="post" action="/admin/mode" class="row">
      <select name="mode">
        <option value="auto" __AUTO_SELECTED__>自动通过：申请后立即返回令牌</option>
        <option value="manual" __MANUAL_SELECTED__>需要审核：管理员在后台通过后才发放</option>
      </select>
      <button type="submit">保存审核模式</button>
    </form>
  </div>

  <div class="card">
    <h2>待审核申请（__PENDING_COUNT__）</h2>
    __PENDING_TABLE__
  </div>

  <div class="card">
    <h2>批量创建用户 / 令牌</h2>
    <form method="post" action="/admin/batch">
      <textarea name="usernames" placeholder="每行一个用户名，例如：&#10;alice&#10;bob&#10;carol"></textarea>
      <div class="row" style="margin-top:10px">
        <button type="submit">批量创建并生成令牌</button>
        <span class="hint">已存在的用户名会跳过；生成的令牌只显示一次，请立即复制保存。</span>
      </div>
    </form>
  </div>

  <div class="card">
    <h2>已有用户（__USER_COUNT__）</h2>
    __USERS_TABLE__
  </div>
</div>
<script>
(function () {
  document.querySelectorAll('button[data-copy]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var text = btn.getAttribute('data-copy');
      if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(text).then(flip, fallback);
      } else { fallback(); }
      function fallback() {
        var ta = document.createElement('textarea');
        ta.value = text; ta.style.position = 'fixed'; ta.style.top = '-1000px';
        document.body.appendChild(ta); ta.select();
        try { document.execCommand('copy'); } catch (e) {}
        ta.remove(); flip();
      }
      function flip() {
        var old = btn.textContent;
        btn.textContent = '已复制';
        setTimeout(function () { btn.textContent = old; }, 1500);
      }
    });
  });
})();
</script>
</body>
</html>
"""


def admin_page_html(base: str, mode: str, pending: list[dict], users: list[dict],
                    flash: list[dict], error: str | None) -> str:
    flash_parts: list[str] = []
    if error:
        flash_parts.append(f"<div class='flash err'>{esc(error)}</div>")
    if flash:
        rows = []
        for item in flash:
            token = item.get("token", "")
            action = item.get("action", "新用户令牌")
            rows.append(
                "<tr><td>{u}</td><td><span class='muted'>{a}</span></td>"
                "<td><code>{t}</code></td>"
                "<td class='right'><button class='secondary' type='button' data-copy='{t_attr}'>复制</button></td></tr>".format(
                    u=esc(item.get("username", "")), a=esc(action), t=esc(token), t_attr=esc(token)
                )
            )
        flash_parts.append(
            "<div class='flash'><p class='ok'>以下令牌只显示一次，请立即保存：</p>"
            "<table><tr><th>用户名</th><th>动作</th><th>部署令牌</th><th></th></tr>"
            + "".join(rows) + "</table></div>"
        )
    if pending:
        prow = []
        for r in pending:
            rid = esc(r["id"])
            prow.append(
                f"<tr><td><strong>{esc(r['username'])}</strong></td><td class='muted'>{esc(r['created_at'])}</td>"
                f"<td class='right'><div class='row' style='justify-content:flex-end'>"
                f"<form method='post' action='/admin/approve' class='inline'>"
                f"<input type='hidden' name='id' value='{rid}'><button class='approve' type='submit'>通过</button></form>"
                f"<form method='post' action='/admin/reject' class='inline'>"
                f"<input type='hidden' name='id' value='{rid}'><button class='danger' type='submit'>拒绝</button></form>"
                f"</div></td></tr>"
            )
        pending_html = (
            "<table><tr><th>用户名</th><th>申请时间（UTC）</th><th></th></tr>"
            + "".join(prow) + "</table>"
        ) if prow else "<p class='hint'>暂无待审核申请。</p>"
    else:
        pending_html = "<p class='hint'>暂无待审核申请。</p>"
    if users:
        urow = []
        for u in users:
            username = u["username"]
            runtime = u.get("runtime")
            status_map = {
                "running": "运行中", "starting": "启动中", "installing": "安装中",
                "failed": "启动失败", "stopped": "已停止", "restarting": "重启中",
            }
            actions = []
            if runtime in ("python", "node") and u.get("port"):
                site = runtime_url(base, int(u["port"]))
                runtime_label = "Python" if runtime == "python" else "Node.js"
                status = status_map.get(u.get("status") or "", u.get("status") or "")
                type_html = (
                    f"<span class='tag'>{runtime_label}</span> "
                    f"<span class='muted'>:{int(u['port'])} · {esc(status)}</span>"
                )
                actions.append(
                    f"<a href='/admin/logs?username={urllib.parse.quote(username)}' target='_blank' rel='noopener'>日志</a>"
                )
                actions.append(
                    f"<form method='post' action='/admin/restart' class='inline'>"
                    f"<input type='hidden' name='username' value='{esc(username)}'>"
                    f"<button class='secondary' type='submit'>重启</button></form>"
                )
            else:
                site = f"{base}/{username}/"
                type_html = "静态站点"
            actions.append(
                f"<form method='post' action='/admin/reset' class='inline'>"
                f"<input type='hidden' name='username' value='{esc(username)}'>"
                f"<button class='secondary' type='submit'>重置令牌</button></form>"
            )
            actions.append(
                f"<form method='post' action='/admin/delete' class='inline' "
                f"onsubmit=\"return confirm('确定删除用户 {esc(username)}？该用户的站点、SQLite 数据和令牌都会被删除，且不可恢复。')\">"
                f"<input type='hidden' name='username' value='{esc(username)}'>"
                f"<button class='danger' type='submit'>删除用户</button></form>"
            )
            urow.append(
                f"<tr><td><strong>{esc(username)}</strong></td><td>{type_html}</td>"
                f"<td class='muted'>{esc(u['created_at'])}</td>"
                f"<td><a href='{esc(site)}' target='_blank' rel='noopener'>{esc(site)}</a></td>"
                f"<td class='right'><div class='row' style='justify-content:flex-end'>{''.join(actions)}</div></td></tr>"
            )
        users_html = (
            "<table><tr><th>用户名</th><th>类型 / 状态</th><th>创建时间（UTC）</th><th>访问地址</th><th></th></tr>"
            + "".join(urow) + "</table>"
        )
    else:
        users_html = "<p class='hint'>还没有用户，可在上方批量创建，或让用户从首页申请。</p>"
    return (
        ADMIN_TEMPLATE
        .replace("__FLASH__", "".join(flash_parts))
        .replace("__MODE_LABEL__", "自动通过" if mode == "auto" else "需要审核")
        .replace("__AUTO_SELECTED__", "selected" if mode == "auto" else "")
        .replace("__MANUAL_SELECTED__", "selected" if mode == "manual" else "")
        .replace("__PENDING_COUNT__", str(len(pending)))
        .replace("__PENDING_TABLE__", pending_html)
        .replace("__USER_COUNT__", str(len(users)))
        .replace("__USERS_TABLE__", users_html)
    )


def admin_logs_html(username: str, log_text: str) -> str:
    content = log_text or "（暂无日志）"
    return (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>日志 · {esc(username)}</title>"
        "<style>body{margin:0;background:#f3f5f9;color:#1c2430;font:14px/1.6 system-ui,-apple-system,"
        "'Segoe UI','Microsoft YaHei',sans-serif}.wrap{max-width:1100px;margin:0 auto;padding:24px 16px}"
        "h1{font-size:22px;margin:0 0 12px}pre{background:#101827;color:#e5edf7;border-radius:12px;"
        "padding:16px;overflow:auto;white-space:pre-wrap;word-break:break-word;font:12.5px/1.55 "
        "ui-monospace,SFMono-Regular,Consolas,monospace;min-height:200px}a{color:#2563eb;text-decoration:none}"
        "button{border:0;border-radius:8px;padding:8px 14px;background:#2563eb;color:#fff;cursor:pointer;"
        "font-weight:600}header{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:12px}"
        "</style></head><body><div class='wrap'><header><h1>应用日志 · " + esc(username) + "</h1>"
        "<div><a href='/admin'>← 返回管理后台</a> <button onclick='location.reload()'>刷新</button></div></header>"
        "<pre>" + esc(content) + "</pre></div></body></html>"
    )


# ---------------------------------------------------------------------------
# 启动
# ---------------------------------------------------------------------------

ADMIN_TOKEN = ""
ADMIN_COOKIE = ""


def main() -> None:
    global ADMIN_TOKEN, ADMIN_COOKIE
    init_storage()
    ADMIN_TOKEN = load_or_create_secret(ADMIN_TOKEN_FILE, "adm_", "LAN_DEPLOY_ADMIN_TOKEN")
    session_secret = load_or_create_secret(SESSION_SECRET_FILE, "sec_", "LAN_DEPLOY_SESSION_SECRET")
    ADMIN_COOKIE = hmac.new(session_secret.encode("utf-8"), b"lan-deploy-admin-session",
                            hashlib.sha256).hexdigest()
    mimetypes.init()
    server = ThreadingHTTPServer((BIND_HOST, BIND_PORT), Handler)
    server.daemon_threads = True
    local = f"http://127.0.0.1:{BIND_PORT}/"
    print(f"[{APP_NAME}] 已启动", flush=True)
    print(f"[{APP_NAME}] 首页（人工申请）: {local}", flush=True)
    print(f"[{APP_NAME}] AI skill:          {local}skill.md", flush=True)
    print(f"[{APP_NAME}] 管理后台:          {local}admin", flush=True)
    print(f"[{APP_NAME}] 管理员令牌:        {ADMIN_TOKEN}", flush=True)
    print(f"[{APP_NAME}] 数据目录:          {DATA_DIR}", flush=True)
    print(f"[{APP_NAME}] 当前审核模式:      {get_mode()}", flush=True)
    print(f"[{APP_NAME}] 应用端口范围:      {APP_PORT_MIN}-{APP_PORT_MAX}", flush=True)
    print(
        f"[{APP_NAME}] 自动拉起:          "
        + (f"已启用（最多连续 {AUTO_RESTART_MAX_ATTEMPTS} 次）" if AUTO_RESTART_ENABLED else "已禁用"),
        flush=True,
    )
    print(f"[{APP_NAME}] Python 依赖源:     {PYPI_INDEX or '系统默认'}", flush=True)
    print(f"[{APP_NAME}] Node 依赖源:       {NPM_REGISTRY or '系统默认'}", flush=True)
    threading.Thread(target=bootstrap_apps, daemon=True).start()
    if AUTO_RESTART_ENABLED:
        threading.Thread(target=auto_restart_loop, daemon=True, name="auto-restart").start()
    def _handle_sigterm(signum, frame):
        raise KeyboardInterrupt
    try:
        signal.signal(signal.SIGTERM, _handle_sigterm)
    except (AttributeError, OSError, ValueError):
        pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[Web 应用快速上线测试平台] 正在停止…", flush=True)
    finally:
        SHUTDOWN_EVENT.set()
        with APP_PROCS_LOCK:
            running = list(APP_PROCS.keys())
        for name in running:
            stop_app(name)
        server.server_close()


if __name__ == "__main__":
    main()
