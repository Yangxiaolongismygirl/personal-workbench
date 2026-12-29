#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
个人工作台 · 模块化本地开发 / 云端代理 / 反向隧道服务

能力总览：
  1. 双模式主工作台服务：
     - local（默认 8099）：隔离开发模式，读写本地 dev_data/state.json（保留三道防丢闸 + 40代快照）
     - proxy（默认 8088）：云端代理模式，本地最新前端 + /api/state 透明代理至 WorkBuddy 云端
  2. 模块化子工作台托管：
     - GET  /api/modules             读取 modules.local.json + 扫描 modules/*/index.html + 实时在线/角标
     - POST /api/modules/<id>/start  一键拉起未运行的本地服务
     - POST /api/modules/save        界面管理模块（增/改/排序/开关）
     - ANY  /m/<id>/*                同源代理子工作台（自动注入 /api 路径改写 + 可选统一主题）
     - GET  /modules/<id>/*          静态托管纯前端 Skill 子工作台
  3. 跨端反向隧道 + 一键云端发布：
     - proxy 模式下后台自动连接云端 /api/tunnel/*，将手机/外网请求转发给本机子工作台
     - --backup-cloud                拉取云端 state.json 存到 cloud_backups/
     - --deploy-cloud                一键发布前端（工作台.html + _sync.js + modules/*）到已升级的云端
"""
import argparse
import base64
import hashlib
import json
import mimetypes
import os
import random
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        if sys.stderr is not None:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def setup_windowless_logging():
    """在 pythonw.exe 无控制台模式下，将 stdout/stderr 重定向到 logs/local_server.log"""
    if sys.stdout is not None and sys.stderr is not None:
        return
    log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, "local_server.log")
    try:
        if os.path.exists(log_file) and os.path.getsize(log_file) > 2 * 1024 * 1024:
            bak = log_file + ".1"
            if os.path.exists(bak):
                os.remove(bak)
            os.replace(log_file, bak)
        fh = open(log_file, "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = fh
        if sys.stderr is None:
            sys.stderr = fh
    except Exception:
        pass


setup_windowless_logging()

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import ai_service  # noqa: E402
import todo_ai_service  # noqa: E402
import harness_hub_service  # noqa: E402


SRC_DIR = os.path.join(ROOT, "src")
MODULES_DIR = os.path.join(ROOT, "modules")
MODULES_CFG_FILE = os.path.join(ROOT, "modules.local.json")
HTML_CANDIDATES = ("工作台.html", "index.html")
SYNC_FILE = os.path.join(SRC_DIR, "_sync.js")
DEV_DATA_DIR = os.path.join(ROOT, "dev_data")
STATE_FILE = os.path.join(DEV_DATA_DIR, "state.json")
BACKUP_DIR = os.path.join(DEV_DATA_DIR, "backup", "auto")
CLOUD_BACKUP_DIR = os.path.join(ROOT, "cloud_backups")
CONFIG_FILE = os.path.join(ROOT, "config.local.json")

BACKUP_KEEP = 40
SHRINK_MIN = 5
SHRINK_RATIO = 0.4

LOCK = threading.Lock()
STATE = {"rev": 0, "data": None, "updatedAt": 0, "client": "", "hash": ""}

RUNTIME = {
    "mode": "local",
    "host": "127.0.0.1",
    "port": 8099,
    "cloud_url": "",
    "sharecode": "",
    "tunnel_token": "",
    "deploy_token": "",
    "tunnel_enabled": True,
    "proxy_timeout": 12,
}

TUNNEL_STATUS = {
    "connected": False,
    "lastOk": 0,
    "lastErr": "",
    "requestsHandled": 0,
}

# 用于代理本地子服务（绕过系统代理/Clash）
LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ---------------- 配置与工具 ----------------

def load_config():
    cfg = {
        "cloud_url": "",
        "sharecode": "",
        "host": "127.0.0.1",
        "local_port": 8099,
        "proxy_port": 8088,
        "proxy_timeout": 12,
        "tunnel_enabled": True,
        "tunnel_token": "",
        "deploy_token": "",
        }
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                cfg.update(raw)
        except Exception as e:
            print("[config] 读取 %s 失败: %s" % (CONFIG_FILE, e), flush=True)
    return cfg


def html_path():
    for name in HTML_CANDIDATES:
        p = os.path.join(SRC_DIR, name)
        if os.path.exists(p):
            return p
    return os.path.join(SRC_DIR, HTML_CANDIDATES[0])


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


# ---------------- 模块注册表与状态探测 ----------------

def load_modules_raw():
    items = []
    if os.path.exists(MODULES_CFG_FILE):
        try:
            with open(MODULES_CFG_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict) and isinstance(raw.get("modules"), list):
                items = list(raw["modules"])
        except Exception as e:
            print("[modules] 读取 modules.local.json 失败: %s" % e, flush=True)

    seen_ids = {m.get("id") for m in items if isinstance(m, dict)}

    # 自动扫描 modules/<id>/index.html 纯前端 Skill 子工作台
    if os.path.isdir(MODULES_DIR):
        for entry in sorted(os.listdir(MODULES_DIR)):
            sub = os.path.join(MODULES_DIR, entry)
            idx = os.path.join(sub, "index.html")
            if not os.path.isdir(sub) or not os.path.isfile(idx):
                continue
            mid = re.sub(r"[^a-zA-Z0-9_-]", "_", entry).lower()
            if mid in seen_ids:
                continue
            manifest = {}
            mp = os.path.join(sub, "module.json")
            if os.path.isfile(mp):
                try:
                    manifest = json.load(open(mp, "r", encoding="utf-8"))
                except Exception:
                    manifest = {}
            items.append({
                "id": mid,
                "name": manifest.get("name") or entry,
                "subtitle": manifest.get("subtitle") or "静态模块 · 本地/云端通用",
                "icon": manifest.get("icon") or "grid",
                "type": "static-app",
                "staticDir": entry,
                "enabled": manifest.get("enabled", True),
                "remotePolicy": manifest.get("remotePolicy") or "full",
                "autoDiscovered": True,
            })
            seen_ids.add(mid)
    return items


def find_module(mid):
    for m in load_modules_raw():
        if m.get("id") == mid:
            return m
    return None


def probe_local_service(mod):
    target = (mod.get("target") or "").rstrip("/")
    health_path = mod.get("healthPath") or "/"
    if not target:
        return False, None
    url = target + health_path
    try:
        req = urllib.request.Request(url, headers={"Accept-Encoding": "identity"}, method="GET")
        with LOCAL_OPENER.open(req, timeout=1.5) as resp:
            raw = resp.read(65536)
            return 200 <= resp.status < 400, raw
    except Exception:
        return False, None


def get_module_badge(mod, online, health_raw):
    # 可按需读取本地子服务 /api/health 返回的 badge 字段：{count, tone, title}
    if health_raw:
        try:
            data = json.loads(health_raw.decode("utf-8", "replace"))
            if isinstance(data, dict) and isinstance(data.get("badge"), dict):
                return data["badge"]
        except Exception:
            pass
    return None


def get_modules_status_list(for_remote=False):
    out = []
    for m in load_modules_raw():
        if not m.get("enabled", True):
            continue
        mtype = m.get("type") or "local-service"
        online = True
        badge = None
        if mtype == "local-service":
            online, raw = probe_local_service(m)
            badge = get_module_badge(m, online, raw)
            entry_url = "/m/%s/" % m["id"]
        elif mtype == "static-app":
            online = True
            entry_url = "/modules/%s/" % (m.get("staticDir") or m["id"])
        elif mtype == "native":
            online = True
            badge = get_module_badge(m, True, None)
            entry_url = ""
        else:
            online = True
            entry_url = m.get("url") or m.get("target") or ""

        item = {
            "id": m["id"],
            "name": m.get("name") or m["id"],
            "subtitle": m.get("subtitle") or "",
            "icon": m.get("icon") or "grid",
            "type": mtype,
            "viewId": m.get("viewId") or "",
            "entryUrl": entry_url,
            "online": online,
            "badge": badge,
            "canStart": bool(m.get("startCmd")),
            "remotePolicy": m.get("remotePolicy") or "full",
            "injectTheme": bool(m.get("injectTheme")),
            "autoDiscovered": bool(m.get("autoDiscovered")),
        }
        if not for_remote:
            item["target"] = m.get("target") or ""
        out.append(item)
    return out


def start_local_module(mid):
    mod = find_module(mid)
    if not mod:
        return {"ok": False, "error": "模块不存在：%s" % mid}
    if mod.get("type") != "local-service":
        return {"ok": False, "error": "该模块不需要启动进程"}
    online, _ = probe_local_service(mod)
    if online:
        return {"ok": True, "online": True, "message": "%s 已在运行中" % mod.get("name")}
    cmd = mod.get("startCmd")
    if not cmd:
        return {"ok": False, "error": "该模块未配置启动命令"}
    args = [cmd] + list(mod.get("startArgs") or [])
    cwd = mod.get("startCwd") or ROOT
    if cmd.lower() in ("python", "pythonw"):
        # 使用 python.exe + CREATE_NO_WINDOW：既无黑框，又避免 pythonw 下 stdout=None 导致子脚本崩溃
        py_dir = os.path.dirname(sys.executable)
        py_exe = os.path.join(py_dir, "python.exe")
        args[0] = py_exe if os.path.isfile(py_exe) else sys.executable
    CREATE_NO_WINDOW = 0x08000000
    CREATE_NEW_PROCESS_GROUP = 0x00000200
    try:
        subprocess.Popen(args, cwd=cwd,
                         creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
                         stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        return {"ok": False, "error": "启动失败：%s" % e}
    for _ in range(20):
        time.sleep(0.35)
        ok, _ = probe_local_service(mod)
        if ok:
            return {"ok": True, "online": True, "message": "%s 启动成功" % mod.get("name")}
    return {"ok": True, "online": False, "message": "已拉起进程，服务正在初始化中，请稍后刷新"}


def ensure_autostart_modules():
    """后台静默拉起配置了 autoStart=true 的本地子服务"""
    started_any = False
    for m in load_modules_raw():
        if not m.get("enabled", True) or not m.get("autoStart") or m.get("type") != "local-service":
            continue
        online, _ = probe_local_service(m)
        if not online:
            print("[autostart] 正在静默拉起子工作台: %s ..." % m.get("name"), flush=True)
            res = start_local_module(m["id"])
            print("[autostart] %s -> %s" % (m.get("name"), res.get("message") or res.get("error")), flush=True)
            if res.get("online"):
                started_any = True
    # 若在 proxy 模式下新拉起了子服务，立刻向云端补报一次最新模块在线状态
    if started_any and RUNTIME.get("mode") == "proxy" and RUNTIME.get("tunnel_token") and RUNTIME.get("cloud_url"):
        try:
            reg_body = json.dumps({
                "modules": get_modules_status_list(for_remote=True),
                "hostTime": int(time.time() * 1000),
            }, ensure_ascii=False).encode("utf-8")
            upstream_request("POST", "/api/tunnel/register", body=reg_body,
                             content_type="application/json; charset=utf-8",
                             extra_headers={"X-Tunnel-Token": RUNTIME["tunnel_token"]}, timeout=8)
        except Exception:
            pass


# ---------------- 子工作台同源代理 + 统一主题注入 ----------------

UNIFIED_THEME_CSS = """<style id="wb-theme-unifier">
/* 统一子工作台视觉为主工作台浅紫粉标准 */
:root {
  color-scheme: light !important;
  --bg: #f5f4fa !important;
  --card: #ffffff !important;
  --line: #e5e1ef !important;
  --text: #2a2340 !important;
  --sub: #655c7a !important;
  --ok: #159464 !important;
  --run: #6a4ae8 !important;
  --wait: #8a819c !important;
  --warn: #b8791a !important;
  --err: #d94353 !important;
}
body {
  background:
    radial-gradient(900px 500px at 12% -8%, rgba(168,135,255,.13), transparent 60%),
    radial-gradient(800px 520px at 92% 4%, rgba(255,107,168,.10), transparent 62%),
    radial-gradient(700px 600px at 50% 108%, rgba(77,217,208,.07), transparent 60%),
    #f5f4fa !important;
  color: #2a2340 !important;
  font-family: "HarmonyOS Sans SC","PingFang SC","Microsoft YaHei UI","Segoe UI",system-ui,sans-serif !important;
}
::-webkit-scrollbar{width:8px;height:8px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:#d5cfe4;border-radius:9px}
::-webkit-scrollbar-thumb:hover{background:#bdb3d3}
header {
  background: rgba(255,255,255,.88) !important;
  backdrop-filter: blur(14px) saturate(1.2) !important;
  border-bottom: 1px solid #e5e1ef !important;
}
.profiles {
  background: rgba(251,250,255,.92) !important;
  border-bottom: 1px solid #e5e1ef !important;
}
.card, .panel, .box, .section, .pane {
  background: #ffffff !important;
  border-color: #e5e1ef !important;
  border-radius: 14px !important;
  box-shadow: 0 8px 26px rgba(72,52,120,.08) !important;
}
button, .btn {
  border-radius: 10px !important;
  font-family: inherit !important;
  font-weight: 700 !important;
  transition: .15s !important;
}
button:not(.btn-del):not(.btn-danger):not(.ghost):not(.btn-ghost):not(.secondary):not(.close):not(.rm):not(.dir-rm):not(.mini):not(.wb-seg-btn):not([data-variant="ghost"]) {
  background: linear-gradient(135deg, #f0397f, #6a4ae8) !important;
  border-color: transparent !important;
  color: #ffffff !important;
  box-shadow: 0 4px 14px rgba(240,57,127,.22) !important;
}
button:not(.btn-del):not(.btn-danger):not(.ghost):not(.btn-ghost):not(.secondary):not(.close):not(.rm):not(.dir-rm):not(.mini):not(.wb-seg-btn):not([data-variant="ghost"]):hover {
  filter: brightness(1.06) !important;
}
button.btn-ghost {
  background: #f8f6fd !important;
  border: 1px solid #cfc8e0 !important;
  color: #655c7a !important;
  box-shadow: none !important;
}
button.btn-ghost:hover {
  border-color: #7a56cf !important;
  color: #6a4ae8 !important;
}
button.dir-rm {
  background: transparent !important;
  border: none !important;
  color: #8a819c !important;
  box-shadow: none !important;
}
button.dir-rm:hover {
  background: rgba(217,67,83,.10) !important;
  color: #d94353 !important;
}
input[type=text], input[type=number], select, textarea {
  background: #f8f6fd !important;
  border: 1px solid #e5e1ef !important;
  border-radius: 9px !important;
  color: #2a2340 !important;
}
input:focus, select:focus, textarea:focus {
  border-color: rgba(240,57,127,.55) !important;
  box-shadow: 0 0 0 3px rgba(240,57,127,.12) !important;
  outline: none !important;
}
.badge {
  border-radius: 999px !important;
  background: rgba(122,86,207,.12) !important;
  color: #6a4ae8 !important;
}
.badge.run {
  background: rgba(21,148,100,.12) !important;
  color: #159464 !important;
}
.badge.err {
  background: rgba(217,67,83,.12) !important;
  color: #d94353 !important;
}
</style>
"""


def make_proxy_shim(mid):
    prefix = "/m/%s" % mid
    return """<script id="wb-proxy-shim">
(function(){
  var PREFIX = %s;
  var sc = '';
  try {
    var usp = new URLSearchParams(location.search || '');
    sc = usp.get('sharecode') || '';
  } catch (e) {}

  function rewrite(u) {
    if (typeof u !== 'string') return u;
    if (!u || /^(https?:|data:|blob:|mailto:|javascript:|#)/i.test(u)) return u;
    if (u.indexOf(PREFIX + '/') === 0) return appendSc(u);
    if (u.charAt(0) === '/') return appendSc(PREFIX + u);
    return u;
  }
  function appendSc(u) {
    if (!sc || u.indexOf('sharecode=') >= 0) return u;
    return u + (u.indexOf('?') >= 0 ? '&' : '?') + 'sharecode=' + encodeURIComponent(sc);
  }

  var _fetch = window.fetch;
  if (_fetch) {
    window.fetch = function(input, init) {
      if (typeof input === 'string') {
        input = rewrite(input);
      } else if (input && typeof input === 'object' && input.url) {
        try {
          var parsed = new URL(input.url, location.origin);
          if (parsed.origin === location.origin && parsed.pathname.indexOf(PREFIX + '/') !== 0) {
            input = new Request(rewrite(parsed.pathname + parsed.search), input);
          }
        } catch (e) {}
      }
      return _fetch.call(this, input, init);
    };
  }
  var _open = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function(method, url) {
    var args = Array.prototype.slice.call(arguments);
    args[1] = rewrite(url);
    return _open.apply(this, args);
  };
  var _winOpen = window.open;
  if (_winOpen) {
    window.open = function(url) {
      var args = Array.prototype.slice.call(arguments);
      if (typeof url === 'string') args[0] = rewrite(url);
      return _winOpen.apply(this, args);
    };
  }
  document.addEventListener('click', function(e) {
    var a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
    if (!a) return;
    var href = a.getAttribute('href') || '';
    if (href.charAt(0) === '/' && href.indexOf(PREFIX + '/') !== 0) {
      a.setAttribute('href', rewrite(href));
    }
  }, true);
})();
</script>
""" % json.dumps(prefix)


def inject_subapp_html(html_str, mid, inject_theme=False):
    shim = make_proxy_shim(mid)
    if re.search(r"<head[^>]*>", html_str, re.I):
        html_str = re.sub(r"(<head[^>]*>)", lambda m: m.group(1) + "\n" + shim, html_str, count=1, flags=re.I)
    else:
        html_str = shim + html_str
    if inject_theme:
        if re.search(r"</head>", html_str, re.I):
            html_str = re.sub(r"(</head>)", lambda m: UNIFIED_THEME_CSS + m.group(1), html_str, count=1, flags=re.I)
        else:
            html_str = html_str + UNIFIED_THEME_CSS
    return html_str


def proxy_to_module(mid, method, sub_path, body=None, req_headers=None, is_remote=False):
    mod = find_module(mid)
    if not mod or not mod.get("enabled", True):
        return 404, json.dumps({"error": "module not found", "id": mid}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", {}

    clean_path = (sub_path or "/").split("?")[0]
    if is_remote:
        policy = mod.get("remotePolicy") or "full"
        blocked = mod.get("remoteBlockPaths") or []
        if clean_path in blocked:
            return 403, json.dumps({"error": "blocked_remote", "message": "安全保护：已禁止外网调用 %s" % clean_path}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", {}
        if policy == "readonly" and method.upper() not in ("GET", "HEAD", "OPTIONS"):
            return 403, json.dumps({"error": "readonly_remote", "message": "该模块外网模式为只读"}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", {}

    # 去掉转发时网关带的 sharecode，避免干扰本地子服务
    parsed = urllib.parse.urlsplit(sub_path or "/")
    qs = [(k, v) for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True) if k != "sharecode"]
    target_path = parsed.path or "/"
    if qs:
        target_path += "?" + urllib.parse.urlencode(qs)

    target_base = (mod.get("target") or "").rstrip("/")
    if not target_base:
        return 502, json.dumps({"error": "no target configured"}).encode("utf-8"), "application/json; charset=utf-8", {}

    # 若入口页首次打开时子服务恰好未启动且配置了 startCmd，自动静默拉起一次
    if method.upper() == "GET" and clean_path in ("/", "/index.html") and mod.get("startCmd"):
        ok_now, _ = probe_local_service(mod)
        if not ok_now:
            start_local_module(mid)


    url = target_base + target_path
    fwd_headers = {"Accept-Encoding": "identity"}
    if req_headers:
        for hk in ("Content-Type", "Accept", "Cookie", "X-Admin-Token", "X-Session"):
            hv = req_headers.get(hk) or req_headers.get(hk.lower())
            if hv:
                fwd_headers[hk] = hv

    req = urllib.request.Request(url, data=body if method.upper() in ("POST", "PUT", "PATCH") else None,
                                 headers=fwd_headers, method=method.upper())
    try:
        req_timeout = int(mod.get("proxyTimeout") or (180 if method.upper() in ("POST", "PUT", "PATCH") else 30))
        with LOCAL_OPENER.open(req, timeout=req_timeout) as resp:
            status = resp.status
            raw = resp.read()
            ctype = resp.headers.get("Content-Type") or "application/octet-stream"
            extra = {}
            for hk in ("Content-Disposition", "Set-Cookie"):
                hv = resp.headers.get(hk)
                if hv:
                    extra[hk] = hv
    except urllib.error.HTTPError as e:
        status = e.code
        raw = e.read() if hasattr(e, "read") else b""
        ctype = (e.headers.get("Content-Type") if e.headers else None) or "application/json; charset=utf-8"
        extra = {}
    except Exception as e:
        err = json.dumps({
            "error": "module_offline",
            "id": mid,
            "name": mod.get("name"),
            "message": "%s 本地服务未启动或无法连接" % (mod.get("name") or mid),
            "detail": str(e),
        }, ensure_ascii=False).encode("utf-8")
        return 502, err, "application/json; charset=utf-8", {}

    if "text/html" in ctype.lower() and status == 200:
        html_str = raw.decode("utf-8", "replace")
        html_str = inject_subapp_html(html_str, mid, inject_theme=bool(mod.get("injectTheme")))
        raw = html_str.encode("utf-8")
        ctype = "text/html; charset=utf-8"

    return status, raw, ctype, extra


# ---------------- 本地隔离模式存储（与云端 server.py 三道闸一致） ----------------

def load_local_state():
    global STATE
    os.makedirs(DEV_DATA_DIR, exist_ok=True)
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                s = json.load(f)
            if isinstance(s, dict) and "rev" in s:
                STATE = s
                if not STATE.get("hash"):
                    STATE["hash"] = digest(STATE.get("data"))
        except Exception as e:
            print("[local-state] 读取失败: %s" % e, flush=True)


def save_local_state():
    os.makedirs(DEV_DATA_DIR, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(STATE, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, STATE_FILE)


def snapshot_local(tag=""):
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
        print("[local-state] 快照失败: %s" % e, flush=True)
        return None


# ---------------- 云端转发 / 备份 / 一键发布 ----------------

def build_upstream_url(req_path):
    base = RUNTIME["cloud_url"].rstrip("/")
    parsed = urllib.parse.urlsplit(req_path)
    qs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    sharecode = RUNTIME.get("sharecode") or ""
    if sharecode and not any(k == "sharecode" for k, _ in qs):
        qs.append(("sharecode", sharecode))
    query = urllib.parse.urlencode(qs)
    return "%s%s%s" % (base, parsed.path, ("?" + query) if query else "")


def upstream_request(method, req_path, body=None, content_type=None, extra_headers=None, timeout=None):
    url = build_upstream_url(req_path)
    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "User-Agent": "WorkbenchLocalProxy/2.0",
    }
    if content_type:
        headers["Content-Type"] = content_type
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    tout = float(timeout or RUNTIME.get("proxy_timeout") or 12)
    try:
        with urllib.request.urlopen(req, timeout=tout) as resp:
            ctype = resp.headers.get("Content-Type") or "application/json; charset=utf-8"
            return resp.status, resp.read(), ctype
    except urllib.error.HTTPError as e:
        ctype = (e.headers.get("Content-Type") if e.headers else None) or "application/json; charset=utf-8"
        raw = e.read() if hasattr(e, "read") else b""
        return e.code, raw, ctype
    except Exception as e:
        err = json.dumps({
            "error": "upstream_unreachable",
            "message": "无法连接到云端数据服务",
            "detail": str(e),
        }, ensure_ascii=False).encode("utf-8")
        return 502, err, "application/json; charset=utf-8"


def backup_cloud_state():
    if not RUNTIME.get("cloud_url"):
        print("[backup] 未配置 cloud_url（请检查 config.local.json）", flush=True)
        return 1
    code, raw, _ = upstream_request("GET", "/api/state?t=%d" % int(time.time() * 1000))
    if code != 200:
        print("[backup] 拉取云端状态失败: HTTP %d %s" % (code, raw.decode("utf-8", "replace")[:200]), flush=True)
        return 1
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception as e:
        print("[backup] 云端返回非 JSON: %s" % e, flush=True)
        return 1
    os.makedirs(CLOUD_BACKUP_DIR, exist_ok=True)
    t = time.localtime()
    rev = obj.get("rev", "x")
    fname = "cloud-state-%04d%02d%02d-%02d%02d%02d-r%s.json" % (
        t.tm_year, t.tm_mon, t.tm_mday, t.tm_hour, t.tm_min, t.tm_sec, rev
    )
    out = os.path.join(CLOUD_BACKUP_DIR, fname)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    print("[backup] 已备份云端状态 -> %s (rev=%s, counts=%s)" % (
        out, rev, json.dumps(obj.get("counts") or counts(obj.get("data")), ensure_ascii=False)
    ), flush=True)
    return 0


def deploy_frontend_to_cloud():
    if not RUNTIME.get("cloud_url") or not RUNTIME.get("deploy_token"):
        print("[deploy] 缺少 cloud_url 或 deploy_token，请检查 config.local.json", flush=True)
        return 1
    print("[deploy] 正在备份云端当前 state.json...", flush=True)
    backup_cloud_state()

    files = {}
    with open(html_path(), "rb") as f:
        files["工作台.html"] = {"b64": base64.b64encode(f.read()).decode("ascii")}
    with open(SYNC_FILE, "rb") as f:
        files["_sync.js"] = {"b64": base64.b64encode(f.read()).decode("ascii")}

    # 一并打包 modules/ 下的纯静态前端模块
    if os.path.isdir(MODULES_DIR):
        for root_d, _, fnames in os.walk(MODULES_DIR):
            for fn in fnames:
                fp = os.path.join(root_d, fn)
                rel = os.path.relpath(fp, ROOT).replace("\\", "/")
                if os.path.getsize(fp) > 2 * 1024 * 1024:
                    continue
                try:
                    with open(fp, "rb") as fh:
                        files[rel] = {"b64": base64.b64encode(fh.read()).decode("ascii")}
                except Exception:
                    pass

    payload = json.dumps({"files": files}, ensure_ascii=False).encode("utf-8")
    code, raw, _ = upstream_request(
        "POST",
        "/api/admin/deploy",
        body=payload,
        content_type="application/json; charset=utf-8",
        extra_headers={"X-Deploy-Token": RUNTIME["deploy_token"]},
        timeout=30,
    )
    if code == 200:
        print("[deploy] 发布成功！云端已更新：%s" % raw.decode("utf-8", "replace"), flush=True)
        return 0
    if code == 404:
        print("[deploy] 云端 server.py 尚未升级（返回 404）。请先按 cloud_deploy/云端部署说明.md 更新一次云端服务。", flush=True)
        return 1
    print("[deploy] 发布失败 HTTP %d: %s" % (code, raw.decode("utf-8", "replace")[:300]), flush=True)
    return 1


# ---------------- 桌面悬浮组件管理（desktop_widget.py） ----------------

WIDGET_SCRIPT = os.path.join(ROOT, "desktop_widget.py")
WIDGET_CONFIG_FILE = os.path.join(ROOT, "desktop_widget_config.json")
WIDGET_PID_FILE = os.path.join(ROOT, "logs", "desktop_widget.pid")
WIDGET_DEFAULT_CFG = {
    "enabled": False,
    "bgColor": "#f7f4ff",
    "accentColor": "#6a4ae8",
    "opacity": 0.86,
    "alwaysOnTop": False,
    "x": None,
    "y": None,
    "width": 356,
    "height": 580,
    "showDone": True,
}
_WIDGET_LOCK = threading.Lock()


def _read_widget_config():
    cfg = dict(WIDGET_DEFAULT_CFG)
    if os.path.exists(WIDGET_CONFIG_FILE):
        try:
            with open(WIDGET_CONFIG_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                cfg.update(raw)
        except Exception:
            pass
    try:
        cfg["opacity"] = max(0.30, min(1.0, float(cfg.get("opacity", 0.86))))
    except (TypeError, ValueError):
        cfg["opacity"] = 0.86
    cfg["alwaysOnTop"] = bool(cfg.get("alwaysOnTop", False))
    cfg["showDone"] = bool(cfg.get("showDone", True))
    cfg["enabled"] = bool(cfg.get("enabled", False))
    return cfg


def _save_widget_config(patch):
    with _WIDGET_LOCK:
        cfg = _read_widget_config()
        if isinstance(patch, dict):
            for k in WIDGET_DEFAULT_CFG:
                if k in patch:
                    cfg[k] = patch[k]
        try:
            cfg["opacity"] = max(0.30, min(1.0, float(cfg.get("opacity", 0.86))))
        except (TypeError, ValueError):
            cfg["opacity"] = 0.86
        cfg["alwaysOnTop"] = bool(cfg.get("alwaysOnTop", False))
        cfg["showDone"] = bool(cfg.get("showDone", True))
        cfg["enabled"] = bool(cfg.get("enabled", False))
        tmp = WIDGET_CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, WIDGET_CONFIG_FILE)
        return cfg


def _pid_alive(pid):
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        if os.name == "nt":
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                return False
            code = ctypes.c_ulong()
            ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
            ctypes.windll.kernel32.CloseHandle(h)
            return code.value == 259  # STILL_ACTIVE
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _get_widget_pid():
    if not os.path.exists(WIDGET_PID_FILE):
        return None
    try:
        with open(WIDGET_PID_FILE, "r", encoding="utf-8") as f:
            pid = int(f.read().strip())
        if _pid_alive(pid):
            return pid
    except Exception:
        pass
    return None


def _is_widget_running():
    return _get_widget_pid() is not None


def _get_widget_status():
    return {
        "ok": True,
        "running": _is_widget_running(),
        "pid": _get_widget_pid(),
        "config": _read_widget_config(),
    }


def _start_widget():
    if not os.path.isfile(WIDGET_SCRIPT):
        return {"ok": False, "error": "找不到 desktop_widget.py"}
    _save_widget_config({"enabled": True})
    if _is_widget_running():
        return {"ok": True, "alreadyRunning": True, "message": "桌面组件已在运行", "status": _get_widget_status()}

    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    exe = pyw if os.path.isfile(pyw) else sys.executable
    server_url = "http://%s:%d" % (RUNTIME.get("host") or "127.0.0.1", int(RUNTIME.get("port") or 8088))
    cmd = [exe, WIDGET_SCRIPT, "--server-url", server_url]
    kw = {
        "cwd": ROOT,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000  # DETACHED | NEW_GROUP | NO_WINDOW
    try:
        subprocess.Popen(cmd, **kw)
        for _ in range(12):
            time.sleep(0.25)
            if _is_widget_running():
                break
        return {"ok": True, "message": "桌面组件已启动", "status": _get_widget_status()}
    except Exception as e:
        return {"ok": False, "error": "启动桌面组件失败：%s" % e}


def _stop_widget(keep_enabled=False):
    if not keep_enabled:
        _save_widget_config({"enabled": False})
    pid = _get_widget_pid()
    if pid:
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True, timeout=8, creationflags=0x08000000,
                )
            else:
                os.kill(pid, 15)
        except Exception:
            pass
    try:
        if os.path.exists(WIDGET_PID_FILE):
            os.remove(WIDGET_PID_FILE)
    except Exception:
        pass
    return {"ok": True, "message": "桌面组件已关闭", "status": _get_widget_status()}


def _fetch_current_workbench_state():
    if RUNTIME["mode"] == "local":
        with LOCK:
            return {
                "ok": True,
                "rev": int(STATE.get("rev", 0)),
                "hash": STATE.get("hash") or digest(STATE.get("data")),
                "data": json.loads(json.dumps(STATE.get("data") or {"v": 2, "cards": []})),
            }
    code, raw, _ = upstream_request("GET", "/api/state?t=%d" % int(time.time() * 1000), timeout=8)
    if code != 200:
        return {"ok": False, "error": "无法读取工作台状态 (HTTP %d)" % code}
    try:
        obj = json.loads(raw.decode("utf-8", "replace"))
        return {
            "ok": True,
            "rev": int(obj.get("rev", 0)),
            "hash": obj.get("hash") or "",
            "data": obj.get("data") or {"v": 2, "cards": []},
        }
    except Exception as e:
        return {"ok": False, "error": "解析工作台状态失败：%s" % e}


def _save_workbench_state(data, base_rev, base_hash, client="desktop-widget"):
    if RUNTIME["mode"] == "local":
        with LOCK:
            cur_rev = int(STATE.get("rev", 0))
            snapshot_local()
            STATE["rev"] = cur_rev + 1
            STATE["data"] = data
            STATE["updatedAt"] = int(time.time() * 1000)
            STATE["client"] = client
            STATE["hash"] = digest(data)
            save_local_state()
            return 200, {"rev": STATE["rev"], "hash": STATE["hash"]}
    payload = json.dumps({
        "data": data,
        "baseRev": int(base_rev),
        "baseHash": str(base_hash or ""),
        "client": client,
    }, ensure_ascii=False).encode("utf-8")
    code, raw, _ = upstream_request("PUT", "/api/state", body=payload, content_type="application/json; charset=utf-8", timeout=10)
    try:
        return code, json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return code, {"raw": raw.decode("utf-8", "replace")[:200]}


def _build_widget_today_from_data(data):
    import datetime as _dt
    now = _dt.datetime.now()
    wd_names = ["一", "二", "三", "四", "五", "六", "日"]
    py_wd = now.weekday()  # Mon=0..Sun=6
    tk = str(py_wd + 1) if py_wd <= 4 else ""

    slots = {"morning": [], "afternoon": [], "evening": [], "afterwork": [], "backlog": []}
    cards = (data or {}).get("cards") or []
    for c in cards:
        if not isinstance(c, dict):
            continue
        days = c.get("days") or []
        if not isinstance(days, list):
            days = []
        if "standby" in days:
            continue
        valid_days = [str(d) for d in days if str(d) in ("1", "2", "3", "4", "5")]
        if tk and valid_days and tk not in valid_days:
            continue
        slot = str(c.get("slot") or "")
        if slot not in ("morning", "afternoon", "evening", "afterwork"):
            slot = "backlog"
        dur = str(c.get("dur") or "").strip()
        if dur and not re.search(r"[小时分钟hmHM]", dur):
            try:
                num = float(dur)
                dur = ("%g分" % num) if num >= 10 else ("%gh" % num)
            except ValueError:
                pass
        slots[slot].append({
            "id": str(c.get("id") or ""),
            "title": str(c.get("title") or ""),
            "status": str(c.get("status") or "todo"),
            "prio": str(c.get("prio") or "mid"),
            "tag": str(c.get("tag") or ""),
            "dur": dur,
        })

    return {
        "ok": True,
        "dateLabel": "%d月%d日 · 周%s" % (now.month, now.day, wd_names[py_wd]),
        "syncedAt": now.strftime("%H:%M:%S"),
        "slots": slots,
    }


def _get_widget_today():
    st = _fetch_current_workbench_state()
    if not st.get("ok"):
        return st
    return _build_widget_today_from_data(st.get("data"))


def _update_widget_card_status(card_id, new_status):
    import datetime as _dt
    if new_status not in ("todo", "doing", "paused", "done"):
        return {"ok": False, "error": "无效的状态值"}
    cid = str(card_id or "")
    for attempt in range(2):
        st = _fetch_current_workbench_state()
        if not st.get("ok"):
            return st
        data = st["data"]
        cards = data.get("cards") or []
        hit = None
        for c in cards:
            if isinstance(c, dict) and str(c.get("id")) == cid:
                hit = c
                break
        if hit is None:
            return {"ok": False, "error": "未找到该任务卡片（可能已被删除）"}
        was = hit.get("status") or "todo"
        hit["status"] = new_status
        if new_status == "done":
            if was != "done":
                hit["prevStatus"] = was
            hit["doneAt"] = _dt.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.000Z")
        else:
            hit["doneAt"] = ""
        code, resp = _save_workbench_state(data, st["rev"], st["hash"], client="desktop-widget")
        if code == 200:
            return _build_widget_today_from_data(data)
        if code != 409 or attempt == 1:
            return {"ok": False, "error": resp.get("message") or ("保存失败 HTTP %d" % code)}
    return {"ok": False, "error": "状态保存冲突，请重试"}



def dispatch_hub_api(method, full_path, body_bytes=b""):
    parsed = urllib.parse.urlsplit(full_path)
    clean_path = parsed.path
    qs = urllib.parse.parse_qs(parsed.query)

    if method == "GET":
        if clean_path == "/api/hub/overview":
            return 200, harness_hub_service.get_overview()
        if clean_path == "/api/hub/config":
            return 200, harness_hub_service.get_config_panel_state()
        if clean_path == "/api/hub/task":
            tid = (qs.get("id") or [""])[0]
            ref = (qs.get("refresh") or ["1"])[0] not in ("0", "false", "no")
            res = harness_hub_service.get_task_detail(tid, refresh=ref)
            return (200 if res.get("ok") else 404), res
        if clean_path == "/api/hub/artifact":
            ap = (qs.get("path") or [""])[0]
            res = harness_hub_service.read_artifact(ap)
            return (200 if res.get("ok") else 400), res
        if clean_path == "/api/hub/cli-login-status":
            hid = (qs.get("harness") or [""])[0]
            res = harness_hub_service.get_cli_login_status(hid)
            return (200 if res.get("ok") else 400), res
        return 404, {"ok": False, "error": "not found"}

    if method == "POST":
        try:
            j = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
        except Exception:
            j = {}
        if clean_path == "/api/hub/config":
            return 200, harness_hub_service.save_config(j.get("config") or j)
        if clean_path == "/api/hub/projects/save":
            res = harness_hub_service.save_project(j.get("name") or "", j.get("path") or "")
            return (200 if res.get("ok") else 400), res
        if clean_path == "/api/hub/wake":
            res = harness_hub_service.wake_harness(j.get("harness") or "", j.get("sessionId") or "")
            return (200 if res.get("ok") else 400), res
        if clean_path == "/api/hub/cli-login":
            res = harness_hub_service.launch_cli_login(str(j.get("harness") or ""))
            return (200 if res.get("ok") else 400), res
        if clean_path == "/api/hub/cli-login-cancel":
            res = harness_hub_service.cancel_cli_login(str(j.get("harness") or ""))
            return (200 if res.get("ok") else 400), res
        if clean_path == "/api/hub/artifact-open":
            res = harness_hub_service.open_artifact_local(str(j.get("path") or ""), reveal=bool(j.get("reveal", True)))
            return (200 if res.get("ok") else 400), res
        if clean_path == "/api/hub/tasks/create":
            res = harness_hub_service.create_single_task(j)
            return (200 if res.get("ok") else 400), res
        if clean_path == "/api/hub/tasks/import":
            res = harness_hub_service.import_native_session(j.get("harness") or "antigravity", j.get("sessionId") or "")
            return (200 if res.get("ok") else 400), res
        if clean_path == "/api/hub/tasks/model":
            res = harness_hub_service.update_task_model(
                j.get("taskId") or "",
                j.get("model") or "",
            )
            return (200 if res.get("ok") else 400), res
        if clean_path == "/api/hub/tasks/send":
            res = harness_hub_service.send_task_message(
                j.get("taskId") or "",
                j.get("text") or "",
                attachments=j.get("attachments"),
                model=j.get("model") or "",
            )
            return (200 if res.get("ok") else 400), res
        if clean_path == "/api/hub/attachments/upload":
            res = harness_hub_service.save_attachment(
                j.get("name") or "",
                j.get("mime") or "",
                j.get("dataB64") or "",
            )
            return (200 if res.get("ok") else 400), res
        if clean_path == "/api/hub/tasks/archive":
            res = harness_hub_service.archive_task(j.get("taskId") or "", archived=bool(j.get("archived", True)))
            return (200 if res.get("ok") else 400), res
        if clean_path == "/api/hub/collab/plan":
            res = harness_hub_service.plan_collab(j.get("goal") or "", j.get("projectId") or "")
            return (200 if res.get("ok") else 400), res
        if clean_path == "/api/hub/collab/start":
            res = harness_hub_service.start_collab(j)
            return (200 if res.get("ok") else 400), res
        if clean_path == "/api/hub/collab/gate":
            res = harness_hub_service.resume_collab_gate(j.get("taskId") or "", j.get("nodeId") or "")
            return (200 if res.get("ok") else 400), res
        return 404, {"ok": False, "error": "not found"}

    return 405, {"ok": False, "error": "method not allowed"}


# ---------------- 后台反向隧道客户端（供外网跨端访问本机工作台） ----------------

def handle_tunnel_request(req_obj):
    method = (req_obj.get("method") or "GET").upper()
    path = req_obj.get("path") or "/"
    body_b64 = req_obj.get("body_b64") or ""
    body = base64.b64decode(body_b64) if body_b64 else b""
    headers = req_obj.get("headers") or {}

    clean_path = path.split("?")[0]

    # 1. /api/modules
    if clean_path == "/api/modules" and method == "GET":
        res = {"ok": True, "remote": True, "hostOnline": True, "modules": get_modules_status_list(for_remote=True)}
        return 200, json.dumps(res, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", {}

    # 2. /api/modules/<id>/start（允许远程一键拉起）
    m_start = re.match(r"^/api/modules/([^/]+)/start$", clean_path)
    if m_start and method == "POST":
        res = start_local_module(m_start.group(1))
        return 200 if res.get("ok") else 400, json.dumps(res, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", {}


    # 2.5 /api/hub/attachments/... & /api/hub/...（多 Harness 中控台透传）
    if clean_path.startswith("/api/hub/attachments/") and method == "GET":
        rel = urllib.parse.unquote(clean_path[len("/api/hub/attachments/"):])
        info = harness_hub_service.get_attachment_file(rel)
        if not info.get("ok"):
            return int(info.get("status") or 404), json.dumps(info, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", {}
        with open(info["path"], "rb") as fb:
            raw_b = fb.read()
        return 200, raw_b, info.get("mime") or "application/octet-stream", {}

    if clean_path == "/api/hub/artifact-raw" and method == "GET":
        ap = (urllib.parse.parse_qs(urllib.parse.urlsplit(path).query).get("path") or [""])[0]
        info = harness_hub_service.get_artifact_raw(ap)
        if not info.get("ok"):
            return int(info.get("status") or 403), json.dumps({"ok": False, "error": info.get("error") or "forbidden"}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", {}
        with open(info["path"], "rb") as f:
            raw_bytes = f.read()
        return 200, raw_bytes, info["mime"], {"Cache-Control": "private, max-age=3600"}

    if clean_path.startswith("/api/hub/"):
        code, res = dispatch_hub_api(method, path, body_bytes=body)
        return code, json.dumps(res, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", {}

    # 3. /m/<id>/...
    m = re.match(r"^/m/([^/]+)(/.*)?$", path)
    if m:
        mid = m.group(1)
        sub_path = m.group(2) or "/"
        return proxy_to_module(mid, method, sub_path, body=body, req_headers=headers, is_remote=True)

    return 404, json.dumps({"error": "unsupported tunnel path", "path": path}).encode("utf-8"), "application/json; charset=utf-8", {}


def tunnel_worker_loop():
    token = RUNTIME.get("tunnel_token") or ""
    if not token or not RUNTIME.get("cloud_url"):
        return
    hdrs = {"X-Tunnel-Token": token}
    last_reg = 0.0
    last_snap = 0.0
    warned_404 = False

    while True:
        try:
            now = time.time()
            # 每 25 秒上报一次本机已注册模块状态
            if now - last_reg >= 25:
                reg_body = json.dumps({
                    "modules": get_modules_status_list(for_remote=True),
                    "hostTime": int(now * 1000),
                }, ensure_ascii=False).encode("utf-8")
                c, _, _ = upstream_request("POST", "/api/tunnel/register", body=reg_body,
                                           content_type="application/json; charset=utf-8",
                                           extra_headers=hdrs, timeout=8)
                if c == 404:
                    TUNNEL_STATUS["connected"] = False
                    TUNNEL_STATUS["lastErr"] = "云端尚未升级隧道服务"
                    if not warned_404:
                        print("[tunnel] 云端尚未部署隧道接口（升级 cloud_deploy/server.py 后将自动连通）", flush=True)
                        warned_404 = True
                    time.sleep(60)
                    continue
                if c == 200:
                    warned_404 = False
                    last_reg = now
                    TUNNEL_STATUS["connected"] = True
                    TUNNEL_STATUS["lastOk"] = int(now * 1000)
                    TUNNEL_STATUS["lastErr"] = ""

            # 长轮询拉取远程请求（云端最多 hold 15s）
            code, raw, _ = upstream_request("GET", "/api/tunnel/pull?wait=15",
                                            extra_headers=hdrs, timeout=22)
            if code == 204:
                TUNNEL_STATUS["connected"] = True
                TUNNEL_STATUS["lastOk"] = int(time.time() * 1000)
                continue
            if code == 200 and raw:
                req_obj = json.loads(raw.decode("utf-8"))
                req_id = req_obj.get("id")
                if req_id:
                    st, resp_raw, ctype, extra = handle_tunnel_request(req_obj)
                    TUNNEL_STATUS["requestsHandled"] += 1
                    reply = json.dumps({
                        "id": req_id,
                        "status": st,
                        "contentType": ctype,
                        "headers": extra,
                        "body_b64": base64.b64encode(resp_raw).decode("ascii"),
                    }, ensure_ascii=False).encode("utf-8")
                    upstream_request("POST", "/api/tunnel/reply", body=reply,
                                     content_type="application/json; charset=utf-8",
                                     extra_headers=hdrs, timeout=20)
                continue
            if code == 404:
                TUNNEL_STATUS["connected"] = False
                time.sleep(60)
                continue
            TUNNEL_STATUS["connected"] = False
            TUNNEL_STATUS["lastErr"] = "HTTP %d" % code
            time.sleep(5)
        except Exception as e:
            TUNNEL_STATUS["connected"] = False
            TUNNEL_STATUS["lastErr"] = str(e)[:120]
            time.sleep(6)


# ---------------- 主页面注入 ----------------

def make_boot_script():
    mode = RUNTIME["mode"]
    env = {
        "mode": mode,
        "local": True,
        "label": "本地隔离" if mode == "local" else "本地→云端",
        "tip": "隔离开发模式：仅读写本地 dev_data/state.json，不触碰云端"
               if mode == "local"
               else "本地前端 + 云端数据代理模式：改动实时同步到云端",
    }
    return """<script>
(function(){
  var q = location.search || '';
  window.__WBQ = q;
  window.__WB_ENV = %s;
  window.__WB_LOCAL_MODE = %s;
  document.write('<script src="/_sync.js' + q + '"><\\/script>');
})();
</script>
""" % (json.dumps(env, ensure_ascii=False), json.dumps(mode))


def inject(html: str) -> str:
    if "/_sync.js" in html:
        return html
    boot = make_boot_script()
    pos = html.rfind("<script")
    if pos > 0:
        return html[:pos] + boot + html[pos:]
    if "</body>" in html:
        return html.replace("</body>", boot + "</body>", 1)
    return html + boot


# ---------------- HTTP 处理器 ----------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "WorkbenchLocal/2.0"

    def log_message(self, fmt, *args):
        msg = fmt % args
        if any(k in msg for k in ("/api/local-info", "/api/state?t=", "/api/widget/today")):
            return
        print("[%s] %s - %s" % (RUNTIME["mode"], self.address_string(), msg), flush=True)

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

    def _serve_static_module(self, req_path):
        # /modules/<dir>/<file>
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
            raw = f.read()
        return self._send(200, raw, ctype)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Admin-Token, X-Session")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?")[0]

        if path in ("/", "/index.html"):
            try:
                with open(html_path(), "r", encoding="utf-8") as f:
                    html = f.read()
            except FileNotFoundError:
                return self._send(404, "src/工作台.html 不存在", "text/plain; charset=utf-8")
            return self._send(200, inject(html), "text/html; charset=utf-8")

        if path == "/_sync.js":
            try:
                with open(SYNC_FILE, "r", encoding="utf-8") as f:
                    js = f.read()
            except FileNotFoundError:
                return self._send(404, "// missing src/_sync.js", "application/javascript; charset=utf-8")
            return self._send(200, js, "application/javascript; charset=utf-8")

        if path == "/favicon.ico":
            ico = os.path.join(SRC_DIR, "favicon.ico")
            if os.path.isfile(ico):
                with open(ico, "rb") as f:
                    return self._send(200, f.read(), "image/x-icon")
            return self._send(204, b"", "image/x-icon")

        if path == "/favicon.png":
            png = os.path.join(SRC_DIR, "favicon.png")
            if os.path.isfile(png):
                with open(png, "rb") as f:
                    return self._send(200, f.read(), "image/png")
            return self._send(404, b"", "image/png")

        if path == "/manifest.json":
            return self._json(200, {
                "name": "个人工作台",
                "short_name": "工作台",
                "start_url": "/",
                "display": "standalone",
                "background_color": "#f5f4fa",
                "theme_color": "#6a4ae8",
                "icons": [
                    {"src": "/favicon.png?v=3", "sizes": "256x256", "type": "image/png"},
                    {"src": "/favicon.ico?v=3", "sizes": "16x16 32x32 48x48 64x64 128x128 256x256", "type": "image/x-icon"},
                ],
            })

        # 静态子模块托管
        if path.startswith("/modules/"):
            return self._serve_static_module(path)

        # 子工作台同源反向代理 /m/<id>/...
        m_proxy = re.match(r"^/m/([^/]+)(/.*)?$", self.path)
        if m_proxy:
            mid = m_proxy.group(1)
            sub_path = m_proxy.group(2) or "/"
            st, raw, ctype, extra = proxy_to_module(mid, "GET", sub_path, req_headers=self.headers, is_remote=False)
            return self._send(st, raw, ctype, extra_headers=extra)

        if path == "/api/local-info":
            return self._json(200, {
                "ok": True,
                "mode": RUNTIME["mode"],
                "port": RUNTIME["port"],
                "host": RUNTIME["host"],
                "tunnel": TUNNEL_STATUS,
            })

        if path == "/api/modules":
            return self._json(200, {
                "ok": True,
                "remote": False,
                "hostOnline": True,
                "mode": RUNTIME["mode"],
                "tunnel": TUNNEL_STATUS,
                "modules": get_modules_status_list(for_remote=False),
            })

        if path == "/api/ai/config":
            return self._json(200, {"ok": True, "config": ai_service.get_config(mask_secret=True)})

        if path == "/api/widget/status":
            return self._json(200, _get_widget_status())

        if path == "/api/widget/config":
            return self._json(200, {"ok": True, "config": _read_widget_config(), "running": _is_widget_running()})

        if path == "/api/widget/today":
            return self._json(200, _get_widget_today())

        if path.startswith("/api/hub/artifact-raw"):
            ap = (urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("path") or [""])[0]
            info = harness_hub_service.get_artifact_raw(ap)
            if not info.get("ok"):
                return self._json(int(info.get("status") or 403), {"ok": False, "error": info.get("error") or "forbidden"})
            with open(info["path"], "rb") as f:
                raw_bytes = f.read()
            return self._send(200, raw_bytes, info["mime"], extra_headers={"Cache-Control": "private, max-age=3600"})

        if path.startswith("/api/hub/attachments/"):
            rel = urllib.parse.unquote(path[len("/api/hub/attachments/"):])
            info = harness_hub_service.get_attachment_file(rel)
            if not info.get("ok"):
                return self._json(int(info.get("status") or 404), info)
            with open(info["path"], "rb") as fb:
                raw_b = fb.read()
            return self._send(200, raw_b, info.get("mime") or "application/octet-stream")

        if path.startswith("/api/hub/"):
            code, res = dispatch_hub_api("GET", self.path)
            return self._json(code, res)


        if path == "/api/health":
            if RUNTIME["mode"] == "local":
                with LOCK:
                    return self._json(200, {
                        "ok": True,
                        "mode": "local",
                        "rev": STATE.get("rev", 0),
                        "counts": counts(STATE.get("data")),
                        "dataFile": os.path.relpath(STATE_FILE, ROOT),
                    })
            code, raw, _ = upstream_request("GET", "/api/health")
            up = {}
            try:
                up = json.loads(raw.decode("utf-8"))
            except Exception:
                up = {"raw": raw.decode("utf-8", "replace")[:200]}
            return self._json(200, {
                "ok": True,
                "mode": "proxy",
                "upstream": RUNTIME["cloud_url"],
                "upstreamStatus": code,
                "upstreamOk": code == 200 and bool(up.get("ok")),
                "rev": up.get("rev"),
                "counts": up.get("counts"),
                "tunnel": TUNNEL_STATUS,
            })

        # 其余 /api/* 在 proxy 模式下转发给 WorkBuddy 云端（如 /api/state, /api/backups）
        if RUNTIME["mode"] == "proxy" and path.startswith("/api/"):
            code, raw, ctype = upstream_request("GET", self.path)
            return self._send(code, raw, ctype)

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
                            "name": f,
                            "size": st.st_size,
                            "mtime": int(st.st_mtime * 1000),
                            "rev": s.get("rev"),
                            "counts": counts(s.get("data")),
                        })
                    except Exception:
                        continue
            return self._json(200, {"dir": "dev_data/backup/auto", "count": len(items), "items": items})

        return self._json(404, {"error": "not found"})

    def do_PUT(self):
        path = self.path.split("?")[0]
        m_proxy = re.match(r"^/m/([^/]+)(/.*)?$", self.path)
        if m_proxy:
            mid = m_proxy.group(1)
            sub_path = m_proxy.group(2) or "/"
            st, raw, ctype, extra = proxy_to_module(mid, "PUT", sub_path, body=self._read_body(),
                                                    req_headers=self.headers, is_remote=False)
            return self._send(st, raw, ctype, extra_headers=extra)

        if RUNTIME["mode"] == "proxy" and path.startswith("/api/"):
            raw = self._read_body()
            ctype = self.headers.get("Content-Type") or "application/json; charset=utf-8"
            code, resp_raw, resp_ctype = upstream_request("PUT", self.path, body=raw, content_type=ctype)
            return self._send(code, resp_raw, resp_ctype)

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

            if cur_data == data:
                return self._json(200, {"rev": cur_rev, "hash": STATE.get("hash") or digest(cur_data), "unchanged": True})

            if not force:
                base_hash = str(body.get("baseHash") or "")
                cur_hash = STATE.get("hash") or digest(cur_data)
                cloud_empty = not isinstance(cur_data, dict) or not (cur_data.get("cards") or [])
                hash_ok = (base_hash == cur_hash) if base_hash else cloud_empty
                if base_rev != cur_rev or not hash_ok:
                    return self._json(409, {
                        "error": "stale",
                        "rev": cur_rev,
                        "hash": cur_hash,
                        "data": cur_data,
                        "updatedAt": STATE.get("updatedAt", 0),
                        "counts": counts(cur_data),
                        "message": "数据已被其他窗口更新，当前版本已过期",
                    })

                old_n = len((cur_data or {}).get("cards") or [])
                new_n = len(data.get("cards") or [])
                intent_clear = clear_intent and new_n == 0
                if old_n > 0 and new_n == 0 and not intent_clear:
                    return self._json(409, {
                        "error": "guard",
                        "guard": "empty",
                        "rev": cur_rev,
                        "hash": cur_hash,
                        "data": cur_data,
                        "counts": counts(cur_data),
                        "message": "这次提交会把 %d 张卡片全部清空" % old_n,
                    })
                if not intent_clear and old_n >= SHRINK_MIN and (old_n - new_n) >= SHRINK_MIN and \
                        (old_n - new_n) / float(old_n) >= SHRINK_RATIO:
                    return self._json(409, {
                        "error": "guard",
                        "guard": "shrink",
                        "rev": cur_rev,
                        "hash": cur_hash,
                        "data": cur_data,
                        "counts": counts(cur_data),
                        "message": "这次提交会让卡片从 %d 张降到 %d 张" % (old_n, new_n),
                    })

            snap = snapshot_local()
            STATE["rev"] = cur_rev + 1
            STATE["data"] = data
            STATE["updatedAt"] = int(time.time() * 1000)
            STATE["client"] = client
            STATE["hash"] = digest(data)
            save_local_state()
            print("[local-push] rev %d->%d client=%s snap=%s" % (cur_rev, STATE["rev"], client, "yes" if snap else "no"), flush=True)
            return self._json(200, {"rev": STATE["rev"], "hash": STATE["hash"], "updatedAt": STATE["updatedAt"]})

    def do_POST(self):
        path = self.path.split("?")[0]

        m_proxy = re.match(r"^/m/([^/]+)(/.*)?$", self.path)
        if m_proxy:
            mid = m_proxy.group(1)
            sub_path = m_proxy.group(2) or "/"
            st, raw, ctype, extra = proxy_to_module(mid, "POST", sub_path, body=self._read_body(),
                                                    req_headers=self.headers, is_remote=False)
            return self._send(st, raw, ctype, extra_headers=extra)

        if path == "/api/local-shutdown":
            self._read_body()
            self._json(200, {"ok": True, "message": "服务即将关闭"})
            threading.Timer(0.15, self.server.shutdown).start()
            return

        m_start = re.match(r"^/api/modules/([^/]+)/start$", path)
        if m_start:
            self._read_body()
            res = start_local_module(m_start.group(1))
            return self._json(200 if res.get("ok") else 400, res)

        if path == "/api/modules/save":
            try:
                body = json.loads(self._read_body().decode("utf-8"))
                mods = body.get("modules")
                if not isinstance(mods, list):
                    return self._json(400, {"error": "invalid modules list"})
                tmp = MODULES_CFG_FILE + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({"modules": mods}, f, ensure_ascii=False, indent=2)
                os.replace(tmp, MODULES_CFG_FILE)
                return self._json(200, {"ok": True, "modules": get_modules_status_list(for_remote=False)})
            except Exception as e:
                return self._json(400, {"error": str(e)})

        if path == "/api/ai/config":
            try:
                j = json.loads(self._read_body().decode("utf-8"))
            except Exception:
                j = {}
            res = ai_service.save_config(j.get("config") or j)
            return self._json(200 if res.get("ok") else 400, res)

        if path == "/api/ai/test":
            try:
                j = json.loads(self._read_body().decode("utf-8"))
            except Exception:
                j = {}
            return self._json(200, ai_service.test_ai_connection(j.get("config") or j))

        if path == "/api/ai/schedule":
            try:
                j = json.loads(self._read_body().decode("utf-8"))
            except Exception:
                j = {}
            return self._json(200, todo_ai_service.plan_weekly_schedule(j.get("cards") or [], today_weekday=j.get("todayWeekday")))

        if path == "/api/widget/start":
            self._read_body()
            res = _start_widget()
            return self._json(200 if res.get("ok") else 400, res)

        if path == "/api/widget/stop":
            self._read_body()
            return self._json(200, _stop_widget(keep_enabled=False))

        if path == "/api/widget/config":
            try:
                j = json.loads(self._read_body().decode("utf-8"))
            except Exception:
                j = {}
            cfg = _save_widget_config(j.get("config") or j)
            return self._json(200, {"ok": True, "config": cfg, "running": _is_widget_running()})

        if path == "/api/widget/card-status":
            try:
                j = json.loads(self._read_body().decode("utf-8"))
            except Exception:
                j = {}
            res = _update_widget_card_status(j.get("id"), j.get("status"))
            return self._json(200 if res.get("ok") else 400, res)

        if path.startswith("/api/hub/"):
            code, res = dispatch_hub_api("POST", self.path, body_bytes=self._read_body())
            return self._json(code, res)



        if RUNTIME["mode"] == "proxy" and path.startswith("/api/"):
            raw = self._read_body()
            ctype = self.headers.get("Content-Type") or "application/json; charset=utf-8"
            code, resp_raw, resp_ctype = upstream_request("POST", self.path, body=raw, content_type=ctype)
            return self._send(code, resp_raw, resp_ctype)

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
            snapshot_local(tag="beforerestore")
            with open(p, "r", encoding="utf-8") as f:
                s = json.load(f)
            STATE["rev"] = int(STATE.get("rev", 0)) + 1
            STATE["data"] = s.get("data")
            STATE["updatedAt"] = int(time.time() * 1000)
            STATE["client"] = "restore:" + name[:26]
            STATE["hash"] = digest(STATE["data"])
            save_local_state()
            return self._json(200, {"rev": STATE["rev"], "hash": STATE["hash"], "data": STATE["data"], "name": name})

    def do_DELETE(self):
        m_proxy = re.match(r"^/m/([^/]+)(/.*)?$", self.path)
        if m_proxy:
            mid = m_proxy.group(1)
            sub_path = m_proxy.group(2) or "/"
            raw_body = self._read_body()
            st, raw, ctype, extra = proxy_to_module(mid, "DELETE", sub_path, body=raw_body, req_headers=self.headers, is_remote=False)
            return self._send(st, raw, ctype, extra_headers=extra)
        return self._json(404, {"error": "not found"})


# ---------------- 浏览器启动与单实例检测 ----------------

def check_existing_server(host, port, expected_mode):
    url = "http://%s:%d/api/local-info" % (host, port)
    try:
        with LOCAL_OPENER.open(url, timeout=1.0) as resp:
            if resp.status == 200:
                info = json.loads(resp.read().decode("utf-8"))
                if info.get("ok") and info.get("mode") == expected_mode:
                    return True
    except Exception:
        pass
    return False


def open_app_window(url):
    candidates = [
        os.path.join(os.environ.get("ProgramFiles", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("ProgramFiles(x86)", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("LocalAppData", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("ProgramFiles(x86)", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(os.environ.get("ProgramFiles", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
    ]
    for exe in candidates:
        if exe and os.path.isfile(exe):
            try:
                subprocess.Popen(
                    [exe, "--app=%s" % url, "--window-size=1520,960"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return
            except Exception:
                pass
    webbrowser.open(url)


def main():
    cfg = load_config()

    parser = argparse.ArgumentParser(description="个人工作台 · 模块化本地开发 / 云端代理服务")
    parser.add_argument("--mode", choices=("local", "proxy"), default="local")
    parser.add_argument("--port", "-p", type=int, default=None)
    parser.add_argument("--host", default=cfg.get("host") or "127.0.0.1")
    parser.add_argument("--cloud-url", default=cfg.get("cloud_url") or "")
    parser.add_argument("--sharecode", default=cfg.get("sharecode") or "")
    parser.add_argument("--no-tunnel", action="store_true", help="禁用后台云端反向隧道")
    parser.add_argument("--open", action="store_true", help="启动后自动打开独立应用窗口")
    parser.add_argument("--backup-cloud", action="store_true", help="拉取云端 state.json 存到 cloud_backups/")
    parser.add_argument("--deploy-cloud", action="store_true", help="一键发布前端文件到已升级的云端")
    parser.add_argument("--stop", action="store_true", help="停止正在后台运行的本地工作台服务")
    args = parser.parse_args()

    if args.stop:
        ports = [args.port] if args.port else [int(cfg.get("proxy_port", 8088)), int(cfg.get("local_port", 8099))]
        stopped = []
        for p in ports:
            try:
                r = urllib.request.Request("http://%s:%d/api/local-shutdown" % (args.host, p), data=b"{}", method="POST")
                with LOCAL_OPENER.open(r, timeout=1.5) as resp:
                    if resp.status == 200:
                        stopped.append(p)
            except Exception:
                pass
        if stopped:
            _stop_widget(keep_enabled=True)
            print("[stop] 已优雅停止端口 %s 上的本地工作台服务。" % stopped, flush=True)
        else:
            print("[stop] 当前没有检测到正在运行的本地工作台服务。", flush=True)
        return

    RUNTIME["mode"] = args.mode
    RUNTIME["host"] = args.host
    RUNTIME["cloud_url"] = args.cloud_url.strip().rstrip("/")
    RUNTIME["sharecode"] = args.sharecode.strip()
    RUNTIME["tunnel_token"] = str(cfg.get("tunnel_token") or "").strip()
    RUNTIME["deploy_token"] = str(cfg.get("deploy_token") or "").strip()
    RUNTIME["tunnel_enabled"] = bool(cfg.get("tunnel_enabled", True)) and not args.no_tunnel
    RUNTIME["proxy_timeout"] = cfg.get("proxy_timeout", 12)

    if args.backup_cloud:
        sys.exit(backup_cloud_state())
    if args.deploy_cloud:
        sys.exit(deploy_frontend_to_cloud())

    default_port = int(cfg.get("local_port", 8099)) if args.mode == "local" else int(cfg.get("proxy_port", 8088))
    port = args.port or int(os.environ.get("PORT") or default_port)
    RUNTIME["port"] = port

    if args.mode == "proxy" and not RUNTIME["cloud_url"]:
        print("[error] proxy 模式需要配置 cloud_url（请检查 config.local.json）", flush=True)
        sys.exit(1)

    url = "http://%s:%d/" % (RUNTIME["host"], port)
    if check_existing_server(RUNTIME["host"], port, args.mode):
        print("[%s] 服务已在 %s 运行中。" % (args.mode, url), flush=True)
        if args.open:
            open_app_window(url)
        return

    if args.mode == "local":
        load_local_state()
    else:
        code, raw, _ = upstream_request("GET", "/api/health")
        if code == 200:
            print("[proxy] 云端连通性检查通过: %s" % RUNTIME["cloud_url"], flush=True)
        else:
            print("[proxy] 警告：云端返回 HTTP %d（前端启动后将进入只读保护模式）" % code, flush=True)
        if RUNTIME["tunnel_enabled"] and RUNTIME["tunnel_token"]:
            threading.Thread(target=tunnel_worker_loop, daemon=True).start()

    # 后台自动拉起 autoStart=true 的子工作台（不阻塞主界面启动）
    threading.Thread(target=ensure_autostart_modules, daemon=True).start()
    if _read_widget_config().get("enabled"):
        threading.Timer(1.5, _start_widget).start()

    try:
        srv = ThreadingHTTPServer((RUNTIME["host"], port), Handler)
    except OSError as e:
        print("[error] 无法监听 %s:%d -> %s" % (RUNTIME["host"], port, e), flush=True)
        sys.exit(1)

    print("============================================================", flush=True)
    print(" 个人工作台 · %s" % ("本地隔离开发模式" if args.mode == "local" else "本地前端 + 云端数据代理 + 隧道模式"), flush=True)
    print(" 地址: %s" % url, flush=True)
    print(" 模块: %s" % ", ".join(m["name"] for m in get_modules_status_list(False)), flush=True)
    print("============================================================", flush=True)

    if args.open:
        threading.Timer(0.4, open_app_window, args=(url,)).start()

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[%s] 已停止服务。" % args.mode, flush=True)
        srv.server_close()


if __name__ == "__main__":
    main()
