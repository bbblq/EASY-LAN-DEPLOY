#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LAN Deploy 冒烟测试。默认连接 http://127.0.0.1:8787，管理员令牌从 data/admin_token.txt 读取。"""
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
BASE = f"http://{HOST}:{PORT}"
SUFFIX = str(int(time.time()))[-6:]
PASSED = 0


def check(name, cond, detail=""):
    global PASSED
    if not cond:
        print(f"FAIL  {name}  {detail}")
        raise SystemExit(1)
    PASSED += 1
    print(f"ok    {name}")


def req(method, path, body=None, headers=None, cookie=None):
    conn = http.client.HTTPConnection(HOST, PORT, timeout=30)
    hdrs = dict(headers or {})
    if cookie:
        hdrs["Cookie"] = cookie
    if isinstance(body, str):
        body = body.encode("utf-8")
    conn.request(method, path, body=body, headers=hdrs)
    res = conn.getresponse()
    data = res.read()
    set_cookie = res.getheader("Set-Cookie")
    location = res.getheader("Location")
    status = res.status
    conn.close()
    return status, data, set_cookie, location


def json_req(method, path, obj=None, headers=None, cookie=None):
    hdrs = dict(headers or {})
    body = None
    if obj is not None:
        body = json.dumps(obj).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    status, data, set_cookie, location = req(method, path, body, hdrs, cookie)
    try:
        parsed = json.loads(data.decode("utf-8"))
    except Exception:
        parsed = None
    return status, parsed, set_cookie, location


def form_req(path, fields, cookie=None):
    body = urllib.parse.urlencode(fields).encode("utf-8")
    return req("POST", path, body, {"Content-Type": "application/x-www-form-urlencoded"}, cookie)


def admin_cookie():
    status, data, set_cookie, location = form_req("/admin/login", {"token": ADMIN_TOKEN})
    check("admin login redirects", status == 303 and location == "/admin", f"{status} {location}")
    check("admin cookie set", bool(set_cookie and "ld_admin=" in set_cookie), str(set_cookie))
    return set_cookie.split(";", 1)[0]


def user_token(name):
    status, data, _, _ = json_req("POST", "/api/request-token", {"username": name})
    check(f"request token for {name}", status == 200 and data and data.get("ok"), f"{status} {data}")
    if data.get("status") == "approved":
        return data["token"]
    request_id = data.get("request_id")
    for _ in range(30):
        time.sleep(0.1)
        status, polled, _, _ = json_req("GET", f"/api/requests/{request_id}")
        if polled and polled.get("status") == "approved" and polled.get("token"):
            return polled["token"]
    raise AssertionError("token not approved")


def deploy_raw(token, payload, content_type):
    status, data, _, _ = req("POST", "/api/deploy", payload, {
        "Authorization": f"Bearer {token}",
        "Content-Type": content_type,
    })
    return status, json.loads(data.decode("utf-8"))


def make_zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def main():
    # 1. 首页与 skill
    status, data, _, _ = req("GET", "/", headers={"Accept": "text/html"})
    check("landing HTML", status == 200 and b"token-form" in data)
    status, data, _, _ = req("GET", "/", headers={"Accept": "text/markdown"})
    check("root markdown for AI", status == 200 and "AI 的部署说明".encode() in data)
    status, data, _, _ = req("GET", "/skill.md", headers={"Accept": "text/markdown"})
    check("skill.md", status == 200 and b"/api/deploy" in data)
    status, data, _, _ = req("GET", "/AGENTS.md")
    check("AGENTS.md alias", status == 200 and b"/api/me" in data)
    status, data, _, _ = json_req("GET", "/api/info")
    check("api info", status == 200 and data.get("approval_mode") == "auto"
          and data.get("static_only") is False and "python" in data.get("runtimes", []))

    # 2. 自动审核申请
    user_a = f"smokea{SUFFIX}"
    status, data, _, _ = json_req("POST", "/api/request-token", {"username": user_a})
    check("auto approve token", status == 200 and data.get("status") == "approved" and data.get("token", "").startswith("ld_"))
    token_a = data["token"]
    status, data, _, _ = json_req("GET", "/api/me", headers={"Authorization": f"Bearer {token_a}"})
    check("api me", status == 200 and data.get("username") == user_a and data.get("url", "").endswith(f"/{user_a}/"), str(data))
    status, data, _, _ = json_req("GET", "/api/me")
    check("api me unauthorized", status == 401)
    status, data, _, _ = json_req("GET", "/api/me", headers={"Authorization": "Bearer ld_bogus"})
    check("api me bad token", status == 401)
    status, data, _, _ = json_req("POST", "/api/request-token", {"username": user_a})
    check("duplicate username rejected", status == 409 and data.get("ok") is False)
    status, data, _, _ = json_req("POST", "/api/request-token", {"username": "admin"})
    check("reserved username rejected", status == 400)

    # 3. 部署 zip 并验证站点
    zip_a = make_zip({
        "index.html": "<!doctype html><title>A</title><h1 id='who'>alice-site</h1><script src='./assets/app.js'></script>",
        "assets/app.js": "console.log('hello-a');",
    })
    status, data = deploy_raw(token_a, zip_a, "application/zip")
    check("deploy zip", status == 200 and data.get("ok") and data["files"] == 2 and data["warnings"] == [], f"{status} {data}")
    check("deploy url", data.get("url", "").endswith(f"/{user_a}/") and data.get("path") == f"/{user_a}/")
    status, data, _, _ = req("GET", f"/{user_a}/")
    check("site index served", status == 200 and b"alice-site" in data)
    status, data, _, _ = req("GET", f"/{user_a}/assets/app.js")
    check("site asset served", status == 200 and b"hello-a" in data)
    status, data, _, _ = req("GET", f"/{user_a}")
    check("site redirects to slash", status in (303, 308), str(status))
    status, data, _, _ = req("GET", f"/{user_a}/some/spa/route")
    check("spa fallback", status == 200 and b"alice-site" in data)
    status, data, _, _ = req("GET", f"/{user_a}/.env")
    check("dotfile blocked", status in (403, 404))
    status, data, _, _ = req("GET", "/doesnotexist/")
    check("unknown site 404", status == 404)

    # 4. 重新部署覆盖 & 用户隔离
    zip_a2 = make_zip({"index.html": "<h1>alice-v2</h1>", "sub/index.html": "<h1>sub</h1>"})
    status, data = deploy_raw(token_a, zip_a2, "application/zip")
    check("redeploy", status == 200 and data.get("ok"))
    status, data, _, _ = req("GET", f"/{user_a}/")
    check("redeploy replaced", b"alice-v2" in data)
    user_b = f"smokeb{SUFFIX}"
    token_b = user_token(user_b)
    status, data = deploy_raw(token_b, make_zip({"index.html": "<h1>bob-site</h1>"}), "application/zip")
    check("deploy bob", status == 200)
    status, data_a, _, _ = req("GET", f"/{user_a}/")
    status, data_b, _, _ = req("GET", f"/{user_b}/")
    check("isolation", b"alice-v2" in data_a and b"bob-site" in data_b and b"bob-site" not in data_a)

    # 5. JSON / tar / html 部署
    status, data, _, _ = json_req("POST", "/api/deploy", {"files": {"index.html": "<h1>json-site</h1>"}},
                                  headers={"Authorization": f"Bearer {token_b}", "Content-Type": "application/json"})
    check("deploy json", status == 200 and data.get("ok"))
    status, data, _, _ = req("GET", f"/{user_b}/")
    check("json site served", b"json-site" in data)
    buf = io.BytesIO()
    import tarfile
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        content = b"<h1>tar-site</h1>"
        info = tarfile.TarInfo("index.html")
        info.size = len(content)
        tf.addfile(info, io.BytesIO(content))
    status, data = deploy_raw(token_b, buf.getvalue(), "application/gzip")
    check("deploy tar.gz", status == 200 and data.get("ok"))
    status, data, _, _ = req("GET", f"/{user_b}/")
    check("tar site served", b"tar-site" in data)
    status, data = deploy_raw(token_b, b"<h1>raw-html</h1>", "text/html")
    check("deploy raw html", status == 200 and data.get("ok"))
    status, data, _, _ = req("GET", f"/{user_b}/")
    check("raw html served", b"raw-html" in data)

    # 6. 上传安全：路径穿越 / 无 index 警告
    evil = io.BytesIO()
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("../evil.txt", "x")
    status, data = deploy_raw(token_b, evil.getvalue(), "application/zip")
    check("path traversal rejected", status == 400 and data.get("ok") is False, f"{status} {data}")
    no_index = make_zip({"other.txt": "x"})
    status, data = deploy_raw(token_b, no_index, "application/zip")
    check("no-index warning", status == 200 and data.get("ok") and data.get("warnings"), str(data))

    # 7. 管理后台：登录、模式切换、人工审核、重置、批量
    cookie = admin_cookie()
    status, data, _, _ = form_req("/admin/login", {"token": "wrong"}, )
    check("admin wrong password 401", status == 401)
    status, data, _, _ = req("GET", "/admin")
    check("admin unauthenticated redirect", status == 303)
    status, data, _, _ = req("GET", "/admin", cookie=cookie)
    check("admin dashboard", status == 200 and "审核模式".encode() in data)
    status, data, _, location = form_req("/admin/mode", {"mode": "manual"}, cookie)
    check("switch to manual", status == 303 and location == "/admin")
    status, data, _, _ = json_req("GET", "/api/info")
    check("mode manual visible", data.get("approval_mode") == "manual")

    user_c = f"smokec{SUFFIX}"
    status, data, _, _ = json_req("POST", "/api/request-token", {"username": user_c})
    check("manual request pending", status == 200 and data.get("status") == "pending" and data.get("request_id"))
    request_id = data["request_id"]
    status, data, _, _ = json_req("GET", f"/api/requests/{request_id}")
    check("pending poll", status == 200 and data.get("status") == "pending")
    status, data, _, _ = form_req("/admin/approve", {"id": request_id}, cookie)
    check("admin approve", status == 303)
    status, data, _, _ = json_req("GET", f"/api/requests/{request_id}")
    check("approved poll returns token once", status == 200 and data.get("status") == "approved" and data.get("token", "").startswith("ld_"))
    token_c = data["token"]
    status, data, _, _ = json_req("GET", f"/api/requests/{request_id}")
    check("token not returned twice", status == 200 and data.get("status") == "claimed")
    status, data, _, _ = json_req("GET", "/api/me", headers={"Authorization": f"Bearer {token_c}"})
    check("approved token works", status == 200 and data.get("username") == user_c)

    status, data, _, _ = form_req("/admin/reset", {"username": user_c}, cookie)
    check("admin reset renders token", status == 200 and b"ld_" in data)
    tokens = re.findall(rb"ld_[A-Za-z0-9_-]{20,}", data)
    check("reset token present", bool(tokens))
    new_token_c = tokens[0].decode()
    status, data, _, _ = json_req("GET", "/api/me", headers={"Authorization": f"Bearer {token_c}"})
    check("old token invalidated", status == 401)
    status, data, _, _ = json_req("GET", "/api/me", headers={"Authorization": f"Bearer {new_token_c}"})
    check("new token works", status == 200 and data.get("username") == user_c)

    user_d = f"smoked{SUFFIX}"
    user_e = f"smokee{SUFFIX}"
    status, data, _, _ = form_req("/admin/batch", {"usernames": f"{user_d}\n{user_e}\nbad name"}, cookie)
    check("admin batch", status == 200 and b"ld_" in data and user_d.encode() in data)
    batch_tokens = [t.decode() for t in re.findall(rb"ld_[A-Za-z0-9_-]{20,}", data)]
    check("batch tokens count", len(batch_tokens) >= 2, str(len(batch_tokens)))
    status, data, _, _ = json_req("GET", "/api/me", headers={"Authorization": f"Bearer {batch_tokens[0]}"})
    check("batch token works", status == 200 and data.get("username") in (user_d, user_e))

    status, data, _, _ = form_req("/admin/reject", {"id": "req_nonexistent"}, cookie)
    check("admin reject unknown handled", status == 404)
    status, data, _, location = form_req("/admin/mode", {"mode": "auto"}, cookie)
    check("switch back to auto", status == 303)

    # 8. 管理员删除用户：令牌失效、站点消失、后台列表移除
    victim = f"victim{SUFFIX}"
    victim_token = user_token(victim)
    status, data = deploy_raw(victim_token, make_zip({"index.html": "<h1>to-be-deleted</h1>"}), "application/zip")
    check("victim deployed", status == 200 and data.get("ok"))
    status, data, _, _ = req("GET", f"/{victim}/")
    check("victim site works before delete", status == 200)
    status, data, _, location = form_req("/admin/delete", {"username": victim}, cookie)
    check("admin delete user", status == 303 and location == "/admin", f"{status} {location}")
    status, data, _, _ = json_req("GET", "/api/me", headers={"Authorization": f"Bearer {victim_token}"})
    check("deleted token invalid", status == 401)
    status, data, _, _ = req("GET", f"/{victim}/")
    check("deleted site gone", status == 404)
    status, data, _, _ = req("GET", "/admin", cookie=cookie)
    check("deleted user removed from admin", victim.encode() not in data)
    check("deleted files removed", not (DATA_DIR / "sites" / victim).exists())

    print(f"\n全部通过：{PASSED} 项检查")
    print(f"测试用户：{user_a}, {user_b}, {user_c}, {user_d}, {user_e}")


if __name__ == "__main__":
    main()
