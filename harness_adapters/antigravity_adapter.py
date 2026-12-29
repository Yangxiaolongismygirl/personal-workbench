# -*- coding: utf-8 -*-
"""
Antigravity（反重力）Tier 1 原生直连适配器

仅使用官方公开/文档化通道：
  - ConversationService Connect HTTP+JSON（CreateConversation / ListConversations / GetConversation / UpdateConversation）
  - ~/.gemini/antigravity/bin/agentapi.bat（send-message --as-user）
  - 只读读取 ~/.gemini/antigravity/conversation_summaries.db 与 brain/<id>/.system_generated/logs/transcript.jsonl

安全边界：
  - 严禁读取其他进程内存/命令行或绕过认证获取 CSRF Token。
  - 仅从环境变量（ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN）或用户主动填写的 harness_hub_config.json 读取连接信息。
"""
import json
import os
import re
import sqlite3
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from .base import BaseHarnessAdapter, compact_turn_messages

LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

ANTIGRAVITY_MODELS = [
    {"id": "Gemini Neon", "label": "Gemini Neon", "alias": "pro"},
    {"id": "Gemini Carbon", "label": "Gemini Carbon", "alias": "pro"},
    {"id": "Gemini Helium", "label": "Gemini Helium (氦)", "alias": "pro"},
    {"id": "Gemini Hydrogen", "label": "Gemini Hydrogen", "alias": "flash"},
    {"id": "Orchestrator (Neon)", "label": "Orchestrator (Neon)", "alias": "pro"},
    {"id": "Orchestrator (Carbon)", "label": "Orchestrator (Carbon)", "alias": "pro"},
    {"id": "Claude Opus 5.5", "label": "Claude Opus 5.5", "alias": "pro"},
    {"id": "Claude Sonnet 5.5", "label": "Claude Sonnet 5.5", "alias": "pro"},
]

ANTIGRAVITY_MODES = ["Low", "Medium", "High", "Extra"]
ANTIGRAVITY_MODE_LABELS = {
    "Low": "Low（低）",
    "Medium": "Medium（中）",
    "High": "High（高）",
    "Extra": "Extra（超高）",
}
ANTIGRAVITY_PERMISSIONS = [
    "Agent 自动决策",
    "安全操作自动 · 高危确认",
    "全部操作需确认",
    "只读规划（Plan）",
]


def _uri_to_win_path(uri: str) -> str:
    if not uri:
        return ""
    u = urllib.parse.unquote(str(uri).strip())
    if u.lower().startswith("file:///"):
        u = u[8:]
        if os.name == "nt":
            u = u.replace("/", "\\")
    return u


def _clean_model_for_api(model: str, mode: str = "") -> str:
    """将 UI 选择的模型 + 档位映射为 ConversationService 可接受的模型 ID/别名。"""
    m = (model or "").strip()
    md = (mode or "").strip()
    if m in ("flash_lite", "flash", "pro"):
        return m
    if m in ("Gemini Helium", "Gemini Neon", "Gemini Carbon", "Gemini Hydrogen"):
        if md in ("Low", "Medium", "High", "Extra"):
            return f"{m} ({md})"
        return f"{m} (Medium)"
    if m:
        return m
    return "pro"


def _alias_for_model(model: str) -> str:
    m = (model or "").lower()
    if "flash_lite" in m:
        return "flash_lite"
    if "hydrogen" in m or m == "flash":
        return "flash"
    return "pro"


class AntigravityAdapter(BaseHarnessAdapter):
    id = "antigravity"
    name = "Antigravity"
    color = "#6a4ae8"
    tier = "t1"
    tier_label = "Tier 1 原生直连"
    cot_support = "transcript.jsonl thinking"
    exe_candidates = [
        r"%LOCALAPPDATA%\Programs\antigravity\Antigravity.exe",
    ]
    archive_note = "通过 UpdateConversation({annotations:{archived:true}}) 与 Antigravity 前端双向同步归档。"

    def _app_data_dir(self) -> str:
        env_dir = os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or ""
        if env_dir and os.path.isdir(env_dir):
            return env_dir
        return os.path.expanduser(r"~\.gemini\antigravity")

    def _agentapi_bat(self) -> str:
        return os.path.join(self._app_data_dir(), "bin", "agentapi.bat")

    def _agentapi_cmd_prefix(self) -> List[str]:
        """优先直调 language_server.exe agentapi，绕过 Windows cmd.exe 对 .bat 多行参数的换行截断。"""
        bat = self._agentapi_bat()
        if os.path.isfile(bat):
            try:
                txt = open(bat, "r", encoding="utf-8", errors="replace").read()
                m = re.search(r'"([^"]+language_server\.exe)"\s+agentapi', txt, re.I)
                if m and os.path.isfile(m.group(1)):
                    return [m.group(1), "agentapi"]
            except Exception:
                pass
        direct_exe = os.path.expandvars(r"%LOCALAPPDATA%\Programs\antigravity\resources\bin\language_server.exe")
        if os.path.isfile(direct_exe):
            return [direct_exe, "agentapi"]
        if os.path.isfile(bat):
            return [bat]
        return []

    def _summaries_db(self) -> str:
        return os.path.join(self._app_data_dir(), "conversation_summaries.db")

    def _bridge_file(self) -> str:
        return os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "hub_antigravity_bridge.json",
        )

    def _bridge_call(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        timeout: float = 12.0,
    ) -> Tuple[bool, int, Any]:
        bf = self._bridge_file()
        if not os.path.isfile(bf):
            return False, 0, {"offline": True, "error": "Sidecar bridge info file not found"}
        try:
            info = json.load(open(bf, "r", encoding="utf-8"))
        except Exception as e:
            return False, 0, {"offline": True, "error": f"读取 Sidecar 桥接文件失败：{e}"}
        base_url = str(info.get("url") or "").rstrip("/")
        btok = str(info.get("token") or "")
        if not base_url or not btok:
            return False, 0, {"offline": True, "error": "Sidecar 桥接信息不完整"}
        data_bytes = None
        headers = {
            "X-Bridge-Token": btok,
            "Accept-Encoding": "identity",
        }
        if payload is not None:
            data_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"{base_url}{path}",
            data=data_bytes,
            headers=headers,
            method=method.upper(),
        )
        try:
            with LOCAL_OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                return True, resp.status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace") if hasattr(e, "read") else ""
            try:
                data = json.loads(raw) if raw.strip() else {"error": f"HTTP {e.code}"}
            except Exception:
                data = {"error": raw[:280] or f"HTTP {e.code}"}
            return False, e.code, data
        except Exception as e:
            return False, 0, {"offline": True, "error": str(e)}

    def _bridge_health(self, timeout: float = 1.5) -> Optional[Dict[str, Any]]:
        ok, code, data = self._bridge_call("GET", "/health", timeout=timeout)
        if ok and code == 200 and isinstance(data, dict) and data.get("ok") and data.get("hasCsrf"):
            return data
        return None

    def _get_conn(self) -> Tuple[str, str, str]:
        """返回 (ls_address, csrf_token, source)。仅使用 env 或用户显式配置。"""
        env_addr = (os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
        env_tok = (os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
        if env_addr and env_tok:
            return env_addr, env_tok, "env"
        cfg_addr = str(self.config.get("lsAddress") or "").strip()
        cfg_tok = str(self.config.get("csrfToken") or "").strip()
        if cfg_addr and cfg_tok:
            return cfg_addr, cfg_tok, "config"
        return "", "", "none"

    def _rpc(self, method: str, payload: Dict[str, Any], timeout: int = 12) -> Tuple[bool, int, Any]:
        # 优先走可选的官方 Sidecar 桥接（随 Antigravity 自动刷新 lsAddress / csrfToken）
        if os.path.isfile(self._bridge_file()):
            bok, bcode, bdata = self._bridge_call(
                "POST",
                "/rpc",
                {"method": method, "payload": payload or {}, "timeoutMs": int(timeout) * 1000},
                timeout=float(timeout) + 2.0,
            )
            if bok and bcode == 200 and isinstance(bdata, dict):
                return bool(bdata.get("ok")), int(bdata.get("status") or 0), bdata.get("data") or {}
            if not (isinstance(bdata, dict) and bdata.get("offline")):
                return False, bcode, bdata

        addr, tok, _ = self._get_conn()
        if not addr or not tok:
            return False, 0, {"error": "Antigravity 本地 API 未绑定（缺少 lsAddress / csrfToken）"}
        url = f"http://{addr}/product.v1.ConversationService/{method}"
        body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": tok,
                "Accept-Encoding": "identity",
            },
            method="POST",
        )
        try:
            with LOCAL_OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                return True, resp.status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace") if hasattr(e, "read") else ""
            try:
                data = json.loads(raw) if raw.strip() else {"error": f"HTTP {e.code}"}
            except Exception:
                data = {"error": raw[:280] or f"HTTP {e.code}"}
            return False, e.code, data
        except Exception as e:
            return False, 0, {"error": str(e)}

    def probe(self) -> Dict[str, Any]:
        exe = self.find_exe()
        running = self.is_process_running()
        addr, tok, src = self._get_conn()
        api_ok = False
        bridge_ok = False
        detail = ""

        health = self._bridge_health(timeout=1.5)
        if health:
            ok, code, data = self._rpc("ListConversations", {"pageSize": 1}, timeout=3)
            if ok:
                api_ok = True
                bridge_ok = True
                src = "sidecar-bridge"
                addr = str(health.get("lsAddress") or addr)
                detail = f"已通过官方 Sidecar 桥接 {addr}（--as-user 真气泡 + 中途切模型）"
            else:
                detail = f"Sidecar 桥接在线但 RPC 失败：{data.get('error') or code}"

        if not bridge_ok and addr and tok:
            ok, code, data = self._rpc("ListConversations", {"pageSize": 1}, timeout=3)
            if ok:
                api_ok = True
                detail = f"已直连 {addr}（来源：{src}）（未启用 Sidecar 桥接，追问按系统消息投递）"
            else:
                detail = f"连接 {addr} 失败：{data.get('error') or code}"
        elif not bridge_ok and not detail:
            detail = "尚未绑定 lsAddress / csrfToken，当前可只读浏览本地会话与思维链"

        if api_ok and bridge_ok:
            st_text = "原生直连在线 · 真气泡"
        elif api_ok:
            st_text = "原生直连在线"
        elif running:
            st_text = "客户端运行中（只读）"
        else:
            st_text = "未运行"

        return {
            "installed": bool(exe),
            "exePath": exe,
            "online": api_ok or running,
            "apiConnected": api_ok,
            "bridgeConnected": bridge_ok,
            "supportsCliLogin": True,
            "connSource": src,
            "lsAddress": addr,
            "statusText": st_text,
            "statusDetail": detail,
            "implemented": True,
        }

    def _build_bridge_modal_state(self) -> Dict[str, Any]:
        p = self.probe()
        _, tok, _ = self._get_conn()
        connected = bool(p.get("apiConnected"))
        masked = ""
        if tok:
            masked = (tok[:4] + "****" + tok[-4:]) if len(tok) > 10 else "***"
        return {
            "ok": True,
            "mode": "bridge_modal",
            "harness": self.id,
            "status": "connected" if connected else "disconnected",
            "connected": connected,
            "bridgeConnected": bool(p.get("bridgeConnected")),
            "running": self.is_process_running(),
            "installed": bool(p.get("installed")),
            "lsAddress": str(p.get("lsAddress") or ""),
            "connSource": str(p.get("connSource") or ""),
            "csrfTokenSet": bool(tok),
            "csrfTokenMasked": masked,
            "statusText": str(p.get("statusText") or ""),
            "statusDetail": str(p.get("statusDetail") or ""),
            "message": str(p.get("statusDetail") or ""),
        }

    def launch_cli_login(self) -> Dict[str, Any]:
        """返回 Antigravity 反重力可视化授权与连接状态弹窗数据（不弹 cmd、不泄露明文 Token）。"""
        return self._build_bridge_modal_state()

    def get_cli_login_status(self) -> Dict[str, Any]:
        return self._build_bridge_modal_state()

    def list_models_and_modes(self) -> Dict[str, Any]:
        models = [m["id"] for m in ANTIGRAVITY_MODELS]
        last_model_hint = ""
        state_file = os.path.join(self._app_data_dir(), "antigravity_state.pbtxt")
        if os.path.isfile(state_file):
            try:
                txt = open(state_file, "r", encoding="utf-8", errors="replace").read(4096)
                m = re.search(r"last_selected_agent_model:\s*(\S+)", txt)
                if m:
                    last_model_hint = m.group(1)
            except Exception:
                pass
        return {
            "models": models,
            "defaultModel": "Gemini Helium",
            "modes": list(ANTIGRAVITY_MODES),
            "modeLabels": dict(ANTIGRAVITY_MODE_LABELS),
            "defaultMode": "Medium",
            "lastModelHint": last_model_hint,
            "source": "antigravity-local",
        }

    def list_permissions(self) -> Dict[str, Any]:
        return {
            "permissions": list(ANTIGRAVITY_PERMISSIONS),
            "defaultPerm": "安全操作自动 · 高危确认",
            "source": "antigravity-local",
        }

    def list_projects(self) -> List[Dict[str, Any]]:
        db = self._summaries_db()
        if not os.path.isfile(db):
            return []
        out: List[Dict[str, Any]] = []
        seen = set()
        conn = None
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
            cur = conn.cursor()
            rows = cur.execute(
                "SELECT DISTINCT project_id, workspace_uris FROM conversation_summaries "
                "WHERE project_id IS NOT NULL AND project_id != '' ORDER BY project_id"
            ).fetchall()
            for pid, uris_raw in rows:
                if not pid or pid in seen:
                    continue
                seen.add(pid)
                paths: List[str] = []
                try:
                    parsed = json.loads(uris_raw) if uris_raw else []
                    if isinstance(parsed, list):
                        paths = [_uri_to_win_path(u) for u in parsed if u]
                except Exception:
                    pass
                primary_path = paths[0] if paths else ""
                name = os.path.basename(primary_path.rstrip("\\/")) if primary_path else f"项目 {pid[:8]}"
                out.append({
                    "antigravityProjectId": str(pid),
                    "name": name or f"项目 {pid[:8]}",
                    "path": primary_path,
                    "paths": paths,
                    "source": "antigravity",
                })
        except Exception:
            pass
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass
        return out

    def list_sessions(self, project_id: str = "", include_archived: bool = False) -> List[Dict[str, Any]]:
        addr, tok, _ = self._get_conn()
        if addr and tok:
            payload: Dict[str, Any] = {"pageSize": 50, "includeArchived": bool(include_archived)}
            if project_id:
                payload["projectId"] = project_id
            ok, _, data = self._rpc("ListConversations", payload, timeout=5)
            if ok and isinstance(data, dict):
                out = []
                for c in data.get("conversations") or []:
                    meta = c.get("metadata") or {}
                    ann = c.get("annotations") or {}
                    st = c.get("state") or {}
                    out.append({
                        "id": str(c.get("id") or ""),
                        "title": str(ann.get("title") or st.get("summary") or c.get("id") or "")[:80],
                        "projectId": str(meta.get("projectId") or ""),
                        "status": str(st.get("runState") or "RUN_STATE_IDLE"),
                        "archived": bool(ann.get("archived")),
                        "updatedAt": str(st.get("updateTime") or meta.get("createTime") or ""),
                        "source": "rpc",
                    })
                return out

        db = self._summaries_db()
        if not os.path.isfile(db):
            return []
        out = []
        conn = None
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
            cur = conn.cursor()
            sql = (
                "SELECT conversation_id, title, preview, status, project_id, step_count, last_modified_time "
                "FROM conversation_summaries "
            )
            params: List[Any] = []
            if project_id:
                sql += "WHERE project_id = ? "
                params.append(project_id)
            sql += "ORDER BY last_modified_time DESC LIMIT 40"
            for cid, title, preview, status, pid, steps, mtime in cur.execute(sql, params):
                out.append({
                    "id": str(cid or ""),
                    "title": str(title or preview or cid or "")[:80],
                    "projectId": str(pid or ""),
                    "status": "RUN_STATE_RUNNING" if "RUNNING" in str(status or "") else "RUN_STATE_IDLE",
                    "archived": False,
                    "stepCount": int(steps or 0),
                    "updatedAt": str(mtime or ""),
                    "source": "sqlite-ro",
                })
        except Exception:
            pass
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass
        return out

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
        addr, tok, _ = self._get_conn()
        if not addr or not tok:
            return {
                "ok": False,
                "needConfig": True,
                "error": "Antigravity 本地服务未绑定：请点击顶栏「主 AI：Antigravity」填入 lsAddress 与 csrfToken（或从 Antigravity 终端启动工作台）。",
            }
        header_parts = []
        if permission:
            header_parts.append(f"中台权限策略：{permission}")
        if team_enabled:
            header_parts.append("子代理团队：已开启（可按需并发调用 subagent）")
        full_prompt = prompt.strip()
        if header_parts:
            full_prompt = f"[{' | '.join(header_parts)}]\n\n{full_prompt}"

        api_model = _clean_model_for_api(model, mode)
        payload: Dict[str, Any] = {
            "title": (title or full_prompt[:36] or "中台新建会话").strip(),
            "model": api_model,
            "tags": list(tags or ["workbench-hub"]),
            "prompt": [{"text": full_prompt}],
        }
        ag_pid = str((project or {}).get("antigravityProjectId") or "").strip()
        if ag_pid:
            payload["projectId"] = ag_pid

        ok, code, data = self._rpc("CreateConversation", payload, timeout=20)
        # 若完整展示名未被服务端接受，自动回退一次到官方层级别名（pro/flash）
        if not ok and code in (400, 404, 422, 500) and api_model not in ("pro", "flash", "flash_lite"):
            fallback_model = _alias_for_model(model)
            payload["model"] = fallback_model
            ok, code, data = self._rpc("CreateConversation", payload, timeout=20)
            if ok:
                api_model = fallback_model

        if not ok:
            return {
                "ok": False,
                "error": f"CreateConversation 失败 (HTTP {code}): {data.get('error') or data}",
            }
        conv = (data or {}).get("conversation") or {}
        cid = str(conv.get("id") or "")
        return {
            "ok": bool(cid),
            "sessionId": cid,
            "modelUsed": api_model,
            "conversation": conv,
            "syncedNative": True,
        }

    def resume_session(
        self,
        session_id: str,
        prompt: str,
        model: str = "",
        mode: str = "",
        permission: str = "",
        title: str = "",
    ) -> Dict[str, Any]:
        # 优先通过可选的官方 Sidecar 桥接器执行 --as-user（前端显示真实用户气泡并支持中途切模型）
        if os.path.isfile(self._bridge_file()):
            payload = {
                "conversationId": session_id,
                "prompt": prompt,
                "model": _clean_model_for_api(model, mode) if model else "",
                "fallbackModel": _alias_for_model(model) if model else "",
            }
            bok, bcode, bdata = self._bridge_call("POST", "/send-message", payload, timeout=50.0)
            if bok and bcode == 200 and isinstance(bdata, dict):
                if bdata.get("ok"):
                    return {
                        "ok": True,
                        "sessionId": session_id,
                        "response": bdata.get("response") or {},
                        "syncedNative": True,
                        "asUser": True,
                        "modelUsed": bdata.get("modelUsed") or "",
                    }
                return {
                    "ok": False,
                    "error": str(bdata.get("error") or "Sidecar send-message --as-user 失败"),
                }
            if not (isinstance(bdata, dict) and bdata.get("offline")):
                return {
                    "ok": False,
                    "error": str((bdata or {}).get("error") or f"Sidecar 桥接请求失败 (HTTP {bcode})"),
                }

        addr, tok, _ = self._get_conn()
        if not addr or not tok:
            return {
                "ok": False,
                "needConfig": True,
                "error": "Antigravity 本地服务未绑定：请点击顶栏「主 AI：Antigravity」配置连接信息后再继续发送。",
            }
        prefix = self._agentapi_cmd_prefix()
        if not prefix:
            return {"ok": False, "error": f"找不到 Antigravity 官方 CLI：{self._agentapi_bat()}"}

        env = dict(os.environ)
        env["ANTIGRAVITY_LS_ADDRESS"] = addr
        env["ANTIGRAVITY_CSRF_TOKEN"] = tok
        if not env.get("ANTIGRAVITY_CONVERSATION_ID"):
            env["ANTIGRAVITY_CONVERSATION_ID"] = session_id

        cmd = list(prefix) + ["send-message"]
        if title:
            cmd.append(f"--title={title[:60]}")
        cmd.extend([session_id, prompt])

        kw: Dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 35,
            "env": env,
        }
        if os.name == "nt":
            kw["creationflags"] = 0x08000000
        try:
            r = subprocess.run(cmd, **kw)
            out_txt = (r.stdout or "").strip()
            err_txt = (r.stderr or "").strip()
            parsed = {}
            if out_txt:
                try:
                    parsed = json.loads(out_txt)
                except Exception:
                    parsed = {"raw": out_txt[:400]}
            if r.returncode != 0 or (isinstance(parsed, dict) and parsed.get("error")):
                return {
                    "ok": False,
                    "error": (parsed.get("error") if isinstance(parsed, dict) else "") or err_txt or out_txt or f"退出码 {r.returncode}",
                }
            return {"ok": True, "sessionId": session_id, "response": parsed, "syncedNative": True}
        except Exception as e:
            return {"ok": False, "error": f"调用 agentapi send-message 失败：{e}"}

    def _read_transcript(self, session_id: str, limit: int = 120) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        brain_dir = os.path.join(self._app_data_dir(), "brain", session_id)
        tr_path = os.path.join(brain_dir, ".system_generated", "logs", "transcript.jsonl")
        tr_full_path = os.path.join(brain_dir, ".system_generated", "logs", "transcript_full.jsonl")
        messages: List[Dict[str, Any]] = []

        if os.path.isfile(tr_path):
            full_map: Dict[int, Dict[str, Any]] = {}
            try:
                need_full = []
                parsed_lines = []
                with open(tr_path, "r", encoding="utf-8", errors="replace") as f:
                    for ln in f:
                        if "USER_INPUT" not in ln and "SYSTEM_MESSAGE" not in ln and "PLANNER_RESPONSE" not in ln:
                            continue
                        ln = ln.strip()
                        if not ln:
                            continue
                        try:
                            o = json.loads(ln)
                        except Exception:
                            continue
                        t = o.get("type") or ""
                        if t not in ("USER_INPUT", "SYSTEM_MESSAGE", "PLANNER_RESPONSE"):
                            continue
                        parsed_lines.append(o)
                        if o.get("truncated_fields"):
                            need_full.append(int(o.get("step_index", -1)))
                if need_full and os.path.isfile(tr_full_path):
                    need_set = set(need_full)
                    with open(tr_full_path, "r", encoding="utf-8", errors="replace") as ff:
                        for ln in ff:
                            if "USER_INPUT" not in ln and "SYSTEM_MESSAGE" not in ln and "PLANNER_RESPONSE" not in ln:
                                continue
                            try:
                                fo = json.loads(ln)
                            except Exception:
                                continue
                            si = int(fo.get("step_index", -1))
                            if si in need_set:
                                full_map[si] = fo
                for o in parsed_lines:
                    si = int(o.get("step_index", -1))
                    if si in full_map:
                        o = full_map[si]
                    t = o.get("type") or ""
                    ts = str(o.get("created_at") or "")
                    if t == "USER_INPUT":
                        content = str(o.get("content") or "").strip()
                        if not content or content.startswith("<CONTEXT_SUMMARY>"):
                            continue
                        content = re.sub(r"<ADDITIONAL_METADATA>[\s\S]*?</ADDITIONAL_METADATA>", "", content).strip()
                        content = re.sub(r"</?USER_REQUEST>", "", content).strip()
                        if not content:
                            continue
                        messages.append({
                            "role": "user",
                            "text": content[:2600],
                            "createdAt": ts,
                            "stepIndex": si,
                        })
                    elif t == "SYSTEM_MESSAGE":
                        raw_sys = str(o.get("content") or "")
                        m_sys = re.search(
                            r"<SYSTEM_MESSAGE>\s*\[Message\][^\n]*?\bsender=system\b[^\n]*?\bcontent=([\s\S]*?)\s*</SYSTEM_MESSAGE>",
                            raw_sys,
                        )
                        if not m_sys:
                            continue
                        msg_txt = m_sys.group(1).strip()
                        if not msg_txt:
                            continue
                        # 过滤内部系统/计划提示，仅把中台 send-message 投递的真实指令还原为用户气泡
                        if msg_txt.startswith(("Plan mode is off", "[plan review", "Task id ")):
                            continue
                        messages.append({
                            "role": "user",
                            "text": msg_txt[:2600],
                            "createdAt": ts,
                            "stepIndex": si,
                        })
                    elif t == "PLANNER_RESPONSE":
                        thinking = str(o.get("thinking") or "").strip()
                        content = str(o.get("content") or "").strip()
                        tcs = o.get("tool_calls") or []
                        steps = []
                        if isinstance(tcs, list):
                            for tc in tcs[:8]:
                                if isinstance(tc, dict):
                                    nm = tc.get("name") or tc.get("tool_name") or "tool"
                                    args = tc.get("args") or tc.get("arguments") or {}
                                    summary = ""
                                    if isinstance(args, dict):
                                        summary = str(args.get("toolSummary") or args.get("Path") or args.get("CommandLine") or "")[:90]
                                    steps.append({"label": f"{nm}" + (f" · {summary}" if summary else ""), "status": "ok"})
                        if not content and not thinking and not steps:
                            continue
                        messages.append({
                            "role": "assistant",
                            "harness": "antigravity",
                            "sessionId": session_id,
                            "model": str(o.get("model") or ""),
                            "thinking": thinking[:4500],
                            "cotSource": "transcript.jsonl thinking" if thinking else "",
                            "steps": steps,
                            "text": content[:5000],
                            "status": "completed",
                            "createdAt": ts,
                            "stepIndex": si,
                        })
            except Exception:
                pass

        artifacts: List[Dict[str, Any]] = []
        if os.path.isdir(brain_dir):
            try:
                for fn in sorted(os.listdir(brain_dir)):
                    if fn.startswith(".") or fn in ("scratch",):
                        continue
                    fp = os.path.join(brain_dir, fn)
                    if not os.path.isfile(fp):
                        continue
                    ext = os.path.splitext(fn)[1].lower()
                    if ext in (".md", ".html", ".json", ".txt", ".py", ".js", ".png", ".jpg"):
                        artifacts.append({
                            "name": fn,
                            "path": fp,
                            "kind": ext.lstrip(".") or "file",
                            "size": os.path.getsize(fp),
                        })
            except Exception:
                pass

        return compact_turn_messages(messages, max_turns=limit), artifacts[:20]

    def poll_status(self, session_id: str) -> Dict[str, Any]:
        sid = str(session_id or "").strip()
        if not sid:
            return {"ok": False, "error": "缺少 sessionId"}
        run_state = "RUN_STATE_IDLE"
        archived = False
        summary = ""
        updated_at = ""
        source = "transcript-local"

        addr, tok, _ = self._get_conn()
        if addr and tok:
            ok, _, data = self._rpc("GetConversation", {"conversationId": sid}, timeout=5)
            if ok and isinstance(data, dict):
                st = data.get("state") or {}
                ann = data.get("annotations") or {}
                run_state = str(st.get("runState") or "RUN_STATE_IDLE")
                archived = bool(ann.get("archived"))
                summary = str(ann.get("title") or st.get("summary") or "")
                updated_at = str(st.get("updateTime") or "")
                source = "rpc+transcript"

        messages, artifacts = self._read_transcript(sid, limit=120)
        return {
            "ok": True,
            "sessionId": sid,
            "runState": run_state,
            "archived": archived,
            "summary": summary,
            "updatedAt": updated_at,
            "messages": messages,
            "artifacts": artifacts,
            "cotSource": "transcript.jsonl thinking",
            "source": source,
        }

    def archive_session(self, session_id: str, archived: bool = True) -> Dict[str, Any]:
        sid = str(session_id or "").strip()
        if not sid:
            return {"ok": False, "syncedNative": False, "error": "缺少 sessionId"}
        addr, tok, _ = self._get_conn()
        if not addr or not tok:
            return {
                "ok": True,
                "syncedNative": False,
                "archived": bool(archived),
                "message": "仅中台归档（Antigravity 本地 API 未绑定，客户端侧未同步）",
            }
        ok, code, data = self._rpc(
            "UpdateConversation",
            {"conversationId": sid, "annotations": {"archived": bool(archived)}},
            timeout=8,
        )
        if not ok:
            return {
                "ok": False,
                "syncedNative": False,
                "archived": bool(archived),
                "message": f"客户端归档同步失败 (HTTP {code}): {data.get('error') or data}",
            }
        return {
            "ok": True,
            "syncedNative": True,
            "archived": bool(archived),
            "message": "已双向同步归档至 Antigravity 前端" if archived else "已在 Antigravity 前端取消归档",
        }
