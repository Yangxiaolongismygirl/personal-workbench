# -*- coding: utf-8 -*-
r"""
豆包工作（DoubaoWork）适配器（阶段 5 · Tier 2 官方 CLI 直连）

支持三层能力（按本机环境自动探测，绝不伪造连接状态）：
  1. 官方 `@bytedance/doubao-cli`（默认主通道 · Tier 2 官方 CLI 直连）：
     - 直接复用豆包官方账号额度（`doubao login` 扫码一次授权，免方舟 API Key）；
     - 完整支持 `model list --json`、`--list --json`、`--export <id>`、`--resume <id>`、
       `-p -`（UTF-8 stdin 传递多行/中文提示词）与 `--output-format stream-json`；
     - 后台子进程一律传 `CREATE_NO_WINDOW`，不弹黑窗；点击卡片 `🔑 首次授权` 才拉起可见扫码终端。
  2. 本地桌面端 Agent 轨迹只读回读（免登录可用）：
     - 扫描 `%LOCALAPPDATA%\DoubaoWork\User Data\Default\.doubaowork\agent_mode\workspace\.sessions\*`，
       解析 `assignment.md`、`trajectory.jsonl`（对话与工具步骤）与 `board.md`；
     - 支持 `wake_app()` 一键前置/拉起 `DoubaoWork.exe`。
  3. 可选火山方舟官方 API 直连（`ARK_API_KEY`）与 `desktop-handoff` 剪贴板接力兜底。
"""
import base64
import datetime
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Dict, List, Optional, Tuple

from .base import BaseHarnessAdapter, compact_turn_messages

_NO_WIN = 0x08000000 if os.name == "nt" else 0

_RUNS_LOCK = threading.Lock()
_SESSIONS: Dict[str, Dict[str, Any]] = {}
_CACHE_LOCK = threading.Lock()
_AUTH_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_MODELS_CACHE: Dict[str, Any] = {
    "ts": 0.0,
    "models": [],
    "by_label": {},
    "by_name": {},
    "default_label": "",
}
_LIST_CACHE: Dict[str, Any] = {"ts": 0.0, "items": []}
_LOGIN_LOCK = threading.Lock()
_LOGIN_STATE: Dict[str, Any] = {
    "proc": None,
    "status": "idle",   # idle | starting | waiting_scan | success | error | cancelled
    "qrDataUrl": "",
    "message": "",
    "updatedAt": 0.0,
    "seq": 0,
}

DESKTOP_HANDOFF_MODEL = "desktop-handoff (剪贴板接力 + 唤醒客户端 · 免Key)"
CLI_DEFAULT_MODEL = "default (豆包官方账号额度 · 默认模型)"
ARK_DEFAULT_BASE = "https://ark.cn-beijing.volces.com/api/v3"
ARK_BUILTIN_MODELS = [
    "doubao-seed-2-0-pro-260215 (火山方舟 · Seed 2.0 Pro)",
    "doubao-seed-1-6-thinking-250715 (火山方舟 · 深度思考)",
    "doubao-seed-1-6-250615 (火山方舟 · Seed 1.6)",
    "doubao-1-5-pro-32k-250115 (火山方舟 · Pro 32K)",
]
DOUBAO_CLI_MODES = [
    "medium（均衡推理）",
    "high（深度推理）",
    "low（快速响应）",
    "plan（只读规划方案）",
    "桌面客户端接力",
]
DOUBAO_CLI_PERMS = [
    "ask_risky（风险操作时确认）",
    "ask_always（始终确认）",
    "always_allow（允许所有操作）",
]
DOUBAO_FALLBACK_PERMS = [
    "desktop-handoff（桌面协同 / 只读轨迹）",
    "ark-cloud（火山方舟云端对话）",
]
_EFFORT_VALUES = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}


def _extract_id(label: str) -> str:
    s = str(label or "").strip()
    m = re.match(r"^([a-zA-Z0-9._:/-]+)", s)
    return m.group(1) if m else s


def _copy_to_clipboard(text: str) -> Tuple[bool, str]:
    payload = str(text or "")
    if not payload:
        return False, "空内容"
    if os.name != "nt":
        return False, "非 Windows 环境"
    try:
        ps = (
            "[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false); "
            "$txt = [Console]::In.ReadToEnd(); "
            "Set-Clipboard -Value $txt"
        )
        r = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps],
            input=payload.encode("utf-8"),
            capture_output=True,
            timeout=6,
            creationflags=_NO_WIN,
        )
        if r.returncode == 0:
            return True, ""
        err = (r.stderr or r.stdout or b"").decode("utf-8", "replace").strip()[:160]
        return False, err or f"rc={r.returncode}"
    except Exception as e:
        return False, str(e)


def _tool_step_label(tc: Dict[str, Any]) -> str:
    fn_obj = tc.get("function") if isinstance(tc.get("function"), dict) else {}
    name = str(fn_obj.get("name") or tc.get("name") or tc.get("tool") or "tool").strip()
    args_raw = fn_obj.get("arguments") or tc.get("arguments") or tc.get("input") or ""
    arg_preview = ""
    if isinstance(args_raw, str) and args_raw.strip().startswith("{"):
        try:
            ad = json.loads(args_raw)
            if isinstance(ad, dict):
                for k in ("path", "file_path", "url", "query", "command", "script", "title"):
                    if ad.get(k):
                        arg_preview = str(ad[k]).replace("\n", " ").strip()[:60]
                        break
        except Exception:
            pass
    elif isinstance(args_raw, dict):
        for k in ("path", "file_path", "url", "query", "command", "script", "title"):
            if args_raw.get(k):
                arg_preview = str(args_raw[k]).replace("\n", " ").strip()[:60]
                break
    return f"{name} · {arg_preview}" if arg_preview else name


def _invalidate_caches() -> None:
    with _CACHE_LOCK:
        _AUTH_CACHE["ts"] = 0.0
        _AUTH_CACHE["data"] = None
        _MODELS_CACHE["ts"] = 0.0
        _MODELS_CACHE["models"] = []
        _MODELS_CACHE["by_label"] = {}
        _MODELS_CACHE["by_name"] = {}
        _MODELS_CACHE["default_label"] = ""
        _LIST_CACHE["ts"] = 0.0
        _LIST_CACHE["items"] = []


class DoubaoWorkAdapter(BaseHarnessAdapter):
    id = "doubaowork"
    name = "豆包工作"
    color = "#2563eb"
    tier = "t2"
    tier_label = "Tier 2 官方 CLI 直连"
    cot_support = "doubao CLI stream-json / Agent trajectory.jsonl"
    exe_candidates = [
        r"%LOCALAPPDATA%\DoubaoWork\Application\DoubaoWork.exe",
        r"%LOCALAPPDATA%\DoubaoWork\Application\app\DoubaoWork.exe",
    ]
    archive_note = "仅中台归档（豆包工作 CLI/客户端暂无原生归档同步接口，历史会话保留）。"

    # ---------- 凭据与路径发现 ----------
    def _ark_key(self) -> str:
        return str(self.config.get("arkApiKey") or os.environ.get("ARK_API_KEY") or "").strip()

    def _ark_base(self) -> str:
        b = str(self.config.get("arkBaseUrl") or os.environ.get("ARK_BASE_URL") or ARK_DEFAULT_BASE).strip().rstrip("/")
        return b or ARK_DEFAULT_BASE

    def _ark_custom_model(self) -> str:
        return str(self.config.get("arkModel") or os.environ.get("ARK_MODEL") or "").strip()

    def _sessions_root(self) -> str:
        return os.path.expandvars(
            r"%LOCALAPPDATA%\DoubaoWork\User Data\Default\.doubaowork\agent_mode\workspace\.sessions"
        )

    def _find_cli_cmd(self) -> str:
        env_bin = str(os.environ.get("DOUBAO_CLI_BIN") or "").strip()
        if env_bin and os.path.isfile(env_bin):
            return env_bin
        found = shutil.which("doubao")
        if found:
            return found
        cands = [
            os.path.expanduser(r"~\nodejs\doubao.cmd"),
            os.path.expandvars(r"%APPDATA%\npm\doubao.cmd"),
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\nodejs\doubao.cmd"),
        ]
        for c in cands:
            if c and os.path.isfile(c):
                return c
        return ""

    def _cli_argv(self) -> List[str]:
        """优先直调 [node.exe, run.cjs] 跳过 cmd.exe 参数转义，找不到则回退 doubao.cmd。"""
        cli_cmd = self._find_cli_cmd()
        if not cli_cmd:
            return []
        cli_dir = os.path.dirname(cli_cmd)
        run_cjs = os.path.join(cli_dir, "node_modules", "@bytedance", "doubao-cli", "scripts", "run.cjs")
        if os.path.isfile(run_cjs):
            node_local = os.path.join(cli_dir, "node.exe")
            node_exe = node_local if os.path.isfile(node_local) else (shutil.which("node") or "")
            if node_exe:
                return [node_exe, run_cjs]
        return [cli_cmd]

    def _cli_env(self) -> Dict[str, str]:
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["NO_COLOR"] = "1"
        cli_cmd = self._find_cli_cmd()
        if cli_cmd:
            d = os.path.dirname(cli_cmd)
            if d and d not in env.get("PATH", ""):
                env["PATH"] = d + os.pathsep + env.get("PATH", "")
        return env

    def _run_cli(self, args: List[str], timeout: int = 12) -> Optional[subprocess.CompletedProcess]:
        base = self._cli_argv()
        if not base:
            return None
        try:
            return subprocess.run(
                base + args,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
                env=self._cli_env(),
                creationflags=_NO_WIN,
            )
        except Exception:
            return None

    # ---------- CLI 状态 / 登录 / 模型探测 ----------
    def _check_cli_auth(self, force: bool = False) -> Dict[str, Any]:
        if not self._cli_argv():
            return {"installed": False, "loggedIn": False, "status": "missing", "detail": "未安装 @bytedance/doubao-cli"}
        now = time.time()
        with _CACHE_LOCK:
            cached = _AUTH_CACHE.get("data")
            ts = float(_AUTH_CACHE.get("ts") or 0.0)
            ttl = 60.0 if (cached and cached.get("loggedIn")) else 20.0
            if not force and cached is not None and (now - ts) < ttl:
                return dict(cached)

        r = self._run_cli(["auth", "status"], timeout=10)
        if r is None:
            data = {"installed": True, "loggedIn": False, "status": "timeout", "detail": "查询登录态超时（服务冷启动中，稍后重试）"}
        else:
            out = (r.stdout or b"").decode("utf-8", "replace").strip()
            err = (r.stderr or b"").decode("utf-8", "replace").strip()
            combined = (out + "\n" + err).strip()
            low = combined.lower()
            if r.returncode == 0 and "login_required" not in low and "未登录" not in combined:
                data = {"installed": True, "loggedIn": True, "status": "ok", "detail": out[:160] or "已登录"}
            elif r.returncode == 4 or "login_required" in low or "未登录" in combined:
                data = {"installed": True, "loggedIn": False, "status": "login_required", "detail": "当前未登录，请点击 🔑 首次授权扫码登录"}
            else:
                data = {"installed": True, "loggedIn": False, "status": "error", "detail": (combined[:160] or f"rc={r.returncode}")}

        with _CACHE_LOCK:
            _AUTH_CACHE["ts"] = now
            _AUTH_CACHE["data"] = dict(data)
        return data

    def launch_cli_login(self) -> Dict[str, Any]:
        """无黑窗启动 `doubao login --qr=png`，解析官方 PNG 二维码返回给前端可视化弹窗。"""
        base = self._cli_argv()
        if not base:
            return {"ok": False, "error": "未找到 doubao CLI，请先运行 npm install -g @bytedance/doubao-cli"}
        _invalidate_caches()

        # 结束上一次尚未完成的登录子进程
        with _LOGIN_LOCK:
            old_proc = _LOGIN_STATE.get("proc")
            seq = int(_LOGIN_STATE.get("seq") or 0) + 1
            _LOGIN_STATE.update({
                "proc": None,
                "status": "starting",
                "qrDataUrl": "",
                "message": "正在向豆包获取官方登录二维码…",
                "updatedAt": time.time(),
                "seq": seq,
            })
        if old_proc is not None and old_proc.poll() is None:
            try:
                old_proc.terminate()
            except Exception:
                pass

        try:
            proc = subprocess.Popen(
                base + ["login", "--qr=png"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=self._cli_env(),
                creationflags=_NO_WIN,
            )
        except Exception as e:
            with _LOGIN_LOCK:
                if _LOGIN_STATE.get("seq") == seq:
                    _LOGIN_STATE.update({"status": "error", "message": f"启动登录进程失败：{e}", "updatedAt": time.time()})
            return {"ok": False, "error": f"启动登录进程失败：{e}"}

        with _LOGIN_LOCK:
            _LOGIN_STATE["proc"] = proc

        ready_evt = threading.Event()

        def _watch_login() -> None:
            lines: List[str] = []
            got_qr = False
            try:
                if proc.stdout:
                    for raw in iter(proc.stdout.readline, b""):
                        ln = raw.decode("utf-8", "replace").strip()
                        if not ln:
                            continue
                        lines.append(ln)
                        if ln.startswith("QR_IMAGE="):
                            qr_path = ln.split("=", 1)[1].strip().strip('"')
                            png_bytes = b""
                            for _ in range(15):
                                if qr_path and os.path.isfile(qr_path) and os.path.getsize(qr_path) > 0:
                                    try:
                                        with open(qr_path, "rb") as f:
                                            png_bytes = f.read()
                                        if png_bytes:
                                            break
                                    except Exception:
                                        pass
                                time.sleep(0.08)
                            if png_bytes.startswith(b"\x89PNG"):
                                data_url = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
                                got_qr = True
                                with _LOGIN_LOCK:
                                    if _LOGIN_STATE.get("seq") == seq and _LOGIN_STATE.get("status") != "cancelled":
                                        _LOGIN_STATE.update({
                                            "status": "waiting_scan",
                                            "qrDataUrl": data_url,
                                            "message": "请使用「豆包」或「飞书」App 扫码并在手机上确认登录",
                                            "updatedAt": time.time(),
                                        })
                                ready_evt.set()
                            else:
                                with _LOGIN_LOCK:
                                    if _LOGIN_STATE.get("seq") == seq and _LOGIN_STATE.get("status") != "cancelled":
                                        _LOGIN_STATE.update({
                                            "status": "error",
                                            "message": "二维码图片读取失败，请点击刷新重试",
                                            "updatedAt": time.time(),
                                        })
                                ready_evt.set()
                rc = proc.wait()
            except Exception as exc:
                with _LOGIN_LOCK:
                    if _LOGIN_STATE.get("seq") == seq and _LOGIN_STATE.get("status") != "cancelled":
                        _LOGIN_STATE.update({"status": "error", "message": f"登录监听异常：{exc}", "updatedAt": time.time()})
                ready_evt.set()
                return

            with _LOGIN_LOCK:
                if _LOGIN_STATE.get("seq") != seq:
                    ready_evt.set()
                    return
                if _LOGIN_STATE.get("status") == "cancelled":
                    _LOGIN_STATE["proc"] = None
                    ready_evt.set()
                    return
                _LOGIN_STATE["proc"] = None
                if rc == 0:
                    _invalidate_caches()
                    _LOGIN_STATE.update({
                        "status": "success",
                        "message": "授权成功！已接入豆包官方账号额度",
                        "updatedAt": time.time(),
                    })
                else:
                    detail = "\n".join(x for x in lines if not x.startswith("QR_IMAGE=")).strip()
                    if not got_qr and ("already" in detail.lower() or "已登录" in detail):
                        _invalidate_caches()
                        _LOGIN_STATE.update({
                            "status": "success",
                            "message": "当前已登录豆包官方账号，无需重复扫码",
                            "updatedAt": time.time(),
                        })
                    else:
                        msg = (detail[-240:] if detail else f"登录未完成或二维码已过期（rc={rc}）")
                        _LOGIN_STATE.update({
                            "status": "error",
                            "message": msg,
                            "updatedAt": time.time(),
                        })
            ready_evt.set()

        threading.Thread(target=_watch_login, daemon=True).start()
        ready_evt.wait(timeout=12.0)

        with _LOGIN_LOCK:
            st = _LOGIN_STATE.get("status") or "starting"
            qr_url = _LOGIN_STATE.get("qrDataUrl") or ""
            msg = _LOGIN_STATE.get("message") or ""

        if st == "error" and not qr_url:
            return {"ok": False, "mode": "qr_modal", "harness": self.id, "status": st, "error": msg or "获取二维码失败"}
        return {
            "ok": True,
            "mode": "qr_modal",
            "harness": self.id,
            "status": st,
            "qrDataUrl": qr_url,
            "message": msg or "请扫码登录",
        }

    def get_cli_login_status(self) -> Dict[str, Any]:
        with _LOGIN_LOCK:
            return {
                "ok": True,
                "mode": "qr_modal",
                "harness": self.id,
                "status": _LOGIN_STATE.get("status") or "idle",
                "qrDataUrl": _LOGIN_STATE.get("qrDataUrl") or "",
                "message": _LOGIN_STATE.get("message") or "",
            }

    def cancel_cli_login(self) -> Dict[str, Any]:
        with _LOGIN_LOCK:
            proc = _LOGIN_STATE.get("proc")
            if _LOGIN_STATE.get("status") in ("starting", "waiting_scan"):
                _LOGIN_STATE.update({
                    "status": "cancelled",
                    "qrDataUrl": "",
                    "message": "已取消本次扫码授权",
                    "updatedAt": time.time(),
                })
            _LOGIN_STATE["proc"] = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        return {"ok": True, "harness": self.id, "status": "cancelled"}

    def _fetch_cli_models(self) -> List[str]:
        now = time.time()
        with _CACHE_LOCK:
            cached = list(_MODELS_CACHE.get("models") or [])
            if cached and (now - float(_MODELS_CACHE.get("ts") or 0.0)) < 120.0:
                return cached

        r = self._run_cli(["model", "list", "--json"], timeout=12)
        if not r or r.returncode != 0:
            return []
        raw = (r.stdout or b"").decode("utf-8", "replace").strip()
        if not raw:
            return []
        parsed: List[str] = []
        by_label: Dict[str, Dict[str, Any]] = {}
        by_name: Dict[str, Dict[str, Any]] = {}
        default_label = ""
        try:
            obj = json.loads(raw)
            rows = []
            if isinstance(obj, list):
                rows = obj
            elif isinstance(obj, dict):
                for path_val in (
                    obj.get("models"),
                    obj.get("data"),
                    (obj.get("result") or {}).get("models") if isinstance(obj.get("result"), dict) else None,
                    obj.get("result") if isinstance(obj.get("result"), list) else None,
                ):
                    if isinstance(path_val, list):
                        rows = path_val
                        break
            for item in rows:
                if isinstance(item, str) and item.strip():
                    s_id = item.strip()
                    label = f"{s_id} (豆包官方 · ✓ 直连)"
                    meta = {"id": s_id, "name": s_id, "efforts": [], "default_effort": "", "is_default": False}
                    if label not in parsed:
                        parsed.append(label)
                    by_label[label] = meta
                    by_label[s_id] = meta
                    by_name[s_id.lower()] = meta
                elif isinstance(item, dict):
                    mid = str(item.get("id") or item.get("model_id") or item.get("model") or item.get("name") or "").strip()
                    nm = str(item.get("display_name") or item.get("name") or "").strip()
                    if not mid:
                        continue
                    disp = nm if nm else mid
                    efforts = [str(e).strip().lower() for e in (item.get("efforts") or []) if str(e).strip()]
                    def_eff = str(item.get("default_effort") or "").strip().lower()
                    is_def = bool(item.get("is_default"))
                    label = f"{disp} (豆包官方 · ✓ 直连)"
                    if label in by_label and by_label[label].get("id") != mid:
                        label = f"{disp} [{mid}] (豆包官方 · ✓ 直连)"
                    meta = {
                        "id": mid,
                        "name": disp,
                        "efforts": efforts,
                        "default_effort": def_eff,
                        "is_default": is_def,
                    }
                    if label not in parsed:
                        parsed.append(label)
                    by_label[label] = meta
                    by_label[mid] = meta
                    by_name[disp.lower()] = meta
                    if is_def and not default_label:
                        default_label = label
        except Exception:
            pass

        if parsed:
            with _CACHE_LOCK:
                _MODELS_CACHE["ts"] = now
                _MODELS_CACHE["models"] = list(parsed)
                _MODELS_CACHE["by_label"] = by_label
                _MODELS_CACHE["by_name"] = by_name
                _MODELS_CACHE["default_label"] = default_label or parsed[0]
        return parsed

    def _resolve_cli_model_meta(self, chosen: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        raw = str(chosen or "").strip()
        if not raw or raw.startswith("default ") or raw == "default":
            return "", None
        with _CACHE_LOCK:
            has_cache = bool(_MODELS_CACHE.get("models"))
        if not has_cache:
            self._fetch_cli_models()
        with _CACHE_LOCK:
            by_label = dict(_MODELS_CACHE.get("by_label") or {})
            by_name = dict(_MODELS_CACHE.get("by_name") or {})
        if raw in by_label:
            m = by_label[raw]
            return str(m.get("id") or ""), m
        # 兼容旧任务保存的 "<id> (<name> · ...)" 或 "<name> (<suffix>)"
        lead = _extract_id(raw)
        if lead in by_label:
            m = by_label[lead]
            return str(m.get("id") or ""), m
        base_name = re.sub(r"\s*\([^)]*\)\s*$", "", raw).strip()
        base_name = re.sub(r"\s*\[[^\]]*\]\s*$", "", base_name).strip()
        if base_name.lower() in by_name:
            m = by_name[base_name.lower()]
            return str(m.get("id") or ""), m
        m_brk = re.search(r"\[([a-zA-Z0-9._:/-]+)\]", raw)
        if m_brk:
            bid = m_brk.group(1)
            return bid, by_label.get(bid)
        return lead, None

    def _fetch_cli_sessions(self) -> List[Dict[str, Any]]:
        now = time.time()
        with _CACHE_LOCK:
            cached = list(_LIST_CACHE.get("items") or [])
            if cached and (now - float(_LIST_CACHE.get("ts") or 0.0)) < 20.0:
                return cached

        r = self._run_cli(["--list", "--limit", "30", "--json"], timeout=12)
        if not r or r.returncode != 0:
            return []
        raw = (r.stdout or b"").decode("utf-8", "replace").strip()
        if not raw:
            return []
        out: List[Dict[str, Any]] = []
        try:
            obj = json.loads(raw)
            rows = []
            if isinstance(obj, list):
                rows = obj
            elif isinstance(obj, dict):
                res = obj.get("result") if isinstance(obj.get("result"), dict) else {}
                for cand in (res.get("sessions"), res.get("items"), obj.get("sessions"), obj.get("items"), obj.get("data"), obj.get("result")):
                    if isinstance(cand, list):
                        rows = cand
                        break
            for item in rows:
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("id") or item.get("session_id") or item.get("sessionId") or "").strip()
                if not sid:
                    continue
                title = str(item.get("title") or item.get("name") or f"豆包 CLI 会话 #{sid[:8]}").strip()[:80]
                upd = str(item.get("updated_at") or item.get("updatedAt") or item.get("last_active_at") or "")
                ts_val = 0.0
                if isinstance(item.get("updated_at"), (int, float)):
                    v = float(item["updated_at"])
                    ts_val = v / 1000.0 if v >= 1e12 else v
                    upd = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts_val))
                out.append({
                    "id": sid,
                    "title": title,
                    "projectId": "",
                    "updatedAt": upd,
                    "_ts": ts_val,
                    "archived": bool(item.get("archived")),
                    "status": "IDLE",
                    "source": "doubao-cli",
                })
        except Exception:
            pass

        with _CACHE_LOCK:
            _LIST_CACHE["ts"] = now
            _LIST_CACHE["items"] = list(out)
        return out

    # ---------- BaseHarnessAdapter 实现 ----------
    def probe(self) -> Dict[str, Any]:
        exe = self.find_exe()
        installed_app = bool(exe)
        running = self.is_process_running() if installed_app else False
        cli_cmd = self._find_cli_cmd()
        has_ark = bool(self._ark_key())

        sess_root = self._sessions_root()
        agent_cnt = 0
        if os.path.isdir(sess_root):
            try:
                agent_cnt = sum(1 for d in os.listdir(sess_root) if os.path.isdir(os.path.join(sess_root, d)))
            except Exception:
                agent_cnt = 0

        if cli_cmd:
            self.tier = "t2"
            self.tier_label = "Tier 2 官方 CLI 直连"
            auth = self._check_cli_auth()
            logged_in = bool(auth.get("loggedIn"))
            if logged_in:
                st_txt = "CLI 直连就绪" + (" · 客户端在线" if running else "")
            else:
                st_txt = "CLI 已安装 · 请点 🔑 首次授权"
            details = [f"CLI: {cli_cmd}"]
            details.append(f"登录态: {'已授权（官方账号额度）' if logged_in else auth.get('detail') or '未登录'}")
            if exe:
                details.append(f"桌面端: {'运行中' if running else '未运行'}")
            if agent_cnt:
                details.append(f"Agent 轨迹: {agent_cnt} 个")
            return {
                "installed": True,
                "online": True,
                "apiConnected": logged_in or has_ark,
                "implemented": True,
                "supportsCliLogin": True,
                "exePath": exe or cli_cmd,
                "statusText": st_txt,
                "statusDetail": " · ".join(details),
            }

        # 无 CLI 时回退 Ark API 或桌面协同
        if has_ark:
            self.tier = "t2"
            self.tier_label = "Tier 2 方舟直连 + 桌面轨迹"
            st_txt = "方舟直连就绪" + (" · 客户端在线" if running else "")
        else:
            self.tier = "t3"
            self.tier_label = "Tier 3 桌面协同 · 轨迹回读"
            st_txt = "客户端在线 · 桌面协同/轨迹回读" if running else ("已安装 · 桌面协同/可唤醒" if installed_app else "未安装 doubao CLI 或客户端")
        return {
            "installed": installed_app or has_ark,
            "online": bool(running or has_ark or installed_app),
            "apiConnected": has_ark,
            "implemented": bool(installed_app or has_ark),
            "supportsCliLogin": False,
            "exePath": exe,
            "statusText": st_txt,
            "statusDetail": "未检测到 @bytedance/doubao-cli；可运行 npm install -g @bytedance/doubao-cli 开启官方 CLI 直连。",
        }

    def list_models_and_modes(self) -> Dict[str, Any]:
        cli_cmd = self._find_cli_cmd()
        has_ark = bool(self._ark_key())
        custom_m = self._ark_custom_model()
        models: List[str] = []

        if cli_cmd:
            auth = self._check_cli_auth()
            if auth.get("loggedIn"):
                cli_models = self._fetch_cli_models()
                if cli_models:
                    models.extend(cli_models)
                else:
                    models.append(CLI_DEFAULT_MODEL)
            else:
                models.append("default (豆包官方账号额度 · 需点 🔑 首次授权)")

        if custom_m:
            lbl = f"{custom_m} (方舟自定义接入点 · {'✓ 直连' if has_ark else '需配 ARK_API_KEY'})"
            models.append(lbl)
        if has_ark:
            for m in ARK_BUILTIN_MODELS:
                if not custom_m or _extract_id(m) != _extract_id(custom_m):
                    models.append(m)

        models.append(DESKTOP_HANDOFF_MODEL)
        with _CACHE_LOCK:
            def_cli_lbl = str(_MODELS_CACHE.get("default_label") or "")
        default_model = def_cli_lbl if (def_cli_lbl and def_cli_lbl in models) else models[0]

        return {
            "models": models,
            "defaultModel": default_model,
            "modes": list(DOUBAO_CLI_MODES),
            "defaultMode": DOUBAO_CLI_MODES[0] if cli_cmd else DOUBAO_CLI_MODES[4],
            "source": "doubao-cli" if cli_cmd else ("volcengine-ark" if has_ark else "desktop-handoff"),
        }

    def list_permissions(self) -> Dict[str, Any]:
        if self._find_cli_cmd():
            return {
                "permissions": list(DOUBAO_CLI_PERMS),
                "defaultPerm": DOUBAO_CLI_PERMS[0],
                "source": "doubao-cli --permission-mode",
            }
        has_ark = bool(self._ark_key())
        return {
            "permissions": list(DOUBAO_FALLBACK_PERMS),
            "defaultPerm": DOUBAO_FALLBACK_PERMS[1] if has_ark else DOUBAO_FALLBACK_PERMS[0],
            "source": "doubaowork-capability",
        }

    def list_projects(self) -> List[Dict[str, Any]]:
        return []

    def _read_native_session_meta(self, sid: str, sdir: str) -> Dict[str, Any]:
        title = ""
        updated_ts = 0.0
        try:
            updated_ts = os.path.getmtime(sdir)
        except Exception:
            pass
        board_p = os.path.join(sdir, "board.md")
        if os.path.isfile(board_p):
            try:
                updated_ts = max(updated_ts, os.path.getmtime(board_p))
            except Exception:
                pass
        agents_dir = os.path.join(sdir, "agents")
        if os.path.isdir(agents_dir):
            for ag in sorted(os.listdir(agents_dir)):
                sys_dir = os.path.join(agents_dir, ag, "system")
                traj_p = os.path.join(sys_dir, "trajectory.jsonl")
                asg_p = os.path.join(sys_dir, "assignment.md")
                if os.path.isfile(traj_p):
                    try:
                        updated_ts = max(updated_ts, os.path.getmtime(traj_p))
                        with open(traj_p, "r", encoding="utf-8", errors="replace") as f:
                            for ln in f:
                                ln = ln.strip()
                                if not ln:
                                    continue
                                obj = json.loads(ln)
                                if obj.get("role") == "user" and obj.get("content"):
                                    first_ln = str(obj["content"]).strip().splitlines()[0]
                                    if first_ln:
                                        title = first_ln[:64]
                                        break
                    except Exception:
                        pass
                if not title and os.path.isfile(asg_p):
                    try:
                        txt = open(asg_p, "r", encoding="utf-8", errors="replace").read()
                        m = re.search(r"##\s*\[[^\]]+\]\s*需求\s*\n+([^\n]+)", txt)
                        if m:
                            title = m.group(1).strip()[:64]
                    except Exception:
                        pass
                if title:
                    break
        updated_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(updated_ts)) if updated_ts else ""
        return {
            "id": sid,
            "title": title or f"豆包 Agent 会话 #{sid[:10]}",
            "projectId": "",
            "updatedAt": updated_str,
            "_ts": updated_ts,
            "archived": False,
            "status": "IDLE",
            "source": "doubaowork-agent",
        }

    def list_sessions(self, project_id: str = "", include_archived: bool = False) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        seen = set()

        with _RUNS_LOCK:
            for sid, rec in _SESSIONS.items():
                real_sid = rec.get("realSessionId") or sid
                seen.add(sid)
                seen.add(real_sid)
                items.append({
                    "id": real_sid,
                    "title": rec.get("title") or f"豆包工作 #{real_sid[:8]}",
                    "projectId": rec.get("projectId") or "",
                    "updatedAt": rec.get("updatedAt") or "",
                    "_ts": rec.get("_ts") or 0.0,
                    "archived": False,
                    "status": "RUNNING" if rec.get("running") else "IDLE",
                    "source": rec.get("source") or "doubao-cli",
                })

        if self._find_cli_cmd() and self._check_cli_auth().get("loggedIn"):
            for s in self._fetch_cli_sessions():
                if s["id"] not in seen:
                    seen.add(s["id"])
                    items.append(s)

        root = self._sessions_root()
        if os.path.isdir(root):
            try:
                for entry in os.listdir(root):
                    if entry in seen:
                        continue
                    sdir = os.path.join(root, entry)
                    if os.path.isdir(sdir):
                        items.append(self._read_native_session_meta(entry, sdir))
            except Exception:
                pass

        items.sort(key=lambda x: float(x.get("_ts") or 0.0), reverse=True)
        for it in items:
            it.pop("_ts", None)
        return items

    # ---------- 回读解析 ----------
    def _poll_native_agent_session(self, sid: str) -> Optional[Dict[str, Any]]:
        sdir = os.path.join(self._sessions_root(), sid)
        if not os.path.isdir(sdir):
            return None
        agents_dir = os.path.join(sdir, "agents")
        msgs: List[Dict[str, Any]] = []
        artifacts: List[Dict[str, Any]] = []
        summary = ""
        latest_ts = 0.0

        board_p = os.path.join(sdir, "board.md")
        if os.path.isfile(board_p):
            try:
                latest_ts = max(latest_ts, os.path.getmtime(board_p))
                b_txt = open(board_p, "r", encoding="utf-8", errors="replace").read()
                for m in re.finditer(r"([A-Za-z]:\\[^\s|`\"'<>]+)", b_txt):
                    ap = m.group(1).strip()
                    if os.path.isfile(ap):
                        artifacts.append({
                            "name": os.path.basename(ap),
                            "kind": os.path.splitext(ap)[1].lstrip(".") or "file",
                            "size": os.path.getsize(ap),
                            "path": ap,
                        })
            except Exception:
                pass

        if os.path.isdir(agents_dir):
            for ag in sorted(os.listdir(agents_dir)):
                traj_p = os.path.join(agents_dir, ag, "system", "trajectory.jsonl")
                if not os.path.isfile(traj_p):
                    continue
                try:
                    latest_ts = max(latest_ts, os.path.getmtime(traj_p))
                    raw_lines = open(traj_p, "r", encoding="utf-8", errors="replace").read().splitlines()
                except Exception:
                    continue
                for ln in raw_lines:
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        obj = json.loads(ln)
                    except Exception:
                        continue
                    role = obj.get("role")
                    if role == "user":
                        txt = str(obj.get("content") or "").strip()
                        if txt:
                            if not summary:
                                summary = txt.splitlines()[0][:64]
                            msgs.append({"role": "user", "text": txt, "createdAt": "", "stepIndex": len(msgs)})
                    elif role == "assistant":
                        txt = str(obj.get("content") or "").strip()
                        rc = str(obj.get("reasoning_content") or obj.get("reasoning") or "").strip()
                        steps = [
                            {"label": _tool_step_label(tc), "status": "ok"}
                            for tc in (obj.get("tool_calls") or [])
                            if isinstance(tc, dict)
                        ]
                        if txt or rc or steps:
                            msgs.append({
                                "role": "assistant",
                                "harness": self.id,
                                "sessionId": sid,
                                "model": f"豆包 Agent ({ag})",
                                "cotSource": "Agent trajectory.jsonl",
                                "status": "completed",
                                "thinking": rc,
                                "steps": steps,
                                "text": txt,
                                "stepIndex": len(msgs),
                            })

        return {
            "ok": True,
            "runState": "RUN_STATE_IDLE",
            "sessionId": sid,
            "summary": summary or f"豆包 Agent 会话 #{sid[:10]}",
            "cotSource": "Agent trajectory.jsonl",
            "messages": compact_turn_messages(msgs, max_turns=120),
            "artifacts": artifacts[:20],
            "updatedAt": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(latest_ts)) if latest_ts else "",
            "source": "doubaowork-agent",
        }

    def _poll_cli_export(self, sid: str) -> Optional[Dict[str, Any]]:
        if not self._find_cli_cmd() or not self._check_cli_auth().get("loggedIn"):
            return None
        r = self._run_cli(["--export", sid], timeout=15)
        if not r or r.returncode != 0:
            return None
        raw = (r.stdout or b"").decode("utf-8", "replace").strip()
        if not raw:
            return None
        try:
            arr = json.loads(raw)
        except Exception:
            return None
        if not isinstance(arr, list):
            return None
        msgs: List[Dict[str, Any]] = []
        summary = ""
        for item in arr:
            if not isinstance(item, dict):
                continue
            q = str(item.get("query") or item.get("prompt") or item.get("user") or "").strip()
            a = str(item.get("response") or item.get("answer") or item.get("assistant") or "").strip()
            if q:
                if not summary:
                    summary = q.splitlines()[0][:64]
                msgs.append({"role": "user", "text": q, "stepIndex": len(msgs)})
            if a:
                msgs.append({
                    "role": "assistant",
                    "harness": self.id,
                    "sessionId": sid,
                    "model": "doubao-cli",
                    "cotSource": "doubao --export",
                    "status": "completed",
                    "text": a,
                    "stepIndex": len(msgs),
                })
        return {
            "ok": True,
            "runState": "RUN_STATE_IDLE",
            "sessionId": sid,
            "summary": summary or f"豆包 CLI 会话 #{sid[:10]}",
            "cotSource": "doubao --export",
            "messages": compact_turn_messages(msgs, max_turns=120),
            "artifacts": [],
            "updatedAt": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "source": "doubao-cli",
        }

    # ---------- CLI / 方舟 / 桌面协同执行 ----------
    def _run_cli_async(self, track_sid: str, argv: List[str], prompt: str, cwd: str, model_label: str) -> None:
        buf_texts: List[str] = []
        buf_thinks: List[str] = []
        buf_steps: List[Dict[str, str]] = []
        plain_lines: List[str] = []
        err_lines: List[str] = []
        real_sid = ""
        seen_think = set()

        def _sync_live(final_status: Optional[str] = None, error_text: str = "") -> None:
            now_iso = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with _RUNS_LOCK:
                rec = _SESSIONS.get(track_sid)
                if not rec:
                    return
                if real_sid:
                    rec["realSessionId"] = real_sid
                rec["updatedAt"] = now_iso
                rec["_ts"] = time.time()
                body_txt = ("\n".join(buf_texts).strip() or "\n".join(plain_lines).strip())
                if error_text:
                    body_txt = error_text
                think_joined = "\n\n".join(buf_thinks)
                a_msg = {
                    "role": "assistant",
                    "harness": self.id,
                    "sessionId": real_sid or track_sid,
                    "model": model_label,
                    "cotSource": "doubao CLI stream-json",
                    "status": final_status or "running",
                    "thinking": think_joined,
                    "thinkingBlocks": list(buf_thinks[-12:]),
                    "steps": list(buf_steps[-40:]),
                    "text": body_txt,
                    "createdAt": now_iso,
                }
                if rec["messages"] and rec["messages"][-1].get("role") == "assistant" and rec.get("_liveIdx") == len(rec["messages"]) - 1:
                    rec["messages"][-1] = a_msg
                else:
                    rec["messages"].append(a_msg)
                    rec["_liveIdx"] = len(rec["messages"]) - 1
                if final_status is not None:
                    rec["running"] = False

        def _handle_json_event(obj: Dict[str, Any]) -> None:
            nonlocal real_sid
            if not isinstance(obj, dict):
                return
            for sk in ("session_id", "sessionId", "conversation_id", "conversationId"):
                val = obj.get(sk)
                if isinstance(val, str) and val.strip():
                    real_sid = val.strip()
                    break
            res_obj = obj.get("result") if isinstance(obj.get("result"), dict) else None
            if res_obj and not real_sid:
                for sk in ("session_id", "sessionId", "conversation_id"):
                    val = res_obj.get(sk)
                    if isinstance(val, str) and val.strip():
                        real_sid = val.strip()
                        break

            ev_type = str(obj.get("type") or obj.get("event") or "").lower()

            def _extract_blocks(content_val: Any) -> Tuple[List[str], List[str], List[Dict[str, str]]]:
                t_out: List[str] = []
                th_out: List[str] = []
                st_out: List[Dict[str, str]] = []
                if isinstance(content_val, str) and content_val.strip():
                    t_out.append(content_val.strip())
                elif isinstance(content_val, list):
                    for blk in content_val:
                        if not isinstance(blk, dict):
                            continue
                        bt = str(blk.get("type") or "").lower()
                        if bt in ("text", "output_text", "input_text"):
                            tv = str(blk.get("text") or blk.get("output_text") or "").strip()
                            if tv:
                                t_out.append(tv)
                        elif bt in ("thinking", "reasoning", "reasoning_content"):
                            thv = str(blk.get("thinking") or blk.get("reasoning") or blk.get("text") or "").strip()
                            if thv:
                                th_out.append(thv)
                        elif bt in ("tool_use", "tool_call", "function_call"):
                            st_out.append({"label": _tool_step_label(blk), "status": "ok"})
                return t_out, th_out, st_out

            # 思考链
            for tk in ("thinking", "reasoning", "reasoning_content"):
                tv = obj.get(tk)
                if not tv and res_obj:
                    tv = res_obj.get(tk)
                if isinstance(tv, str) and tv.strip() and tv.strip() not in seen_think:
                    seen_think.add(tv.strip())
                    buf_thinks.append(tv.strip())

            # 豆包 CLI 2.42+ 真实 stream_event 嵌套结构：
            # {"type":"stream_event","event":{"type":"content_block_delta","delta":{"type":"text_delta","text":"..."}}}
            if ev_type == "stream_event" and isinstance(obj.get("event"), dict):
                inner = obj["event"]
                it = str(inner.get("type") or "").lower()
                delta = inner.get("delta") if isinstance(inner.get("delta"), dict) else {}
                dt_type = str(delta.get("type") or "").lower()
                if it == "content_block_delta":
                    if dt_type == "text_delta" and delta.get("text"):
                        if not buf_texts:
                            buf_texts.append(str(delta["text"]))
                        else:
                            buf_texts[-1] += str(delta["text"])
                    elif dt_type in ("thinking_delta", "reasoning_delta"):
                        th_piece = str(delta.get("thinking") or delta.get("reasoning") or delta.get("text") or "")
                        if th_piece:
                            if not buf_thinks:
                                buf_thinks.append(th_piece)
                            else:
                                buf_thinks[-1] += th_piece
                elif it == "content_block_start" and isinstance(inner.get("content_block"), dict):
                    cb = inner["content_block"]
                    if str(cb.get("type") or "").lower() in ("tool_use", "tool_call"):
                        buf_steps.append({"label": _tool_step_label(cb), "status": "ok"})
                return

            if ev_type in ("thinking", "reasoning", "thinking_delta"):
                dt = str(obj.get("delta") or obj.get("text") or obj.get("content") or "").strip()
                if dt and dt not in seen_think:
                    seen_think.add(dt)
                    buf_thinks.append(dt)

            # 工具调用
            if ev_type in ("tool_call", "tool_use", "function_call"):
                buf_steps.append({"label": _tool_step_label(obj), "status": "ok"})
            elif isinstance(obj.get("tool_calls"), list):
                for tc in obj["tool_calls"]:
                    if isinstance(tc, dict):
                        buf_steps.append({"label": _tool_step_label(tc), "status": "ok"})

            # 正文输出（兼容 delta / message.content block list / result.content / text）
            if ev_type in ("text_delta", "assistant_delta", "content_delta"):
                dt = obj.get("delta") or obj.get("text") or ""
                if isinstance(dt, dict):
                    dt = dt.get("text") or ""
                if dt:
                    if not buf_texts:
                        buf_texts.append(str(dt))
                    else:
                        buf_texts[-1] += str(dt)
            elif ev_type == "assistant" and isinstance(obj.get("message"), dict):
                t_list, th_list, st_list = _extract_blocks(obj["message"].get("content"))
                if t_list:
                    buf_texts.clear()
                    buf_texts.append("\n\n".join(t_list))
                for thv in th_list:
                    if thv not in seen_think:
                        seen_think.add(thv)
                        buf_thinks.append(thv)
                buf_steps.extend(st_list)
            elif ev_type in ("final", "result", "message", "response", "done"):
                cand = (
                    obj.get("response")
                    or obj.get("text")
                    or (obj.get("content") if isinstance(obj.get("content"), str) else "")
                    or (res_obj.get("content") if (res_obj and isinstance(res_obj.get("content"), str)) else "")
                    or (res_obj.get("response") if res_obj else "")
                    or (res_obj.get("text") if res_obj else "")
                )
                if isinstance(cand, str) and cand.strip():
                    buf_texts.clear()
                    buf_texts.append(cand.strip())
            elif not ev_type:
                for k in ("response", "text", "content"):
                    v = obj.get(k)
                    if isinstance(v, str) and v.strip():
                        buf_texts.append(v.strip())
                        break

        rc = -1
        try:
            proc = subprocess.Popen(
                argv,
                cwd=cwd if (cwd and os.path.isdir(cwd)) else None,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self._cli_env(),
                creationflags=_NO_WIN,
            )
            try:
                if proc.stdin:
                    proc.stdin.write(prompt.encode("utf-8"))
                    proc.stdin.close()
            except Exception:
                pass

            def _drain_stderr() -> None:
                if not proc.stderr:
                    return
                for raw_e in iter(proc.stderr.readline, b""):
                    line_e = raw_e.decode("utf-8", "replace").strip()
                    if line_e:
                        err_lines.append(line_e)

            te = threading.Thread(target=_drain_stderr, daemon=True)
            te.start()

            if proc.stdout:
                for raw_l in iter(proc.stdout.readline, b""):
                    ln = raw_l.decode("utf-8", "replace").strip()
                    if not ln:
                        continue
                    if ln.startswith("{") and ln.endswith("}"):
                        try:
                            obj = json.loads(ln)
                            _handle_json_event(obj)
                            _sync_live(final_status=None)
                            continue
                        except Exception:
                            pass
                    plain_lines.append(ln)
                    _sync_live(final_status=None)

            rc = proc.wait(timeout=300)
            te.join(timeout=2)
        except Exception as exc:
            _sync_live(final_status="error", error_text=f"豆包 CLI 执行异常：{exc}")
            return

        err_txt = "\n".join(err_lines).strip()
        if rc != 0:
            low = (err_txt + "\n" + "\n".join(plain_lines)).lower()
            if rc == 4 or "login_required" in low or "未登录" in err_txt:
                _invalidate_caches()
                _sync_live(
                    final_status="error",
                    error_text="豆包 CLI 未登录或登录态已过期，请点击「豆包工作」卡片上的「🔑 首次授权」重新扫码登录。",
                )
            else:
                detail = err_txt[:400] or "\n".join(plain_lines)[-400:] or f"退出码 {rc}"
                _sync_live(final_status="error", error_text=f"豆包 CLI 执行失败（rc={rc}）：{detail}")
            return

        if not buf_texts and not plain_lines and real_sid:
            # 兜底：若 stream-json 未捕获正文，自动从官方 --export 拉取本轮权威回复
            exp = self._poll_cli_export(real_sid)
            if exp and exp.get("messages"):
                for em in reversed(exp["messages"]):
                    if em.get("role") == "assistant" and str(em.get("text") or "").strip():
                        buf_texts.append(str(em["text"]).strip())
                        break
        if not buf_texts and not plain_lines:
            buf_texts.append("（豆包 CLI 已完成执行，但未返回文本输出）")
        _sync_live(final_status="completed")
        # 刷新会话列表缓存以便下次看到新会话
        with _CACHE_LOCK:
            _LIST_CACHE["ts"] = 0.0

    def _run_ark_async(self, sid: str, model_id: str, mode: str, api_key: str, base_url: str) -> None:
        with _RUNS_LOCK:
            rec = _SESSIONS.get(sid)
            if not rec:
                return
            history = list(rec.get("apiHistory") or [])

        url = base_url.rstrip("/") + "/chat/completions"
        payload: Dict[str, Any] = {"model": model_id, "messages": history, "temperature": 0.3}
        if "low" in mode.lower() or "标准" in mode:
            payload["thinking"] = {"type": "disabled"}

        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
            method="POST",
        )
        reply_txt = ""
        think_txt = ""
        status = "completed"
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            msg = (((data.get("choices") or [{}])[0]) or {}).get("message") or {}
            reply_txt = str(msg.get("content") or "").strip() or "(方舟模型未返回文本内容)"
            think_txt = str(msg.get("reasoning_content") or "").strip()
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", "replace")[:400]
            except Exception:
                pass
            status = "error"
            reply_txt = f"火山方舟 API 调用失败（HTTP {e.code}）：{err_body or e.reason}"
        except Exception as e:
            status = "error"
            reply_txt = f"火山方舟 API 请求异常：{e}"

        now_iso = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with _RUNS_LOCK:
            rec = _SESSIONS.get(sid)
            if not rec:
                return
            rec["running"] = False
            rec["updatedAt"] = now_iso
            rec["_ts"] = time.time()
            if status == "completed":
                rec.setdefault("apiHistory", []).append({"role": "assistant", "content": reply_txt})
            rec.setdefault("messages", []).append({
                "role": "assistant",
                "harness": self.id,
                "sessionId": sid,
                "model": model_id,
                "cotSource": "火山方舟 reasoning_content",
                "status": status,
                "thinking": think_txt,
                "thinkingBlocks": [think_txt] if think_txt else [],
                "steps": [],
                "text": reply_txt,
                "createdAt": now_iso,
            })

    def _dispatch(
        self,
        sid: str,
        prompt: str,
        project_path: str = "",
        title: str = "",
        model: str = "",
        mode: str = "",
        permission: str = "",
        is_resume: bool = False,
    ) -> Dict[str, Any]:
        chosen = str(model or "").strip()
        ark_key = self._ark_key()
        cli_base = self._cli_argv()
        is_desktop_handoff = ("desktop-handoff" in chosen) or ("桌面客户端接力" in mode)
        is_ark_explicit = ("火山方舟" in chosen) or ("方舟" in chosen) or chosen.startswith("ep-")

        # 1) 桌面协同接力模式（用户主动选择或无 CLI / 无 Ark Key）
        if is_desktop_handoff or (not cli_base and not ark_key):
            full_text = f"[工作区：{project_path}]\n{prompt}" if project_path else prompt
            copied, cp_err = _copy_to_clipboard(full_text)
            wake_res = self.wake_app()
            now_iso = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            msg_lines = [
                "已通过 **桌面协同（Desktop Handoff）** 唤醒「豆包工作」客户端：",
                "",
                f"- **剪贴板状态**：{'✅ 已复制指令，在豆包窗口直接 `Ctrl+V` 粘贴发送即可' if copied else '⚠️ 剪贴板写入失败（' + cp_err + '）'}",
                f"- **窗口状态**：{wake_res.get('message') or wake_res.get('error') or '已触发唤醒'}",
                "- 若在豆包里运行的是 **Agent 模式**，点右上角 `↻` 可自动回读 `.sessions` 执行轨迹；"
                + ("若想后台自动执行，请改选顶部 **豆包官方账号额度** 模型（`doubao-cli`）。" if cli_base else "安装 `@bytedance/doubao-cli` 后即可直接后台执行。"),
            ]
            a_msg = {
                "role": "assistant",
                "harness": self.id,
                "sessionId": sid,
                "model": DESKTOP_HANDOFF_MODEL,
                "cotSource": "desktop-handoff",
                "status": "completed",
                "steps": [
                    {"label": "clipboard · 复制指令到剪贴板", "status": "ok" if copied else "error"},
                    {"label": f"wake_app · 唤醒 {self.name}", "status": "ok" if wake_res.get("ok") else "error"},
                ],
                "text": "\n".join(msg_lines),
                "createdAt": now_iso,
            }
            with _RUNS_LOCK:
                rec = _SESSIONS.setdefault(sid, {"id": sid, "title": title or prompt.splitlines()[0][:40], "messages": [], "apiHistory": [], "source": "doubaowork-handoff"})
                rec["running"] = False
                rec["updatedAt"] = now_iso
                rec["_ts"] = time.time()
                rec["messages"].append({"role": "user", "text": prompt, "createdAt": now_iso})
                rec["messages"].append(a_msg)
            return {
                "ok": True,
                "sessionId": sid,
                "syncedNative": False,
                "initialStatus": "completed",
                "assistantMessage": a_msg,
                "modelUsed": DESKTOP_HANDOFF_MODEL,
                "message": "已复制到剪贴板并唤醒豆包工作客户端",
            }

        # 2) 官方火山方舟 API（用户显式选方舟模型且已配 Key，或无 CLI 但有 Key）
        if (is_ark_explicit and ark_key) or (not cli_base and ark_key):
            model_id = _extract_id(chosen) or self._ark_custom_model() or _extract_id(ARK_BUILTIN_MODELS[0])
            now_iso = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with _RUNS_LOCK:
                rec = _SESSIONS.setdefault(sid, {"id": sid, "title": title or prompt.splitlines()[0][:40], "messages": [], "apiHistory": [], "source": "doubaowork-ark"})
                rec["running"] = True
                rec["updatedAt"] = now_iso
                rec["_ts"] = time.time()
                user_ctx = f"[当前项目路径：{project_path}]\n{prompt}" if (project_path and not rec["apiHistory"]) else prompt
                rec["apiHistory"].append({"role": "user", "content": user_ctx})
                rec["messages"].append({"role": "user", "text": prompt, "createdAt": now_iso})
            threading.Thread(target=self._run_ark_async, args=(sid, model_id, mode, ark_key, self._ark_base()), daemon=True).start()
            return {"ok": True, "sessionId": sid, "syncedNative": True, "modelUsed": model_id, "message": f"已通过火山方舟 API（{model_id}）派发执行"}

        # 3) 主通道：官方 `@bytedance/doubao-cli`
        auth = self._check_cli_auth()
        if not auth.get("loggedIn"):
            return {
                "ok": False,
                "needLogin": True,
                "error": "豆包 CLI 尚未登录，请先点击「豆包工作」卡片上的「🔑 首次授权」扫码登录（使用豆包官方账号额度）。",
            }

        argv = list(cli_base)
        resume_real = ""
        if is_resume:
            with _RUNS_LOCK:
                rec_existing = _SESSIONS.get(sid)
                if rec_existing and rec_existing.get("realSessionId"):
                    resume_real = str(rec_existing["realSessionId"])
            if not resume_real and not sid.startswith(("dw_", "dwcli_")) and not os.path.isdir(os.path.join(self._sessions_root(), sid)):
                resume_real = sid

        if resume_real:
            argv += ["--resume", resume_real]

        model_id, model_meta = self._resolve_cli_model_meta(chosen)
        if model_id and model_id not in ("default", "desktop-handoff"):
            argv += ["--model", model_id]

        mode_id = _extract_id(mode).lower()
        if mode_id == "plan":
            argv.append("--plan")
        elif mode_id in _EFFORT_VALUES:
            eff_to_use = mode_id
            if isinstance(model_meta, dict) and model_meta.get("efforts"):
                supported = [str(x).lower() for x in model_meta["efforts"]]
                if eff_to_use not in supported:
                    eff_to_use = str(model_meta.get("default_effort") or "").lower()
                    if eff_to_use not in supported:
                        eff_to_use = supported[0] if supported else ""
            if eff_to_use:
                argv += ["--effort", eff_to_use]

        perm_id = _extract_id(permission)
        if perm_id in ("ask_always", "ask_risky", "always_allow"):
            argv += ["--permission-mode", perm_id]

        argv += ["--output-format", "stream-json"]
        if project_path and os.path.isdir(project_path):
            argv += ["-C", project_path]
        argv += ["-p", "-"]

        now_iso = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with _RUNS_LOCK:
            rec = _SESSIONS.setdefault(sid, {
                "id": sid,
                "realSessionId": resume_real,
                "title": title or prompt.splitlines()[0][:40] or "豆包 CLI 任务",
                "projectId": "",
                "messages": [],
                "apiHistory": [],
                "source": "doubao-cli",
            })
            if is_resume and not rec["messages"] and resume_real:
                exp = self._poll_cli_export(resume_real)
                if exp and exp.get("messages"):
                    rec["messages"] = list(exp["messages"])
            rec["running"] = True
            rec["updatedAt"] = now_iso
            rec["_ts"] = time.time()
            rec["messages"].append({"role": "user", "text": prompt, "createdAt": now_iso})
            rec["_liveIdx"] = -1

        threading.Thread(
            target=self._run_cli_async,
            args=(sid, argv, prompt, project_path, chosen or CLI_DEFAULT_MODEL),
            daemon=True,
        ).start()
        return {
            "ok": True,
            "sessionId": resume_real or sid,
            "syncedNative": True,
            "modelUsed": chosen or CLI_DEFAULT_MODEL,
            "message": f"已通过官方豆包 CLI 派发（{chosen or CLI_DEFAULT_MODEL}）",
        }

    def create_session(
        self,
        project: Dict[str, Any],
        title: str,
        model: str,
        mode: str,
        permission: str,
        team_enabled: bool,
        prompt: str,
        tags: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        sid = f"dwcli_{uuid.uuid4().hex[:10]}"
        return self._dispatch(
            sid=sid,
            prompt=prompt,
            project_path=str((project or {}).get("path") or ""),
            title=title,
            model=model,
            mode=mode,
            permission=permission,
            is_resume=False,
        )

    def resume_session(
        self,
        session_id: str,
        prompt: str,
        model: str = "",
        mode: str = "",
        permission: str = "",
        title: str = "",
    ) -> Dict[str, Any]:
        sid = str(session_id or "").strip() or f"dwcli_{uuid.uuid4().hex[:10]}"
        return self._dispatch(
            sid=sid,
            prompt=prompt,
            title=title,
            model=model,
            mode=mode,
            permission=permission,
            is_resume=True,
        )

    def poll_status(self, session_id: str) -> Dict[str, Any]:
        sid = str(session_id or "").strip()
        if not sid:
            return {"ok": False, "error": "缺少 sessionId"}
        with _RUNS_LOCK:
            rec = _SESSIONS.get(sid)
            if not rec:
                for cand in _SESSIONS.values():
                    if cand.get("realSessionId") == sid:
                        rec = cand
                        break
            if rec:
                return {
                    "ok": True,
                    "runState": "RUN_STATE_RUNNING" if rec.get("running") else "RUN_STATE_IDLE",
                    "sessionId": rec.get("realSessionId") or sid,
                    "summary": rec.get("title") or "",
                    "cotSource": self.cot_support,
                    "messages": compact_turn_messages(list(rec.get("messages") or []), max_turns=120),
                    "artifacts": [],
                    "updatedAt": rec.get("updatedAt") or "",
                    "source": rec.get("source") or "doubao-cli",
                }
        native = self._poll_native_agent_session(sid)
        if native:
            return native
        exported = self._poll_cli_export(sid)
        if exported:
            return exported
        return {"ok": True, "runState": "RUN_STATE_IDLE", "sessionId": sid, "messages": [], "artifacts": []}

    def archive_session(self, session_id: str, archived: bool = True) -> Dict[str, Any]:
        return {
            "ok": True,
            "syncedNative": False,
            "message": "仅在中台归档（豆包 CLI / 客户端暂无原生归档同步 API，历史会话保留）",
        }
