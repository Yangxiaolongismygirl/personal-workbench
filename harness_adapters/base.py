# -*- coding: utf-8 -*-
"""
Harness 统一适配器抽象基类（Meta-Harness Hub · BaseHarnessAdapter）

所有本地 Harness 适配器（Antigravity / WorkBuddy / DSH / WorkBuddy AI）
必须继承本类，并如实报告同步等级（Tier 1 / Tier 2 / Tier 3）与能力边界，
禁止伪造同步成功或硬编码假状态。
"""
import abc
import ctypes
import os
import re
import subprocess
import urllib.parse
from typing import Any, Dict, List, Optional

_IMAGE_EXTS_BASE = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".ico"}
_ARTIFACT_DENY_SUBSTRS = (
    ".env", "_config.json", "secrets", "credentials", "login data",
    "cookies", "cookie_store", "key-fallback", "id_rsa", ".pem", ".key",
    "\\.git\\", "/.git/", "harness_hub_config", "global_ai_config",
    "desktop_widget_config", "config.local.json", "cloud_tokens.json",
)
_ARTIFACT_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg",
    ".html", ".htm", ".md", ".txt", ".pdf", ".json", ".csv", ".tsv",
    ".xlsx", ".xls", ".docx", ".doc", ".pptx", ".ppt", ".zip", ".7z",
    ".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".css", ".lua", ".sql",
    ".xml", ".yaml", ".yml", ".log", ".mp4", ".mp3", ".wav", ".spine",
}


def _is_safe_artifact_candidate(path: str) -> bool:
    if not path:
        return False
    low = path.replace("/", "\\").lower()
    if any(bad in low for bad in _ARTIFACT_DENY_SUBSTRS):
        return False
    ext = os.path.splitext(low)[1]
    if ext not in _ARTIFACT_EXTS:
        return False
    return os.path.isfile(path)


def extract_artifacts_from_message(msg: Dict[str, Any], project_path: str = "", limit: int = 12) -> List[Dict[str, Any]]:
    """从单条 assistant 消息（artifacts/steps/正文）提取真实存在的本机产物文件。"""
    if not isinstance(msg, dict):
        return []
    found: List[Dict[str, Any]] = []
    seen = set()

    def _add(raw_p: str) -> None:
        if len(found) >= limit:
            return
        s = str(raw_p or "").strip().strip("`\"'()[]<>，。；：、")
        if not s:
            return
        if s.lower().startswith("file:///"):
            s = urllib.parse.unquote(s[8:])
            if os.name == "nt":
                s = s.replace("/", "\\")
        # 去除行号后缀如 foo.py#L10-L20
        s = re.sub(r"#L\d+(?:-L?\d+)?$", "", s)
        s = re.sub(r"\\\\", r"\\", s)
        cand = s
        if not os.path.isabs(cand) and project_path and os.path.isdir(project_path):
            cand = os.path.join(project_path, cand)
        if not os.path.isabs(cand):
            return
        norm = os.path.normpath(os.path.abspath(cand))
        key = norm.lower()
        if key in seen or not _is_safe_artifact_candidate(norm):
            return
        seen.add(key)
        ext = os.path.splitext(norm)[1].lower()
        try:
            sz = os.path.getsize(norm)
        except Exception:
            sz = 0
        found.append({
            "name": os.path.basename(norm),
            "path": norm,
            "kind": ext.lstrip(".") or "file",
            "size": sz,
            "isImage": ext in _IMAGE_EXTS_BASE,
        })

    # 1. 显式 artifacts 字段
    for a in (msg.get("artifacts") or []):
        if isinstance(a, dict) and a.get("path"):
            _add(a["path"])

    # 2. steps 中的写入/编辑/生成路径
    for st in (msg.get("steps") or []):
        lbl = str((st.get("label") if isinstance(st, dict) else st) or "")
        for m in re.finditer(r"([A-Za-z]:[\\/][^\s`\"'|<>()]+?\.[a-zA-Z0-9]{1,8})", lbl):
            _add(m.group(1))

    # 3. 正文中的 file:/// 链接与 Windows 绝对路径
    txt = str(msg.get("text") or "")
    if txt:
        for m in re.finditer(r"file:///([A-Za-z]:/[^\s)\]`\"'<>#]+(?:#L\d+(?:-L?\d+)?)?)", txt):
            _add("file:///" + m.group(1))
        for m in re.finditer(r"([A-Za-z]:[\\/][^\s`\"'|<>()\[\]*?]+?\.[a-zA-Z0-9]{1,8})", txt):
            _add(m.group(1))

    return found


def compact_turn_messages(messages: List[Dict[str, Any]], max_turns: int = 120) -> List[Dict[str, Any]]:
    """将连续的 assistant 中间步骤/思考聚合成单条 Turn 消息，避免长会话被尾部截断。"""
    compacted: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    cur_thinking_blocks: List[str] = []
    cur_thinking_seen = set()
    cur_steps: List[Dict[str, Any]] = []
    cur_texts: List[str] = []
    cur_artifacts: List[Dict[str, Any]] = []
    cur_art_seen = set()

    def _flush() -> None:
        nonlocal cur, cur_thinking_blocks, cur_thinking_seen, cur_steps, cur_texts, cur_artifacts, cur_art_seen
        if not cur:
            return
        blocks = cur_thinking_blocks[-20:]
        cur["thinkingBlocks"] = blocks
        cur["thinking"] = "\n\n---\n\n".join(blocks)[:6000] if blocks else ""
        cur["steps"] = cur_steps[:40]
        cur["text"] = "\n\n".join(cur_texts)[:8000] if cur_texts else ""
        if cur_artifacts:
            cur["artifacts"] = cur_artifacts[:12]
        if cur["text"] or blocks or cur["steps"] or cur_artifacts or cur.get("status") in ("running", "error"):
            compacted.append(cur)
        cur = None
        cur_thinking_blocks = []
        cur_thinking_seen = set()
        cur_steps = []
        cur_texts = []
        cur_artifacts = []
        cur_art_seen = set()

    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role in ("user", "router"):
            _flush()
            compacted.append(m)
            continue
        if role != "assistant":
            _flush()
            compacted.append(m)
            continue
        if cur is None:
            cur = {
                "role": "assistant",
                "harness": m.get("harness") or "",
                "sessionId": m.get("sessionId") or "",
                "model": m.get("model") or "",
                "cotSource": m.get("cotSource") or "",
                "status": m.get("status") or "completed",
                "createdAt": m.get("createdAt") or "",
                "stepIndex": m.get("stepIndex"),
            }
            if m.get("needConfig"):
                cur["needConfig"] = True
        if m.get("harness"):
            cur["harness"] = m["harness"]
        if m.get("sessionId"):
            cur["sessionId"] = m["sessionId"]
        if m.get("model"):
            cur["model"] = m["model"]
        if m.get("cotSource"):
            cur["cotSource"] = m["cotSource"]
        if m.get("createdAt"):
            cur["createdAt"] = m["createdAt"]
        if m.get("stepIndex") is not None:
            cur["stepIndex"] = m["stepIndex"]
        if m.get("needConfig"):
            cur["needConfig"] = True
        st = m.get("status") or "completed"
        if st == "error":
            cur["status"] = "error"
        elif st == "running" and cur["status"] != "error":
            cur["status"] = "running"

        th_raw = m.get("thinkingBlocks")
        if isinstance(th_raw, list) and th_raw:
            for b in th_raw:
                bt = str(b or "").strip()
                if bt and bt not in cur_thinking_seen:
                    cur_thinking_seen.add(bt)
                    cur_thinking_blocks.append(bt[:1600])
        else:
            th = str(m.get("thinking") or "").strip()
            if th and th not in cur_thinking_seen:
                cur_thinking_seen.add(th)
                cur_thinking_blocks.append(th[:1600])

        steps = m.get("steps")
        if isinstance(steps, list) and steps:
            for s in steps:
                if len(cur_steps) < 40:
                    cur_steps.append(s)

        arts = m.get("artifacts")
        if isinstance(arts, list) and arts:
            for a in arts:
                if not isinstance(a, dict) or not a.get("path"):
                    continue
                ak = str(a["path"]).lower()
                if ak not in cur_art_seen and len(cur_artifacts) < 12:
                    cur_art_seen.add(ak)
                    cur_artifacts.append(a)

        txt = str(m.get("text") or "").strip()
        if txt:
            cur_texts.append(txt)

    _flush()
    limit = max(1, int(max_turns or 120))
    return compacted[-limit:]


class BaseHarnessAdapter(abc.ABC):
    id: str = ""
    name: str = ""
    color: str = "#6a4ae8"
    tier: str = "t3"  # t1 | t2 | t3
    tier_label: str = "待接入"
    cot_support: str = "暂不支持"
    exe_candidates: List[str] = []
    archive_note: str = "仅中台归档（该 Harness 暂无原生归档接口）"

    def __init__(self, config: Optional[Dict[str, Any]] = None, icon_data_url: str = ""):
        self.config = config or {}
        self.icon_data_url = icon_data_url

    def find_exe(self) -> str:
        for p in self.exe_candidates:
            expanded = os.path.expandvars(p)
            if expanded and os.path.isfile(expanded):
                return expanded
        return ""

    def is_process_running(self) -> bool:
        exe = self.find_exe()
        if not exe or os.name != "nt":
            return False
        exe_name = os.path.basename(exe).lower()
        try:
            r = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {exe_name}", "/NH"],
                capture_output=True, text=True, timeout=4,
                creationflags=0x08000000,
                errors="replace",
            )
            return exe_name in (r.stdout or "").lower()
        except Exception:
            return False

    def wake_app(self, session_id: Optional[str] = None) -> Dict[str, Any]:
        """Win32 优先前置已有窗口，未启动则自动拉起客户端。"""
        exe = self.find_exe()
        if not exe:
            return {"ok": False, "error": f"未在本机找到 {self.name} 可执行文件"}
        if os.name == "nt":
            focused = self._focus_window_by_exe(exe)
            if focused:
                return {"ok": True, "action": "focused", "message": f"已将 {self.name} 窗口切到前台"}
        try:
            kw: Dict[str, Any] = {"cwd": os.path.dirname(exe) or None}
            if os.name == "nt":
                kw["creationflags"] = 0x00000008 | 0x00000200
            subprocess.Popen([exe], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
            return {"ok": True, "action": "launched", "message": f"正在拉起 {self.name} 客户端"}
        except Exception as e:
            return {"ok": False, "error": f"拉起 {self.name} 失败：{e}"}

    @staticmethod
    def _focus_window_by_exe(exe_path: str) -> bool:
        if os.name != "nt":
            return False
        target_name = os.path.basename(exe_path).lower()
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        matched = []

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _cb(hwnd, _):
            if not user32.IsWindowVisible(hwnd):
                return True
            pid = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if not pid.value:
                return True
            h = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return True
            try:
                buf = ctypes.create_unicode_buffer(512)
                sz = ctypes.c_ulong(512)
                if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
                    if os.path.basename(buf.value).lower() == target_name:
                        matched.append(hwnd)
                        return False
            finally:
                kernel32.CloseHandle(h)
            return True

        try:
            user32.EnumWindows(WNDENUMPROC(_cb), 0)
            if not matched:
                return False
            hwnd = matched[0]
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.SetForegroundWindow(hwnd)
            return True
        except Exception:
            return False

    def launch_cli_login(self) -> Dict[str, Any]:
        """打开该 Harness 官方 CLI 登录终端（仅限需 CLI /login 的适配器覆写）。"""
        return {"ok": False, "error": f"{self.name} 无需单独 CLI 登录"}

    def get_cli_login_status(self) -> Dict[str, Any]:
        """查询该 Harness 进行中的可视化扫码登录状态。"""
        return {"ok": True, "status": "idle"}

    def cancel_cli_login(self) -> Dict[str, Any]:
        """取消该 Harness 进行中的可视化扫码登录流程。"""
        return {"ok": True}

    @abc.abstractmethod
    def probe(self) -> Dict[str, Any]:
        """探测安装状态、运行状态、API 连通态与同步等级。"""

    @abc.abstractmethod
    def list_models_and_modes(self) -> Dict[str, Any]:
        """返回该 Harness 可用模型列表与思考/执行模式列表（注明来源）。"""

    @abc.abstractmethod
    def list_permissions(self) -> Dict[str, Any]:
        """返回该 Harness 专属会话权限选项。"""

    @abc.abstractmethod
    def list_projects(self) -> List[Dict[str, Any]]:
        """导入该 Harness 已有项目/分组/工作区。"""

    @abc.abstractmethod
    def list_sessions(self, project_id: str = "", include_archived: bool = False) -> List[Dict[str, Any]]:
        """列出可续接的历史会话。"""

    @abc.abstractmethod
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
        """新建会话（前端可见）。"""

    @abc.abstractmethod
    def resume_session(
        self,
        session_id: str,
        prompt: str,
        model: str = "",
        mode: str = "",
        permission: str = "",
        title: str = "",
    ) -> Dict[str, Any]:
        """在原会话上下文中续接执行。"""

    @abc.abstractmethod
    def poll_status(self, session_id: str) -> Dict[str, Any]:
        """回读状态、思考链（CoT）、执行步骤、最终结果与产物清单。"""

    @abc.abstractmethod
    def archive_session(self, session_id: str, archived: bool = True) -> Dict[str, Any]:
        """归档 / 取消归档原生会话，如不支持需诚实返回 syncedNative=False。"""

    def to_descriptor(self) -> Dict[str, Any]:
        p = self.probe()
        mm = self.list_models_and_modes()
        pm = self.list_permissions()
        return {
            "id": self.id,
            "name": self.name,
            "color": self.color,
            "icon": self.icon_data_url,
            "tier": self.tier,
            "tierLabel": self.tier_label,
            "cotSupport": self.cot_support,
            "installed": bool(p.get("installed")),
            "online": bool(p.get("online")),
            "apiConnected": bool(p.get("apiConnected")),
            "bridgeConnected": bool(p.get("bridgeConnected")),
            "supportsCliLogin": bool(p.get("supportsCliLogin")),
            "statusText": p.get("statusText") or ("在线" if p.get("online") else "未运行"),
            "statusDetail": p.get("statusDetail") or "",
            "exePath": p.get("exePath") or "",
            "implemented": bool(p.get("implemented", False)),
            "models": mm.get("models") or [],
            "defaultModel": mm.get("defaultModel") or "",
            "modelsSource": mm.get("source") or "",
            "modes": mm.get("modes") or [],
            "defaultMode": mm.get("defaultMode") or "",
            "permissions": pm.get("permissions") or [],
            "defaultPerm": pm.get("defaultPerm") or "",
            "permissionsSource": pm.get("source") or "",
            "archiveNote": self.archive_note,
            "nativeSessions": self.list_sessions(include_archived=False)[:25],
        }
