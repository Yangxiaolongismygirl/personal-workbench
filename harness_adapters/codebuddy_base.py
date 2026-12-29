# -*- coding: utf-8 -*-
"""
CodeBuddy 家族（WorkBuddy & WorkBuddy AI）共享适配器基类

通过各客户端自带的官方 CLI (`codebuddy-lite-wb.mjs`) 与本地会话存储直连：
  - 动态读取 `~/.<home>/cache/acc-product-config-v3-*.json` 中的可用模型列表（与自定义 `models.json`，严格剥离 apiKey/url）。
  - 读取官方 `--permission-mode` 选项。
  - 读取 `workspace-display-names.json` 与 `projects/*/*.jsonl`（WorkBuddy 额外只读合并 `codebuddy-sessions.vscdb`）。
  - 异步拉起 CLI (`-p --output-format json`) 支持新建/续接/工具模式/Swarm，并实时回读输出与思考链（若有）。
  - 归档策略诚实报告：客户端暂无原生归档 API，仅中台归档，本地会话文件保留。
"""
import glob
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid
from typing import Any, Dict, List, Optional, Tuple

from .base import BaseHarnessAdapter, compact_turn_messages

_RUNS_LOCK = threading.Lock()
_ACTIVE_RUNS: Dict[str, Dict[str, Any]] = {}
_LOGIN_LOCK = threading.Lock()
_LOGIN_SERVERS: Dict[str, Dict[str, Any]] = {}


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])

CLI_PERMISSIONS = [
    "default（按需审批）",
    "acceptEdits（自动改文件）",
    "plan（只读规划）",
    "dontAsk（减少确认）",
    "auto（智能自动）",
    "bypassPermissions（全自动放行）",
]

CLI_MODES = [
    "Agent（标准执行）",
    "Craft（深度工程）",
    "Plan（只读规划）",
]


def _extract_id(label: str) -> str:
    s = str(label or "").strip()
    m = re.match(r"^([a-zA-Z0-9._:-]+)", s)
    return m.group(1) if m else s


def _fmt_ts(val: Any) -> str:
    if val is None or val == "":
        return ""
    try:
        if isinstance(val, (int, float)) or (isinstance(val, str) and re.fullmatch(r"\d+(\.\d+)?", val.strip())):
            num = float(val)
            if num >= 1e12:
                num /= 1000.0
            if num >= 1e9:
                return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(num))
    except Exception:
        pass
    return str(val).strip()


def _parse_ver_tuple(name: str) -> Tuple[int, ...]:
    nums = re.findall(r"\d+", name)
    return tuple(int(x) for x in nums) if nums else (0,)


def _extract_content_parts(content: Any) -> Tuple[str, str, List[Dict[str, str]]]:
    """从 message.content 提取 (text, thinking, steps)。"""
    texts: List[str] = []
    thinks: List[str] = []
    steps: List[Dict[str, str]] = []
    if isinstance(content, str):
        return content, "", []
    if isinstance(content, list):
        for blk in content:
            if not isinstance(blk, dict):
                continue
            bt = str(blk.get("type") or "")
            if bt in ("output_text", "text", "input_text"):
                t = str(blk.get("text") or blk.get("output_text") or "").strip()
                if t:
                    texts.append(t)
            elif bt in ("thinking", "reasoning", "reasoning_content"):
                th = str(blk.get("thinking") or blk.get("reasoning") or blk.get("text") or "").strip()
                if th:
                    thinks.append(th)
            elif bt in ("tool_use", "function_call", "tool_call"):
                nm = str(blk.get("name") or blk.get("tool") or "tool")
                steps.append({"label": nm, "status": "ok"})
    return "\n".join(texts), "\n".join(thinks), steps


class CodeBuddyFamilyAdapter(BaseHarnessAdapter):
    tier = "t2"
    tier_label = "Tier 2 官方 CLI 直连"
    cot_support = "projects/*.jsonl (thinking/output_text)"
    app_root: str = ""
    home_dir: str = ""
    vscdb_path: str = ""
    fallback_bash_candidates: List[str] = [
        r"%LOCALAPPDATA%\Programs\WorkBuddy\versions\5.13.2\resources\vendor\PortableGit\bin\bash.exe",
    ]
    archive_note = "仅中台归档（客户端暂无公开归档 API，本地会话文件保留）。"

    def _find_latest_version_dir(self) -> str:
        vers_dir = os.path.join(self.app_root, "versions")
        if not os.path.isdir(vers_dir):
            return ""
        valid = []
        for entry in os.listdir(vers_dir):
            if entry.startswith("."):
                continue
            full = os.path.join(vers_dir, entry)
            cli_mjs = os.path.join(full, "resources", "app.asar.unpacked", "cli", "dist", "codebuddy-lite-wb.mjs")
            if os.path.isdir(full) and os.path.isfile(cli_mjs):
                valid.append((_parse_ver_tuple(entry), full))
        if not valid:
            return ""
        valid.sort(key=lambda x: x[0], reverse=True)
        return valid[0][1]

    def _cli_paths(self) -> Tuple[str, str, str]:
        """返回 (cli_mjs, product_json, bash_exe)。"""
        ver = self._find_latest_version_dir()
        if not ver:
            return "", "", ""
        cli_mjs = os.path.join(ver, "resources", "app.asar.unpacked", "cli", "dist", "codebuddy-lite-wb.mjs")
        prod_internal = os.path.join(ver, "resources", "app.asar.unpacked", "cli", "product.internal.json")
        prod_default = os.path.join(ver, "resources", "app.asar.unpacked", "cli", "product.json")
        prod_json = prod_internal if os.path.isfile(prod_internal) else prod_default
        bash_exe = os.path.join(ver, "resources", "vendor", "PortableGit", "bin", "bash.exe")
        if not os.path.isfile(bash_exe):
            for cand in self.fallback_bash_candidates:
                exp = os.path.expandvars(cand)
                if os.path.isfile(exp):
                    bash_exe = exp
                    break
        if not os.path.isfile(bash_exe):
            # 尝试在 WorkBuddy versions 下自动找任意版本自带 PortableGit
            wb_vers = os.path.expandvars(r"%LOCALAPPDATA%\Programs\WorkBuddy\versions")
            if os.path.isdir(wb_vers):
                for e in sorted(os.listdir(wb_vers), reverse=True):
                    c = os.path.join(wb_vers, e, "resources", "vendor", "PortableGit", "bin", "bash.exe")
                    if os.path.isfile(c):
                        bash_exe = c
                        break
        return (
            cli_mjs if os.path.isfile(cli_mjs) else "",
            prod_json if os.path.isfile(prod_json) else "",
            bash_exe if os.path.isfile(bash_exe) else "",
        )

    def _find_interactive_cli(self) -> Tuple[str, str]:
        """查找完整版交互式 @tencent-ai/codebuddy-code 入口，返回 (node_exe, full_cli_entry)。"""
        node_exe = shutil.which("node") or ""
        if not node_exe or not os.path.isfile(node_exe):
            for cand in (
                os.path.expanduser(r"~\nodejs\node.exe"),
                os.path.expandvars(r"%ProgramFiles%\nodejs\node.exe"),
            ):
                if os.path.isfile(cand):
                    node_exe = cand
                    break
        if not node_exe or not os.path.isfile(node_exe):
            node_exe = ""

        cli_candidates: List[str] = []
        which_cb = shutil.which("codebuddy")
        if which_cb:
            cb_dir = os.path.dirname(which_cb)
            cli_candidates.append(os.path.join(cb_dir, "node_modules", "@tencent-ai", "codebuddy-code", "bin", "codebuddy"))
        cli_candidates.extend([
            os.path.expanduser(r"~\nodejs\node_modules\@tencent-ai\codebuddy-code\bin\codebuddy"),
            os.path.expandvars(r"%APPDATA%\npm\node_modules\@tencent-ai\codebuddy-code\bin\codebuddy"),
        ])

        full_cli_entry = ""
        seen = set()
        for entry in cli_candidates:
            norm = os.path.normcase(os.path.abspath(entry))
            if norm in seen:
                continue
            seen.add(norm)
            tui_bundle = os.path.join(os.path.dirname(os.path.dirname(entry)), "dist", "codebuddy.js")
            if os.path.isfile(entry) and os.path.isfile(tui_bundle):
                full_cli_entry = entry
                break
        return node_exe, full_cli_entry

    def probe(self) -> Dict[str, Any]:
        exe = self.find_exe()
        running = self.is_process_running()
        cli_mjs, prod_json, bash_exe = self._cli_paths()
        cli_ok = bool(cli_mjs and bash_exe)
        node_exe, full_cli_entry = self._find_interactive_cli()
        if cli_ok and running:
            st = "CLI 直连就绪 · 客户端在线"
        elif cli_ok:
            st = "CLI 直连就绪"
        elif running:
            st = "客户端在线（缺 CLI）"
        else:
            st = "未安装"
        detail = f"CLI: {os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(cli_mjs)))) if cli_mjs else '未找到'}"
        if self.home_dir and os.path.isdir(self.home_dir):
            detail += f" · 数据目录：{os.path.basename(self.home_dir)}"
        return {
            "installed": bool(exe or cli_mjs),
            "exePath": exe,
            "online": bool(cli_ok or running),
            "apiConnected": cli_ok,
            "supportsCliLogin": bool(cli_ok and node_exe and full_cli_entry),
            "statusText": st,
            "statusDetail": detail,
            "implemented": True,
        }

    def _system_proxy_url(self) -> str:
        try:
            proxies = urllib.request.getproxies() or {}
            return str(proxies.get("https") or proxies.get("http") or "").strip()
        except Exception:
            return ""

    def _build_cli_login_cmd(self, node_exe: str, full_cli_entry: str, bash_exe: str, prod_json: str) -> str:
        lines = [
            "@echo off",
            "chcp 65001 >nul",
            f"title {self.name} 官方 CLI 一次性登录",
            "set CODEBUDDY_FORCE_HEADLESS_BUNDLE=",
            "set CODEBUDDY_FORCE_LITE_WB_BUNDLE=",
            "set CODEBUDDY_BASE_URL=",
            "set CODEBUDDY_API_KEY=",
            f'set "CODEBUDDY_CODE_GIT_BASH_PATH={bash_exe}"',
        ]
        if self.id == "workbuddy_ai":
            proxy_url = self._system_proxy_url()
            if proxy_url and not os.environ.get("HTTPS_PROXY") and not os.environ.get("https_proxy"):
                lines.append(f'set "HTTPS_PROXY={proxy_url}"')
            if proxy_url and not os.environ.get("HTTP_PROXY") and not os.environ.get("http_proxy"):
                lines.append(f'set "HTTP_PROXY={proxy_url}"')
        if prod_json:
            lines.append(f'set "ACC_PRODUCT_CONFIG_PATH={prod_json}"')
        lines.extend([
            "echo ============================================================",
            f"echo   {self.name} 官方 CLI 一次性授权终端（完整交互版）",
            "echo   1. 未登录时会自动进入官方登录引导（或在 TUI 内输入 /login 回车）",
            "echo   2. 首次浏览器授权完成后即持久化记住，之后无需再点登录",
            "echo   3. 若仅使用本地自定义模型（如 custom-local:*），可免登录直接对话",
            "echo ============================================================",
            "echo.",
            f'"{node_exe}" "{full_cli_entry}"',
        ])
        return "\r\n".join(lines) + "\r\n"

    def _stop_login_server(self) -> None:
        with _LOGIN_LOCK:
            rec = _LOGIN_SERVERS.pop(self.id, None)
        proc = rec.get("proc") if isinstance(rec, dict) else None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def launch_cli_login(self) -> Dict[str, Any]:
        """无黑窗启动官方 CodeBuddy Web UI (--serve)，嵌入工作台可视化授权弹窗。"""
        cli_mjs, prod_json, bash_exe = self._cli_paths()
        if not cli_mjs or not bash_exe:
            return {"ok": False, "error": f"未找到 {self.name} 官方 CLI 或自带 PortableGit bash"}
        node_exe, full_cli_entry = self._find_interactive_cli()
        if not node_exe or not full_cli_entry:
            return {
                "ok": False,
                "error": (
                    "未检测到完整版官方 CodeBuddy CLI（桌面端内嵌的 codebuddy-lite-wb.mjs 无交互界面），"
                    "请先安装：npm i -g @tencent-ai/codebuddy-code"
                ),
            }
        if not prod_json:
            cdir = os.path.join(self.home_dir, "cache")
            if os.path.isdir(cdir):
                cfgs = sorted(
                    glob.glob(os.path.join(cdir, "acc-product-config-v3-*.json")),
                    key=os.path.getmtime,
                    reverse=True,
                )
                if cfgs:
                    prod_json = cfgs[0]

        self._stop_login_server()
        port = _find_free_port()
        env = dict(os.environ)
        for k in ("CODEBUDDY_FORCE_HEADLESS_BUNDLE", "CODEBUDDY_FORCE_LITE_WB_BUNDLE", "CODEBUDDY_BASE_URL", "CODEBUDDY_API_KEY"):
            env.pop(k, None)
        env["CODEBUDDY_CODE_GIT_BASH_PATH"] = bash_exe
        if prod_json:
            env["ACC_PRODUCT_CONFIG_PATH"] = prod_json
        if self.id == "workbuddy_ai":
            proxy_url = self._system_proxy_url()
            if proxy_url and not env.get("HTTPS_PROXY") and not env.get("https_proxy"):
                env["HTTPS_PROXY"] = proxy_url
            if proxy_url and not env.get("HTTP_PROXY") and not env.get("http_proxy"):
                env["HTTP_PROXY"] = proxy_url

        work_cwd = self.home_dir if os.path.isdir(self.home_dir) else os.path.expanduser("~")
        kw: Dict[str, Any] = {
            "cwd": work_cwd,
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
        }
        if os.name == "nt":
            kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW

        try:
            proc = subprocess.Popen(
                [node_exe, full_cli_entry, "--serve", "--port", str(port), "--host", "127.0.0.1"],
                **kw,
            )
        except Exception as e:
            return {"ok": False, "error": f"启动 {self.name} 可视化授权服务失败：{e}"}

        state: Dict[str, Any] = {
            "proc": proc,
            "port": port,
            "status": "starting",
            "webUrl": "",
            "message": f"正在启动 {self.name} 官方可视化授权页…",
            "lines": [],
        }
        with _LOGIN_LOCK:
            _LOGIN_SERVERS[self.id] = state

        ready_evt = threading.Event()

        def _watch_serve() -> None:
            try:
                if proc.stdout:
                    for raw in iter(proc.stdout.readline, b""):
                        ln = raw.decode("utf-8", "replace").strip()
                        if not ln:
                            continue
                        with _LOGIN_LOCK:
                            cur = _LOGIN_SERVERS.get(self.id)
                            if cur is not state:
                                return
                            state["lines"].append(ln)
                            m_url = re.search(r"(http://127\.0\.0\.1:\d+/\?password=[^\s]+)", ln)
                            if m_url:
                                state["webUrl"] = m_url.group(1)
                                state["status"] = "ready"
                                state["message"] = f"已启动 {self.name} 官方可视化授权页，请在下方界面完成登录（关闭窗口后自动停止临时服务）"
                                ready_evt.set()
                rc = proc.wait()
            except Exception as exc:
                with _LOGIN_LOCK:
                    if _LOGIN_SERVERS.get(self.id) is state:
                        state["status"] = "error"
                        state["message"] = f"授权服务异常：{exc}"
                ready_evt.set()
                return
            with _LOGIN_LOCK:
                if _LOGIN_SERVERS.get(self.id) is state and state["status"] != "cancelled":
                    if not state["webUrl"]:
                        tail = " | ".join(state["lines"][-3:])[:220]
                        state["status"] = "error"
                        state["message"] = tail or f"授权服务意外退出（rc={rc}）"
                    else:
                        state["status"] = "closed"
                        state["message"] = "授权服务已结束"
            ready_evt.set()

        threading.Thread(target=_watch_serve, daemon=True).start()
        ready_evt.wait(timeout=12.0)

        with _LOGIN_LOCK:
            st = state.get("status") or "starting"
            url = state.get("webUrl") or ""
            msg = state.get("message") or ""

        if st == "error" and not url:
            self._stop_login_server()
            return {"ok": False, "mode": "web_auth_modal", "harness": self.id, "error": msg or "启动授权页失败"}
        return {
            "ok": True,
            "mode": "web_auth_modal",
            "harness": self.id,
            "status": "ready" if url else st,
            "webUrl": url,
            "message": msg,
        }

    def get_cli_login_status(self) -> Dict[str, Any]:
        with _LOGIN_LOCK:
            st = _LOGIN_SERVERS.get(self.id)
            if not st:
                return {"ok": True, "mode": "web_auth_modal", "harness": self.id, "status": "idle", "webUrl": "", "message": ""}
            return {
                "ok": True,
                "mode": "web_auth_modal",
                "harness": self.id,
                "status": st.get("status") or "idle",
                "webUrl": st.get("webUrl") or "",
                "message": st.get("message") or "",
            }

    def cancel_cli_login(self) -> Dict[str, Any]:
        with _LOGIN_LOCK:
            st = _LOGIN_SERVERS.get(self.id)
            if st:
                st["status"] = "cancelled"
        self._stop_login_server()
        return {"ok": True, "mode": "web_auth_modal", "harness": self.id, "status": "cancelled"}

    def list_models_and_modes(self) -> Dict[str, Any]:
        models: List[str] = []
        seen = set()
        # 1. 从最新 acc-product-config-v3-*.json 动态读取（不含密钥）
        cdir = os.path.join(self.home_dir, "cache")
        if os.path.isdir(cdir):
            cfgs = sorted(
                glob.glob(os.path.join(cdir, "acc-product-config-v3-*.json")),
                key=os.path.getmtime,
                reverse=True,
            )
            if cfgs:
                try:
                    raw = json.load(open(cfgs[0], "r", encoding="utf-8-sig"))
                    name_map = {}
                    for m in raw.get("models") or []:
                        if isinstance(m, dict) and m.get("id"):
                            name_map[str(m["id"])] = str(m.get("name") or m["id"])
                    agent_models = []
                    agents = raw.get("agents") or []
                    if agents and isinstance(agents[0], dict):
                        agent_models = agents[0].get("models") or []
                    source_ids = agent_models if agent_models else list(name_map.keys())
                    for mid in source_ids:
                        mid_s = str(mid or "").strip()
                        if not mid_s or mid_s in seen:
                            continue
                        seen.add(mid_s)
                        disp = name_map.get(mid_s)
                        models.append(f"{mid_s} ({disp} · 云端)" if disp and disp != mid_s else f"{mid_s} (云端)")
                except Exception:
                    pass

        # 2. 合并用户自定义 models.json（严格只读 id/name，绝对不读 apiKey/url）；优先置顶以便开箱直连
        custom_models: List[str] = []
        mfile = os.path.join(self.home_dir, "models.json")
        if os.path.isfile(mfile):
            try:
                raw_m = json.load(open(mfile, "r", encoding="utf-8-sig"))
                items = raw_m if isinstance(raw_m, list) else (raw_m.get("models") if isinstance(raw_m, dict) else [])
                for it in items or []:
                    if not isinstance(it, dict):
                        continue
                    mid_s = str(it.get("id") or it.get("name") or "").strip()
                    if not mid_s:
                        continue
                    cli_id = mid_s if mid_s.startswith("custom-") else f"custom-local:{mid_s}"
                    if cli_id not in seen:
                        seen.add(cli_id)
                        custom_models.append(f"{cli_id} (✓ 直连可用)")
            except Exception:
                pass
        if custom_models:
            models = custom_models + models

        if not models:
            models = ["auto"]

        return {
            "models": models,
            "defaultModel": models[0],
            "modes": list(CLI_MODES),
            "defaultMode": CLI_MODES[0],
            "source": "models.json + acc-product-config-v3",
        }

    def list_permissions(self) -> Dict[str, Any]:
        return {
            "permissions": list(CLI_PERMISSIONS),
            "defaultPerm": CLI_PERMISSIONS[0],
            "source": "codebuddy-cli",
        }

    def list_projects(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen_paths = set()
        # 1. workspace-display-names.json
        wdn = os.path.join(self.home_dir, "workspace-display-names.json")
        if os.path.isfile(wdn):
            try:
                raw = json.load(open(wdn, "r", encoding="utf-8-sig"))
                ws = raw.get("workspaces") or {}
                if isinstance(ws, dict):
                    for info in ws.values():
                        if not isinstance(info, dict):
                            continue
                        p = str(info.get("path") or "").strip()
                        nm = str(info.get("displayName") or os.path.basename(p.rstrip("\\/")) or "").strip()
                        if not p or "AppData\\Local\\Temp" in p or "workbuddy-host-cli" in p.lower():
                            continue
                        norm = p.lower().rstrip("\\/")
                        if norm in seen_paths:
                            continue
                        seen_paths.add(norm)
                        out.append({"name": nm[:60], "path": p, "source": self.id})
            except Exception:
                pass

        # 2. 扫描 projects/* 文件夹并读最新 jsonl 的 cwd
        pdir = os.path.join(self.home_dir, "projects")
        if os.path.isdir(pdir):
            for entry in sorted(os.listdir(pdir)):
                low = entry.lower()
                if "appdata-local-temp" in low or "workbuddy-host-cli" in low or "versions-5." in low:
                    continue
                sub = os.path.join(pdir, entry)
                if not os.path.isdir(sub):
                    continue
                jls = sorted(glob.glob(os.path.join(sub, "*.jsonl")), key=os.path.getmtime, reverse=True)
                cwd = ""
                if jls:
                    try:
                        with open(jls[0], "r", encoding="utf-8", errors="replace") as f:
                            for _ in range(6):
                                ln = f.readline().strip()
                                if not ln:
                                    break
                                try:
                                    o = json.loads(ln)
                                    if o.get("cwd"):
                                        cwd = str(o["cwd"]).strip()
                                        break
                                except Exception:
                                    pass
                    except Exception:
                        pass
                if not cwd or "appdata\\local\\temp" in cwd.lower():
                    continue
                norm = cwd.lower().rstrip("\\/")
                if norm in seen_paths:
                    continue
                seen_paths.add(norm)
                nm = os.path.basename(cwd.rstrip("\\/")) or entry[:40]
                out.append({"name": nm[:60], "path": cwd, "source": self.id})
        return out[:25]

    def _project_roots(self) -> List[str]:
        roots = []
        home_p = os.path.join(self.home_dir, "projects") if self.home_dir else ""
        cb_p = os.path.expanduser(r"~\.codebuddy\projects")
        for r in (home_p, cb_p):
            if r and os.path.isdir(r) and r.lower() not in {x.lower() for x in roots}:
                roots.append(r)
        return roots

    def _find_session_jsonl(self, session_id: str) -> str:
        if not session_id:
            return ""
        safe = os.path.basename(session_id)
        for pdir in self._project_roots():
            for sub in os.listdir(pdir):
                cand = os.path.join(pdir, sub, f"{safe}.jsonl")
                if os.path.isfile(cand):
                    return cand
        return ""

    def _mirror_session_to_home(self, session_id: str) -> None:
        """若 CLI 将会话写入了 ~/.codebuddy/projects/<proj>/<sid>.jsonl，同步镜像一份到 self.home_dir/projects/。"""
        if not session_id or not self.home_dir:
            return
        safe = os.path.basename(session_id)
        cb_p = os.path.expanduser(r"~\.codebuddy\projects")
        home_p = os.path.join(self.home_dir, "projects")
        if not os.path.isdir(cb_p) or os.path.normcase(cb_p) == os.path.normcase(home_p):
            return
        for sub in os.listdir(cb_p):
            src = os.path.join(cb_p, sub, f"{safe}.jsonl")
            if os.path.isfile(src):
                dst_dir = os.path.join(home_p, sub)
                dst = os.path.join(dst_dir, f"{safe}.jsonl")
                try:
                    os.makedirs(dst_dir, exist_ok=True)
                    tmp = dst + ".tmp"
                    shutil.copy2(src, tmp)
                    os.replace(tmp, dst)
                except Exception:
                    pass
                return

    def list_sessions(self, project_id: str = "", include_archived: bool = False) -> List[Dict[str, Any]]:
        by_id: Dict[str, Dict[str, Any]] = {}

        # 1. WorkBuddy 可选只读 codebuddy-sessions.vscdb
        if self.vscdb_path and os.path.isfile(self.vscdb_path):
            conn = None
            try:
                conn = sqlite3.connect(f"file:{self.vscdb_path}?mode=ro", uri=True, timeout=3)
                cur = conn.cursor()
                for k, v in cur.execute("SELECT key, value FROM ItemTable WHERE key LIKE 'session:%'"):
                    try:
                        o = json.loads(v)
                    except Exception:
                        continue
                    sid = str(o.get("conversationId") or k.split("session:", 1)[-1]).strip()
                    if not sid:
                        continue
                    title = str(o.get("customTitle") or o.get("title") or sid[:10]).strip()[:80]
                    ts_ms = int(o.get("updatedAt") or o.get("createdAt") or 0)
                    ts_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts_ms / 1000)) if ts_ms > 1000000 else ""
                    by_id[sid] = {
                        "id": sid,
                        "title": title,
                        "cwd": str(o.get("cwd") or ""),
                        "status": "RUN_STATE_IDLE",
                        "archived": False,
                        "updatedAt": ts_str,
                        "sortTs": ts_ms / 1000.0 if ts_ms else 0.0,
                        "source": "vscdb-ro",
                    }
            except Exception:
                pass
            finally:
                if conn:
                    try:
                        conn.close()
                    except Exception:
                        pass

        # 2. 扫描 projects/*/*.jsonl（含 self.home_dir 与 ~/.codebuddy，最新优先）
        files: List[Tuple[float, str]] = []
        seen_fp_keys = set()
        for pdir in self._project_roots():
            for sub in os.listdir(pdir):
                low = sub.lower()
                if "appdata-local-temp" in low or "workbuddy-host-cli" in low:
                    continue
                sp = os.path.join(pdir, sub)
                if not os.path.isdir(sp):
                    continue
                for fn in os.listdir(sp):
                    if fn.endswith(".jsonl"):
                        k = f"{low}/{fn.lower()}"
                        if k in seen_fp_keys:
                            continue
                        seen_fp_keys.add(k)
                        fp = os.path.join(sp, fn)
                        try:
                            files.append((os.path.getmtime(fp), fp))
                        except OSError:
                            pass
        files.sort(key=lambda x: x[0], reverse=True)
        for mtime, fp in files[:40]:
            sid = os.path.splitext(os.path.basename(fp))[0]
            if not sid:
                continue
            title = ""
            cwd = ""
            try:
                with open(fp, "r", encoding="utf-8", errors="replace") as f:
                    for _ in range(18):
                        ln = f.readline()
                        if not ln:
                            break
                        try:
                            o = json.loads(ln)
                        except Exception:
                            continue
                        if not cwd and o.get("cwd"):
                            cwd = str(o.get("cwd"))
                        if o.get("customTitle"):
                            title = str(o["customTitle"]).strip()
                        elif o.get("aiTitle") and not title:
                            title = str(o["aiTitle"]).strip()
                        elif o.get("type") == "message" and o.get("role") == "user" and not title:
                            t, _, _ = _extract_content_parts(o.get("content"))
                            t = re.sub(r"<system-reminder[\s\S]*?</system-reminder>", "", t or "", flags=re.I)
                            t = re.sub(r"<user_info[\s\S]*?</user_info>", "", t, flags=re.I)
                            t = t.replace("\n", " ").strip()
                            if t:
                                title = t[:60]
            except Exception:
                pass
            existing = by_id.get(sid)
            if existing:
                if title and (not existing["title"] or existing["title"] == sid[:10]):
                    existing["title"] = title[:80]
                if mtime > existing.get("sortTs", 0):
                    existing["sortTs"] = mtime
                    existing["updatedAt"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime))
            else:
                by_id[sid] = {
                    "id": sid,
                    "title": (title or f"会话 {sid[:10]}")[:80],
                    "cwd": cwd,
                    "status": "RUN_STATE_IDLE",
                    "archived": False,
                    "updatedAt": time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime)),
                    "sortTs": mtime,
                    "source": "jsonl-ro",
                }

        items = sorted(by_id.values(), key=lambda x: x.get("sortTs", 0), reverse=True)
        for it in items:
            it.pop("sortTs", None)
        return items[:35]

    def _resolve_session_cwd(self, session_id: str) -> str:
        fp = self._find_session_jsonl(session_id)
        if not fp:
            return ""
        try:
            with open(fp, "r", encoding="utf-8", errors="replace") as f:
                for _ in range(16):
                    ln = f.readline()
                    if not ln:
                        break
                    try:
                        o = json.loads(ln)
                    except Exception:
                        continue
                    cwd = str(o.get("cwd") or "").strip()
                    if cwd and os.path.isdir(cwd):
                        return cwd
        except Exception:
            pass
        return ""

    def _register_session_in_db(self, session_id: str, cwd: str, title: str, model: str, status: str = "completed") -> None:
        """将 CLI 创建/续接的会话注册到 ~/.<home>/workbuddy.db 的 sessions 表，确保桌面端侧栏可见。"""
        sid = str(session_id or "").strip()
        if not sid or sid.startswith("pending_") or sid.startswith("res_") or not self.home_dir:
            return
        db_path = os.path.join(self.home_dir, "workbuddy.db")
        if not os.path.isfile(db_path):
            return
        bak_path = db_path + ".hub.bak"
        try:
            if not os.path.isfile(bak_path):
                shutil.copy2(db_path, bak_path)
        except Exception:
            pass
        conn = None
        try:
            conn = sqlite3.connect(db_path, timeout=5)
            cur = conn.cursor()
            row_u = cur.execute(
                "SELECT user_id FROM sessions WHERE user_id IS NOT NULL AND user_id != '' ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
            if not row_u or not row_u[0]:
                return
            user_id = str(row_u[0])
            norm_cwd = (cwd or self.home_dir or "").replace("\\", "/")
            norm_key = norm_cwd.rstrip("/").lower()
            space_id = None
            try:
                for sp_id, sp_path in cur.execute("SELECT id, primary_folder_path FROM spaces WHERE deleted_at IS NULL"):
                    if sp_path and str(sp_path).replace("\\", "/").rstrip("/").lower() == norm_key:
                        space_id = str(sp_id)
                        break
            except Exception:
                space_id = None
            clean_m = _extract_id(model)
            now_ms = int(time.time() * 1000)
            db_status = "running" if status == "running" else "completed"
            clean_title = str(title or f"会话 {sid[:8]}").strip().replace("\n", " ")[:80]
            exists = cur.execute("SELECT 1 FROM sessions WHERE id = ?", (sid,)).fetchone()
            if exists:
                cur.execute(
                    "UPDATE sessions SET status=?, updated_at=?, last_activity_at=?, model=? WHERE id=?",
                    (db_status, now_ms, now_ms, clean_m, sid),
                )
            else:
                cur.execute(
                    "INSERT INTO sessions (id, cwd, user_id, title, status, created_at, updated_at, is_playground, model, "
                    "last_activity_at, source_mode, permission_mode, mode, transport, unread, pin_order, space_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 'craft', 'fullAccess', 'craft', 'local', 0, 0, ?)",
                    (sid, norm_cwd, user_id, clean_title, db_status, now_ms, now_ms, clean_m, now_ms, space_id),
                )
            conn.commit()
        except Exception:
            pass
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass

    def _run_cli_async(
        self,
        run_key: str,
        prompt: str,
        cwd: str,
        model: str,
        mode: str,
        permission: str,
        resume_sid: str = "",
        team_enabled: bool = False,
        extra_dirs: Optional[List[str]] = None,
        title: str = "",
    ) -> Dict[str, Any]:
        cli_mjs, prod_json, bash_exe = self._cli_paths()
        if not cli_mjs:
            return {"ok": False, "error": f"未找到 {self.name} 官方 CLI（codebuddy-lite-wb.mjs）"}
        if not bash_exe:
            return {"ok": False, "error": "未找到 Git Bash 运行时（PortableGit\\bin\\bash.exe）"}

        clean_model = _extract_id(model)
        clean_perm = _extract_id(permission)
        if clean_perm not in ("default", "acceptEdits", "plan", "dontAsk", "auto", "bypassPermissions"):
            clean_perm = "default"
        if "plan" in str(mode or "").lower():
            clean_perm = "plan"

        node_exe = self._find_interactive_cli()[0] or shutil.which("node") or "node"
        if node_exe == "node" and os.path.isfile(os.path.expanduser(r"~\nodejs\node.exe")):
            node_exe = os.path.expanduser(r"~\nodejs\node.exe")
        cmd = [node_exe, cli_mjs, "-p", "--verbose", "--output-format", "stream-json", "--permission-mode", clean_perm]
        if clean_perm not in ("plan", "default"):
            cmd.append("-y")
        if clean_model and not clean_model.startswith("待"):
            cmd.extend(["--model", clean_model])
        if team_enabled:
            cmd.append("--swarm")
        added_dirs = set()
        for d in list(extra_dirs or []):
            ds = str(d or "").strip()
            if ds and os.path.isdir(ds):
                norm_d = os.path.normpath(os.path.abspath(ds))
                if norm_d.lower() not in added_dirs:
                    added_dirs.add(norm_d.lower())
                    cmd.extend(["--add-dir", norm_d])
        if resume_sid and not resume_sid.startswith("pending_"):
            cmd.extend(["--resume", resume_sid])
        cmd.append(prompt)

        env = dict(os.environ)
        # 清理可能过期的环境变量，防止 codebuddy-lite-wb.mjs 卡死或 401
        env.pop("CODEBUDDY_BASE_URL", None)
        env.pop("CODEBUDDY_API_KEY", None)
        env["CODEBUDDY_CODE_GIT_BASH_PATH"] = bash_exe
        env["CODEBUDDY_FIRST_RUN_MCP_PREWAIT_TIMEOUT_MS"] = "800"
        if self.id == "workbuddy_ai":
            proxy_url = self._system_proxy_url()
            if proxy_url and not env.get("HTTPS_PROXY") and not env.get("https_proxy"):
                env["HTTPS_PROXY"] = proxy_url
            if proxy_url and not env.get("HTTP_PROXY") and not env.get("http_proxy"):
                env["HTTP_PROXY"] = proxy_url
        if prod_json:
            env["ACC_PRODUCT_CONFIG_PATH"] = prod_json

        work_cwd = cwd if (cwd and os.path.isdir(cwd)) else (self._resolve_session_cwd(resume_sid) if resume_sid else "")
        if not work_cwd:
            work_cwd = self.home_dir if os.path.isdir(self.home_dir) else None

        baseline_count = 0
        if resume_sid:
            fp0 = self._find_session_jsonl(resume_sid)
            if fp0:
                try:
                    with open(fp0, "r", encoding="utf-8", errors="replace") as f:
                        baseline_count = sum(1 for ln in f if '"type":"message"' in ln or '"type": "message"' in ln)
                except Exception:
                    pass

        run_state: Dict[str, Any] = {
            "runKey": run_key,
            "sessionId": resume_sid or run_key,
            "status": "running",
            "prompt": prompt,
            "model": clean_model,
            "outputText": "",
            "thinking": "",
            "steps": [],
            "error": "",
            "baselineMsgCount": baseline_count,
            "startedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
            "finishedAt": 0.0,
        }
        with _RUNS_LOCK:
            _ACTIVE_RUNS[run_key] = run_state
            if resume_sid:
                _ACTIVE_RUNS[resume_sid] = run_state

        def _worker():
            kw: Dict[str, Any] = {
                "cwd": work_cwd,
                "env": env,
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
            }
            if os.name == "nt":
                kw["creationflags"] = 0x08000000
            proc = None
            watchdog = None
            stderr_chunks: List[str] = []
            try:
                proc = subprocess.Popen(cmd, **kw)
                def _drain_stderr():
                    try:
                        if proc and proc.stderr:
                            for eln in proc.stderr:
                                stderr_chunks.append(eln)
                    except Exception:
                        pass
                t_err = threading.Thread(target=_drain_stderr, daemon=True)
                t_err.start()

                def _on_timeout():
                    with _RUNS_LOCK:
                        st_t = _ACTIVE_RUNS.get(run_key)
                        if st_t and st_t.get("status") == "running" and not st_t.get("outputText"):
                            st_t["status"] = "error"
                            st_t["finishedAt"] = time.time()
                            st_t["error"] = (
                                f"{self.name} 内嵌 CLI（codebuddy-lite-wb.mjs）在 60s 内仅完成了初始化认证，"
                                "未返回模型回复（该内嵌 CLI 可能依赖桌面端 Daemon 会话通道，建议点击「↗ 打开前端」在客户端内操作）。"
                            )
                            try:
                                if proc and proc.poll() is None:
                                    proc.kill()
                            except Exception:
                                pass

                watchdog = threading.Timer(60.0, _on_timeout)
                watchdog.daemon = True
                watchdog.start()

                txts: List[str] = []
                thinks: List[str] = []
                steps: List[Dict[str, Any]] = []
                final_res: Optional[Dict[str, Any]] = None
                for ln in proc.stdout:
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        o = json.loads(ln)
                    except Exception:
                        continue
                    if not isinstance(o, dict):
                        continue
                    with _RUNS_LOCK:
                        st = _ACTIVE_RUNS.get(run_key)
                        if not st:
                            continue
                        sid_ev = str(o.get("session_id") or o.get("sessionId") or "")
                        if sid_ev and sid_ev != st.get("sessionId"):
                            st["sessionId"] = sid_ev
                            _ACTIVE_RUNS[sid_ev] = st
                            self._register_session_in_db(sid_ev, work_cwd or "", title or prompt[:40], clean_model, "running")
                        otype = o.get("type")
                        if otype == "assistant":
                            msg_obj = o.get("message") if isinstance(o.get("message"), dict) else o
                            t, th, sp = _extract_content_parts(msg_obj.get("content"))
                            if t:
                                txts.append(t)
                                st["outputText"] = "\n".join(txts)[-5000:]
                            if th:
                                thinks.append(th)
                                st["thinking"] = "\n".join(thinks)[-4000:]
                            if sp:
                                steps.extend(sp)
                                st["steps"] = steps[-16:]
                        elif otype == "result":
                            final_res = o
                            r_txt = str(o.get("result") or o.get("text") or o.get("content") or "")
                            if r_txt:
                                st["outputText"] = r_txt[-5000:]
                            if o.get("is_error"):
                                st["error"] = str(o.get("error") or r_txt or "CLI 返回错误")[:500]
                        elif otype == "error":
                            st["error"] = str(o.get("message") or o.get("error") or o)[:500]
                if watchdog:
                    watchdog.cancel()
                try:
                    rc = proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    rc = -1
                    stderr_chunks.append("执行超时")
                t_err.join(timeout=0.5)
                stderr_txt = "".join(stderr_chunks).strip()
                with _RUNS_LOCK:
                    st = _ACTIVE_RUNS.get(run_key)
                    if st:
                        final_sid = str(st.get("sessionId") or resume_sid or "")
                        out_joined = str(st.get("outputText") or "")
                        err_joined = str(st.get("error") or "")
                        low_check = (out_joined + "\n" + err_joined).lower()
                        is_auth_err = ("authentication required" in low_check or "please use /login" in low_check)
                        if st.get("status") != "error":
                            st["finishedAt"] = time.time()
                            if is_auth_err:
                                st["status"] = "error"
                                st["outputText"] = ""
                                st["error"] = (
                                    "当前选择的云端模型尚未在命令行登录（需在终端运行 codebuddy 后执行 /login），"
                                    "请改选顶部标注「✓ 直连可用」的模型（如 custom-local:k3.1-pro）。"
                                )
                            elif final_res and final_res.get("is_error"):
                                st["status"] = "error"
                            elif rc == 0 and not st.get("error"):
                                st["status"] = "completed"
                            else:
                                st["status"] = "error"
                                if not st.get("error"):
                                    st["error"] = (stderr_txt or f"退出码 {rc}")[:500]
                        if final_sid:
                            self._mirror_session_to_home(final_sid)
                            self._register_session_in_db(final_sid, work_cwd or "", title or prompt[:40], clean_model, st.get("status") or "completed")
            except Exception as e:
                if watchdog:
                    watchdog.cancel()
                if proc:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                with _RUNS_LOCK:
                    st = _ACTIVE_RUNS.get(run_key)
                    if st and st.get("status") != "error":
                        st["finishedAt"] = time.time()
                        st["status"] = "error"
                        st["error"] = str(e)[:400]

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        time.sleep(1.8)
        with _RUNS_LOCK:
            cur = dict(_ACTIVE_RUNS.get(run_key) or {})
        if cur.get("status") == "error":
            return {"ok": False, "error": cur.get("error") or "CLI 启动失败"}
        return {
            "ok": True,
            "sessionId": cur.get("sessionId") or resume_sid or run_key,
            "syncedNative": True,
            "asyncRunning": cur.get("status") == "running",
        }

    def create_session(self, project, title, model, mode, permission, team_enabled, prompt, tags=None, extra_dirs=None) -> Dict[str, Any]:
        sid = str(uuid.uuid4())
        cwd = str((project or {}).get("path") or "")
        return self._run_cli_async(
            run_key=sid,
            prompt=prompt,
            cwd=cwd,
            model=model,
            mode=mode,
            permission=permission,
            resume_sid="",
            team_enabled=team_enabled,
            extra_dirs=extra_dirs,
            title=str(title or ""),
        )

    def resume_session(self, session_id, prompt, model="", mode="", permission="", title="", extra_dirs=None) -> Dict[str, Any]:
        sid = str(session_id or "").strip()
        return self._run_cli_async(
            run_key=f"res_{uuid.uuid4().hex[:8]}",
            prompt=prompt,
            cwd="",
            model=model,
            mode=mode,
            permission=permission,
            resume_sid=sid,
            team_enabled=False,
            extra_dirs=extra_dirs,
            title=str(title or ""),
        )

    def poll_status(self, session_id: str) -> Dict[str, Any]:
        sid = str(session_id or "").strip()
        if not sid:
            return {"ok": False, "error": "缺少 sessionId"}

        with _RUNS_LOCK:
            live = dict(_ACTIVE_RUNS.get(sid)) if sid in _ACTIVE_RUNS else None

        messages: List[Dict[str, Any]] = []
        fp = self._find_session_jsonl(sid)
        if fp:
            try:
                with open(fp, "r", encoding="utf-8", errors="replace") as f:
                    lines = f.readlines()[-3000:]
                for ln in lines:
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        o = json.loads(ln)
                    except Exception:
                        continue
                    if o.get("type") != "message":
                        continue
                    role = str(o.get("role") or "")
                    ts = _fmt_ts(o.get("timestamp"))
                    txt, think, steps = _extract_content_parts(o.get("content"))
                    if role == "user" and txt:
                        messages.append({"role": "user", "text": txt[:2600], "createdAt": ts})
                    elif role == "assistant" and (txt or think or steps):
                        low_txt = txt.lower()
                        msg_status = "completed"
                        if "authentication required" in low_txt or "please use /login" in low_txt:
                            msg_status = "error"
                            txt = (
                                "执行失败：当前选择的云端模型尚未在命令行登录（需在终端运行 codebuddy 后执行 /login），"
                                "请改选顶部标注「✓ 直连可用」的模型（如 custom-local:k3.1-pro）。"
                            )
                        messages.append({
                            "role": "assistant",
                            "harness": self.id,
                            "sessionId": sid,
                            "model": str((o.get("providerData") or {}).get("model") or ""),
                            "thinking": think[:4000],
                            "cotSource": f"{os.path.basename(self.home_dir)}/projects/*.jsonl" if think else "",
                            "steps": steps[:8],
                            "text": txt[:5000],
                            "status": msg_status,
                            "createdAt": ts,
                        })
            except Exception:
                pass

        if live:
            recent_done = (time.time() - float(live.get("finishedAt") or 0.0)) < 120.0
            disk_grew = len(messages) > int(live.get("baselineMsgCount") or 0)
            p_head = str(live.get("prompt") or "").strip()[:32]
            prompt_on_disk = bool(p_head and any(m.get("role") == "user" and p_head in str(m.get("text") or "") for m in messages[-6:]))
            if (live.get("status") == "running" or (recent_done and not disk_grew)) and p_head and not prompt_on_disk:
                messages.append({"role": "user", "text": live["prompt"][:2600], "createdAt": live.get("startedAt") or ""})
            if live.get("status") == "running":
                messages.append({
                    "role": "assistant",
                    "harness": self.id,
                    "sessionId": live.get("sessionId") or sid,
                    "model": live.get("model") or "",
                    "thinking": live.get("thinking") or "",
                    "cotSource": f"{os.path.basename(self.home_dir)}/projects/*.jsonl" if live.get("thinking") else "",
                    "steps": (live.get("steps") or [])[-12:],
                    "text": live.get("outputText") or "",
                    "status": "running",
                    "createdAt": live.get("startedAt") or "",
                })
                return {
                    "ok": True,
                    "sessionId": live.get("sessionId") or sid,
                    "runState": "RUN_STATE_RUNNING",
                    "archived": False,
                    "messages": compact_turn_messages(messages, max_turns=120),
                    "artifacts": [],
                    "cotSource": self.cot_support,
                    "source": "cli-live",
                }
            if live.get("status") == "error" and recent_done:
                messages.append({
                    "role": "assistant",
                    "harness": self.id,
                    "sessionId": live.get("sessionId") or sid,
                    "model": live.get("model") or "",
                    "text": f"执行失败：{live.get('error') or '未知错误'}",
                    "status": "error",
                    "createdAt": live.get("startedAt") or "",
                })
            elif live.get("outputText") and not disk_grew:
                messages.append({
                    "role": "assistant",
                    "harness": self.id,
                    "sessionId": live.get("sessionId") or sid,
                    "model": live.get("model") or "",
                    "thinking": live.get("thinking") or "",
                    "steps": (live.get("steps") or [])[-12:],
                    "text": live["outputText"],
                    "status": "completed",
                    "createdAt": live.get("startedAt") or "",
                })
            return {
                "ok": True,
                "sessionId": live.get("sessionId") or sid,
                "runState": "RUN_STATE_IDLE",
                "archived": False,
                "messages": compact_turn_messages(messages, max_turns=120),
                "artifacts": [],
                "cotSource": self.cot_support,
                "source": "cli-live+jsonl",
            }

        return {
            "ok": True,
            "sessionId": sid,
            "runState": "RUN_STATE_IDLE",
            "archived": False,
            "messages": compact_turn_messages(messages, max_turns=120),
            "artifacts": [],
            "cotSource": self.cot_support,
            "source": "jsonl-local",
        }

    def archive_session(self, session_id: str, archived: bool = True) -> Dict[str, Any]:
        return {
            "ok": True,
            "syncedNative": False,
            "archived": bool(archived),
            "message": f"仅中台归档（{self.name} 客户端暂无公开归档 API，本地会话保留）",
        }
