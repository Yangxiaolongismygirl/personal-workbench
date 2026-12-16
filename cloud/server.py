#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
个人工作台 · 云端数据传输与反向中继服务 v3.0
==================================================
定位：仅作为云端数据传输与中继服务器，完整保留原有三道防丢数据闸与快照回滚。

接口：
  [原核心数据同步 — 完全兼容，三道闸零改动]
  GET  /                  返回 工作台.html（注入 _sync.js）
  GET  /_sync.js          跨端同步桥
  GET  /api/state         当前状态 {rev, hash, data, updatedAt, counts}
  PUT  /api/state         保存 {data, baseRev, baseHash, client, force, clearIntent}
  GET  /api/backups       可回滚快照列表（保留 40 个）
  POST /api/restore       回滚到指定快照 {name}
  GET  /api/health        健康检查

  [新增 · 跨端反向隧道中继 — 供主力 PC 接入本地子工作台]
  POST /api/tunnel/register   主力 PC 上报模块列表与心跳（需 X-Tunnel-Token）
  GET  /api/tunnel/pull       主力 PC 长轮询拉取远程请求（需 X-Tunnel-Token）
  POST /api/tunnel/reply      主力 PC 回传响应（需 X-Tunnel-Token）
  POST /api/tunnel/snapshot   主力 PC 上报离线只读快照（需 X-Tunnel-Token）
  GET  /api/modules           前端获取可用扩展工作台列表（含主机在线状态）
  ANY  /m/<id>/*              经隧道透明转发到本地子工作台（独立运行于主力 PC 上的扩展服务）

  [新增 · 静态 Skill 模块托管 & 一键发布前端]
  GET  /modules/<id>/*        托管纯前端静态 Skill 工作台
  POST /api/admin/deploy      密钥保护的前端发布接口（需 X-Deploy-Token，绝不碰 state.json）
"""
import base64
import hashlib
import json
import mimetypes
import os
import queue
import random
import re
import shutil
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
HTML_CANDIDATES = ("工作台.html", "index.html")
SYNC_FILE = os.path.join(BASE, "_sync.js")
STATE_FILE = os.path.join(BASE, "state.json")
BACKUP_DIR = os.path.join(BASE, "backup", "auto")
MODULES_DIR = os.path.join(BASE, "modules")
TOKENS_FILE = os.path.join(BASE, "cloud_tokens.json")
SNAPSHOT_FILE = os.path.join(BASE, "tunnel_snapshot.json")

BACKUP_KEEP = 40
SHRINK_MIN = 5
SHRINK_RATIO = 0.4

LOCK = threading.Lock()
STATE = {"rev": 0, "data": None, "updatedAt": 0, "client": "", "hash": ""}

# 隧道中继运行态
TUNNEL_LOCK = threading.Lock()
TUNNEL_STATE = {
    "lastHeartbeat": 0.0,
    "modules": [],
    "snapshot": {},
}
TUNNEL_QUEUE = queue.Queue()
TUNNEL_WAITERS = {}   # req_id -> {"ev": threading.Event(), "resp": None}


def load_tokens():
    t = {
        "tunnel_token": os.environ.get("WB_TUNNEL_TOKEN") or "",
        "deploy_token": os.environ.get("WB_DEPLOY_TOKEN") or "",
    }
    if os.path.exists(TOKENS_FILE):
        try:
            raw = json.load(open(TOKENS_FILE, "r", encoding="utf-8"))
            if isinstance(raw, dict):
                if raw.get("tunnel_token"):
                    t["tunnel_token"] = str(raw["tunnel_token"]).strip()
                if raw.get("deploy_token"):
                    t["deploy_token"] = str(raw["deploy_token"]).strip()
        except Exception as e:
            print("[tokens] 读取失败: %s" % e, flush=True)
    return t


TOKENS = load_tokens()


def html_path():
    for name in HTML_CANDIDATES:
        p = os.path.join(BASE, name)
        if os.path.exists(p):
            return p
    return os.path.join(BASE, HTML_CANDIDATES[0])


# ---------------- 核心存储（与原版完全一致） ----------------

def digest(data):
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def counts(data):
    if not isinstance(data, dict):
        return {}
    out = {}
    for k in ("cards", "notes", "links", "countdowns", "mistakes"):
        v = data.get(k)
        if isinstance(v, list):
            out[k] = len(v)
    return out


def load_state():
    global STATE
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                s = json.load(f)
            if isinstance(s, dict) and "rev" in s:
                STATE = s
                if not STATE.get("hash"):
                    STATE["hash"] = digest(STATE.get("data"))
        except Exception as e:
            print("[state] 读取失败: %s" % e, flush=True)
    if os.path.exists(SNAPSHOT_FILE):
        try:
            TUNNEL_STATE["snapshot"] = json.load(open(SNAPSHOT_FILE, "r", encoding="utf-8"))
        except Exception:
            pass


def save_state():
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(STATE, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, STATE_FILE)


def snapshot(tag=""):
    try:
        if not STATE.get("data"):
            return None
        os.makedirs(BACKUP_DIR, exist_ok=True)
        t = time.localtime()
        rand = "".join(random.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(4))
        name = "state-%04d%02d%02d-%02d%02d%02d-r%d-%s%s.json" % (
            t.tm_year, t.tm_mon, t.tm_mday, t.tm_hour, t.tm_min, t.tm_sec,
            STATE.get("rev", 0), tag, rand,
        )
        with open(os.path.join(BACKUP_DIR, name), "w", encoding="utf-8") as f:
            json.dump(STATE, f, ensure_ascii=False, separators=(",", ":"))
        if not tag:
            files = sorted(f for f in os.listdir(BACKUP_DIR) if f.endswith(".json"))
            while len(files) > BACKUP_KEEP:
                try:
                    os.remove(os.path.join(BACKUP_DIR, files.pop(0)))
                except OSError:
                    pass
        return name
    except Exception as e:
        print("[state] 快照失败: %s" % e, flush=True)
        return None


# ---------------- 隧道调度 ----------------

def host_is_online():
    with TUNNEL_LOCK:
        return (time.time() - TUNNEL_STATE["lastHeartbeat"]) < 45.0


def forward_via_tunnel(method, path, body=b"", headers=None, timeout=28.0):
    if not host_is_online():
        return 503, json.dumps({
            "error": "host_offline",
            "message": "主力 PC 当前离线，无法实时连接本机子工作台",
        }, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", {}

    req_id = "%x-%04x" % (int(time.time() * 1000), random.randint(0, 0xFFFF))
    ev = threading.Event()
    waiter = {"ev": ev, "resp": None}
    with TUNNEL_LOCK:
        TUNNEL_WAITERS[req_id] = waiter

    fwd_hdrs = {}
    if headers:
        for k in ("Content-Type", "Accept", "Cookie", "X-Admin-Token", "X-Session"):
            v = headers.get(k)
            if v:
                fwd_hdrs[k] = v

    TUNNEL_QUEUE.put({
        "id": req_id,
        "method": method,
        "path": path,
        "headers": fwd_hdrs,
        "body_b64": base64.b64encode(body).decode("ascii") if body else "",
    })

    ok = ev.wait(timeout)
    with TUNNEL_LOCK:
        TUNNEL_WAITERS.pop(req_id, None)

    if not ok or waiter["resp"] is None:
        return 504, json.dumps({
            "error": "tunnel_timeout",
            "message": "等待主力 PC 响应超时，请稍后重试",
        }, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", {}

    resp = waiter["resp"]
    raw = base64.b64decode(resp.get("body_b64") or "") if resp.get("body_b64") else b""
    return (
        int(resp.get("status") or 200),
        raw,
        resp.get("contentType") or "application/octet-stream",
        resp.get("headers") or {},
    )


def scan_cloud_static_modules():
    out = []
    if not os.path.isdir(MODULES_DIR):
        return out
    for entry in sorted(os.listdir(MODULES_DIR)):
        sub = os.path.join(MODULES_DIR, entry)
        if not os.path.isdir(sub) or not os.path.isfile(os.path.join(sub, "index.html")):
            continue
        manifest = {}
        mp = os.path.join(sub, "module.json")
        if os.path.isfile(mp):
            try:
                manifest = json.load(open(mp, "r", encoding="utf-8"))
            except Exception:
                pass
        mid = re.sub(r"[^a-zA-Z0-9_-]", "_", entry).lower()
        out.append({
            "id": mid,
            "name": manifest.get("name") or entry,
            "subtitle": manifest.get("subtitle") or "云端静态模块",
            "icon": manifest.get("icon") or "grid",
            "type": "static-app",
            "entryUrl": "/modules/%s/" % entry,
            "online": True,
            "canStart": False,
        })
    return out


# ---------------- 注入 ----------------

BOOT = """<script>
(function(){
  var q = location.search || '';
  window.__WBQ = q;
  document.write('<script src="/_sync.js' + q + '"><\\/script>');
})();
</script>
"""


def inject(html: str) -> str:
    if "/_sync.js" in html:
        return html
    pos = html.rfind("<script")
    if pos > 0:
        return html[:pos] + BOOT + html[pos:]
    if "</body>" in html:
        return html.replace("</body>", BOOT + "</body>", 1)
    return html + BOOT


# ---------------- HTTP 处理器 ----------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "WorkbenchCloud/3.0"

    def log_message(self, fmt, *args):
        msg = fmt % args
        if "/api/tunnel/pull" in msg:
            return
        print("%s - %s" % (self.address_string(), msg), flush=True)

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra_headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        if extra_headers:
            for k, v in extra_headers.items():
                if k.lower() not in ("content-type", "content-length", "transfer-encoding"):
                    self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, code, obj):
        return self._send(code, json.dumps(obj, ensure_ascii=False))

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _check_tunnel_auth(self):
        tok = TOKENS.get("tunnel_token") or ""
        return bool(tok) and (self.headers.get("X-Tunnel-Token") or "") == tok

    def _check_deploy_auth(self):
        tok = TOKENS.get("deploy_token") or ""
        return bool(tok) and (self.headers.get("X-Deploy-Token") or "") == tok

    def _serve_static_module(self, req_path):
        rel = urllib.parse.unquote(req_path[len("/modules/"):]).lstrip("/")
        if not rel or rel.endswith("/"):
            rel = rel + "index.html"
        norm = os.path.normpath(os.path.join(MODULES_DIR, rel))
        if not norm.startswith(os.path.normpath(MODULES_DIR) + os.sep):
            return self._json(403, {"error": "forbidden"})
        if os.path.isdir(norm):
            norm = os.path.join(norm, "index.html")
        if not os.path.isfile(norm):
            return self._send(404, "Not found", "text/plain; charset=utf-8")
        ctype, _ = mimetypes.guess_type(norm)
        ctype = ctype or "application/octet-stream"
        if ctype.startswith("text/") or "javascript" in ctype or "json" in ctype:
            ctype += "; charset=utf-8"
        with open(norm, "rb") as f:
            return self._send(200, f.read(), ctype)

    def do_GET(self):
        path = self.path.split("?")[0]

        if path in ("/", "/index.html"):
            try:
                with open(html_path(), "r", encoding="utf-8") as f:
                    html = f.read()
            except FileNotFoundError:
                return self._send(404, "工作台.html 不存在", "text/plain; charset=utf-8")
            return self._send(200, inject(html), "text/html; charset=utf-8")

        if path == "/_sync.js":
            try:
                with open(SYNC_FILE, "r", encoding="utf-8") as f:
                    js = f.read()
            except FileNotFoundError:
                return self._send(404, "// missing", "application/javascript; charset=utf-8")
            return self._send(200, js, "application/javascript; charset=utf-8")

        if path == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")

        if path.startswith("/modules/"):
            return self._serve_static_module(path)

        # ---- 隧道长轮询（主机拉取）----
        if path == "/api/tunnel/pull":
            if not self._check_tunnel_auth():
                return self._json(401, {"error": "unauthorized"})
            with TUNNEL_LOCK:
                TUNNEL_STATE["lastHeartbeat"] = time.time()
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            wait = min(20.0, max(1.0, float(qs.get("wait", ["15"])[0])))
            try:
                req_obj = TUNNEL_QUEUE.get(timeout=wait)
                return self._json(200, req_obj)
            except queue.Empty:
                return self._send(204, b"")

        # ---- 前端获取模块列表 ----
        if path == "/api/modules":
            online = host_is_online()
            with TUNNEL_LOCK:
                host_mods = list(TUNNEL_STATE["modules"])
            static_mods = scan_cloud_static_modules()
            seen = {m.get("id") for m in host_mods}
            merged = []
            for m in host_mods:
                item = dict(m)
                if item.get("type") == "local-service" and not online:
                    item["online"] = False
                merged.append(item)
            for sm in static_mods:
                if sm["id"] not in seen:
                    merged.append(sm)
            return self._json(200, {
                "ok": True,
                "remote": True,
                "hostOnline": online,
                "modules": merged,
            })

        # ---- 子工作台反向隧道转发 /m/<id>/* ----
        if path.startswith("/m/"):
            st, raw, ctype, extra = forward_via_tunnel("GET", self.path, headers=self.headers)
            return self._send(st, raw, ctype, extra_headers=extra)

        # ---- 原有核心数据接口 ----
        if path == "/api/state":
            with LOCK:
                return self._json(200, {
                    "rev": STATE.get("rev", 0),
                    "data": STATE.get("data"),
                    "updatedAt": STATE.get("updatedAt", 0),
                    "client": STATE.get("client", ""),
                    "hash": STATE.get("hash") or digest(STATE.get("data")),
                    "counts": counts(STATE.get("data")),
                })

        if path == "/api/backups":
            items = []
            if os.path.isdir(BACKUP_DIR):
                for f in sorted(os.listdir(BACKUP_DIR), reverse=True):
                    if not f.endswith(".json"):
                        continue
                    p = os.path.join(BACKUP_DIR, f)
                    try:
                        st = os.stat(p)
                        with open(p, "r", encoding="utf-8") as fh:
                            s = json.load(fh)
                        items.append({
                            "name": f, "size": st.st_size,
                            "mtime": int(st.st_mtime * 1000),
                            "rev": s.get("rev"), "counts": counts(s.get("data")),
                        })
                    except Exception:
                        continue
            return self._json(200, {"dir": "backup/auto", "count": len(items), "items": items})

        if path == "/api/health":
            return self._json(200, {
                "ok": True,
                "version": "3.0",
                "rev": STATE.get("rev", 0),
                "counts": counts(STATE.get("data")),
                "tunnelOnline": host_is_online(),
            })

        return self._json(404, {"error": "not found"})

    def do_PUT(self):
        path = self.path.split("?")[0]
        if path.startswith("/m/"):
            st, raw, ctype, extra = forward_via_tunnel("PUT", self.path, body=self._read_body(), headers=self.headers)
            return self._send(st, raw, ctype, extra_headers=extra)

        if path != "/api/state":
            return self._json(404, {"error": "not found"})

        try:
            body = json.loads(self._read_body().decode("utf-8"))
        except Exception as e:
            return self._json(400, {"error": "bad json: %s" % e})

        data = body.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("cards"), list):
            return self._json(400, {"error": "invalid payload"})

        client = str(body.get("client") or "")[:40]
        force = bool(body.get("force"))
        clear_intent = bool(body.get("clearIntent"))
        try:
            base_rev = int(body.get("baseRev"))
        except (TypeError, ValueError):
            base_rev = -1

        with LOCK:
            cur_rev = int(STATE.get("rev", 0))
            cur_data = STATE.get("data")

            # 1. 无变化：幂等返回
            if cur_data == data:
                return self._json(200, {"rev": cur_rev, "hash": STATE.get("hash") or digest(cur_data), "unchanged": True})

            if not force:
                # 2. 版本前置条件：rev 与 baseHash 严格同时匹配
                base_hash = str(body.get("baseHash") or "")
                cur_hash = STATE.get("hash") or digest(cur_data)
                cloud_empty = not isinstance(cur_data, dict) or not (cur_data.get("cards") or [])
                hash_ok = (base_hash == cur_hash) if base_hash else cloud_empty
                if base_rev != cur_rev or not hash_ok:
                    print("[conflict] stale push client=%s base_rev=%s server_rev=%s" % (client, base_rev, cur_rev), flush=True)
                    return self._json(409, {
                        "error": "stale", "rev": cur_rev, "hash": cur_hash,
                        "data": cur_data, "updatedAt": STATE.get("updatedAt", 0),
                        "counts": counts(cur_data),
                        "message": "云端已被其他设备更新，本机版本已过期",
                    })

                # 3. 空库覆盖 / 卡片数骤降保护（clearIntent 显式放行）
                old_n = len((cur_data or {}).get("cards") or [])
                new_n = len(data.get("cards") or [])
                intent_clear = clear_intent and new_n == 0
                if old_n > 0 and new_n == 0 and not intent_clear:
                    print("[guard] empty push blocked client=%s cards=%d->0" % (client, old_n), flush=True)
                    return self._json(409, {
                        "error": "guard", "guard": "empty", "rev": cur_rev, "hash": cur_hash,
                        "data": cur_data, "counts": counts(cur_data),
                        "message": "这次提交会把云端 %d 张卡片全部清空" % old_n,
                    })
                if not intent_clear and old_n >= SHRINK_MIN and (old_n - new_n) >= SHRINK_MIN and \
                        (old_n - new_n) / float(old_n) >= SHRINK_RATIO:
                    print("[guard] shrink blocked client=%s cards=%d->%d" % (client, old_n, new_n), flush=True)
                    return self._json(409, {
                        "error": "guard", "guard": "shrink", "rev": cur_rev, "hash": cur_hash,
                        "data": cur_data, "counts": counts(cur_data),
                        "message": "这次提交会让云端卡片从 %d 张降到 %d 张" % (old_n, new_n),
                    })

            # 4. 写前快照 → 原子写
            snap = snapshot()
            STATE["rev"] = cur_rev + 1
            STATE["data"] = data
            STATE["updatedAt"] = int(time.time() * 1000)
            STATE["client"] = client
            STATE["hash"] = digest(data)
            save_state()
            print("[push] rev %d->%d client=%s snap=%s" % (cur_rev, STATE["rev"], client, "yes" if snap else "no"), flush=True)
            return self._json(200, {"rev": STATE["rev"], "hash": STATE["hash"], "updatedAt": STATE["updatedAt"]})

    def do_POST(self):
        path = self.path.split("?")[0]

        # ---- 隧道协议接口（主力 PC 调用）----
        if path == "/api/tunnel/register":
            if not self._check_tunnel_auth():
                return self._json(401, {"error": "unauthorized"})
            try:
                body = json.loads(self._read_body().decode("utf-8"))
                with TUNNEL_LOCK:
                    TUNNEL_STATE["lastHeartbeat"] = time.time()
                    if isinstance(body.get("modules"), list):
                        TUNNEL_STATE["modules"] = body["modules"]
                return self._json(200, {"ok": True, "count": len(TUNNEL_STATE["modules"])})
            except Exception as e:
                return self._json(400, {"error": str(e)})

        if path == "/api/tunnel/reply":
            if not self._check_tunnel_auth():
                return self._json(401, {"error": "unauthorized"})
            try:
                body = json.loads(self._read_body().decode("utf-8"))
                req_id = body.get("id")
                with TUNNEL_LOCK:
                    w = TUNNEL_WAITERS.get(req_id)
                if w:
                    w["resp"] = body
                    w["ev"].set()
                return self._json(200, {"ok": True})
            except Exception as e:
                return self._json(400, {"error": str(e)})

        if path == "/api/tunnel/snapshot":
            if not self._check_tunnel_auth():
                return self._json(401, {"error": "unauthorized"})
            try:
                body = json.loads(self._read_body().decode("utf-8"))
                with TUNNEL_LOCK:
                    TUNNEL_STATE["snapshot"] = body
                tmp = SNAPSHOT_FILE + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(body, f, ensure_ascii=False)
                os.replace(tmp, SNAPSHOT_FILE)
                return self._json(200, {"ok": True})
            except Exception as e:
                return self._json(400, {"error": str(e)})

        # ---- 密钥保护的一键前端发布（绝不碰 state.json / server.py）----
        if path == "/api/admin/deploy":
            if not self._check_deploy_auth():
                return self._json(401, {"error": "unauthorized"})
            try:
                body = json.loads(self._read_body().decode("utf-8"))
                files = body.get("files") or {}
                updated = []
                for rel, val in files.items():
                    rel_norm = rel.replace("\\", "/").lstrip("/")
                    if rel_norm in ("工作台.html", "_sync.js"):
                        dst = os.path.join(BASE, rel_norm)
                        if os.path.exists(dst):
                            shutil.copy2(dst, dst + ".prev")
                        data_bytes = base64.b64decode(val["b64"]) if isinstance(val, dict) else str(val).encode("utf-8")
                        with open(dst + ".tmp", "wb") as f:
                            f.write(data_bytes)
                        os.replace(dst + ".tmp", dst)
                        # 同步保持 /workspace/工作台.html 一致（若上级目录存在该副本）
                        if rel_norm == "工作台.html":
                            parent_copy = os.path.join(os.path.dirname(BASE), "工作台.html")
                            if os.path.exists(parent_copy):
                                shutil.copy2(dst, parent_copy)
                        updated.append(rel_norm)
                    elif rel_norm.startswith("modules/") and ".." not in rel_norm:
                        dst = os.path.normpath(os.path.join(BASE, rel_norm))
                        if not dst.startswith(os.path.normpath(MODULES_DIR) + os.sep):
                            continue
                        os.makedirs(os.path.dirname(dst), exist_ok=True)
                        data_bytes = base64.b64decode(val["b64"]) if isinstance(val, dict) else str(val).encode("utf-8")
                        with open(dst, "wb") as f:
                            f.write(data_bytes)
                        updated.append(rel_norm)
                print("[deploy] 已更新前端文件: %s" % updated, flush=True)
                return self._json(200, {"ok": True, "updated": updated})
            except Exception as e:
                return self._json(400, {"error": str(e)})

        # ---- 经隧道转发子工作台 POST ----
        if path.startswith("/m/"):
            st, raw, ctype, extra = forward_via_tunnel("POST", self.path, body=self._read_body(), headers=self.headers)
            return self._send(st, raw, ctype, extra_headers=extra)

        # ---- 原有回滚接口 ----
        if path != "/api/restore":
            return self._json(404, {"error": "not found"})
        try:
            body = json.loads(self._read_body().decode("utf-8"))
        except Exception as e:
            return self._json(400, {"error": "bad json: %s" % e})

        name = os.path.basename(str(body.get("name") or ""))
        p = os.path.join(BACKUP_DIR, name)
        if not name or not os.path.exists(p):
            return self._json(404, {"error": "快照不存在", "name": name})

        with LOCK:
            snapshot(tag="beforerestore")
            with open(p, "r", encoding="utf-8") as f:
                s = json.load(f)
            STATE["rev"] = int(STATE.get("rev", 0)) + 1
            STATE["data"] = s.get("data")
            STATE["updatedAt"] = int(time.time() * 1000)
            STATE["client"] = "restore:" + name[:26]
            STATE["hash"] = digest(STATE["data"])
            save_state()
            print("[restore] rev %d from %s" % (STATE["rev"], name), flush=True)
            return self._json(200, {"rev": STATE["rev"], "hash": STATE["hash"], "data": STATE["data"], "name": name})


def main():
    load_state()
    port = int(os.environ.get("PORT") or 3000)
    argv = sys.argv[1:]
    for i, a in enumerate(argv):
        if a in ("--port", "-p") and i + 1 < len(argv):
            port = int(argv[i + 1])
        elif a.startswith("--port="):
            port = int(a.split("=", 1)[1])
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print("workbench cloud v3.0 on 0.0.0.0:%d, rev=%s, counts=%s, tunnelAuth=%s, deployAuth=%s" % (
        port, STATE.get("rev"), json.dumps(counts(STATE.get("data")), ensure_ascii=False),
        bool(TOKENS.get("tunnel_token")), bool(TOKENS.get("deploy_token")),
    ), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
