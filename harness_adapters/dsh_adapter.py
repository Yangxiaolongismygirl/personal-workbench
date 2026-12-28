# -*- coding: utf-8 -*-
r"""
DSH（DeepSeek Harness）适配器（阶段 3 · Tier 1 共享会话）

使用官方 CLI：`dsh.cmd`（按环境变量 `DSH_INSTALL_DIR` 与常见安装目录自动探测）
  - 动态读取 `~/.dsh/profiles/desktop/cordis.patch.yml` 中的模型列表（绝不读取 API Key/Token）。
  - 批量解压 `~/.dsh/sessions/*/*/session.v4.jsonl.zstd`（通过 Node zlib.zstdDecompressSync），
    完整回读用户消息、assistant `reasoning` 思维链与工具调用步骤。
  - 双向归档：读写 `~/.dsh/storages/workspace.json` 的 `global.archivedSessionIds`（首次自动 `.bak`）。
  - 异步执行 `dsh --profile headless --json --permission-mode <preset> --approval-policy <policy> [--session-id <id>] <prompt>`。
"""
import datetime
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Dict, List, Optional, Tuple

from .base import BaseHarnessAdapter, compact_turn_messages

LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_RUNS_LOCK = threading.Lock()
_WS_LOCK = threading.Lock()
_ACTIVE_RUNS: Dict[str, Dict[str, Any]] = {}
_META_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}

DSH_ACCOUNT_MODELS = ("deepseek-v4-pro", "deepseek-flash")
DSH_PERMISSIONS = [
    "workspace-write（工作区读写）",
    "read-only（只读）",
    "danger-full-access（完全访问）",
]
DSH_MODES = [
    "ask（高危需确认）",
    "never（自动放行）",
]


def _extract_id(label: str) -> str:
    m = re.match(r"^([a-zA-Z0-9._-]+)", str(label or "").strip())
    return m.group(1) if m else str(label or "").strip()


class DSHAdapter(BaseHarnessAdapter):
    id = "dsh"
    name = "DSH"
    color = "#0d918b"
    tier = "t1"
    tier_label = "Tier 1 共享会话"
    cot_support = "session.v4.jsonl.zstd reasoning"
    exe_candidates = [
        r"%DSH_INSTALL_DIR%\DeepSeek Harness.exe",
        r"%LOCALAPPDATA%\Programs\DeepSeek Harness\DeepSeek Harness.exe",
        r"C:\Program Files\DeepSeek Harness\DeepSeek Harness.exe",
    ]
    archive_note = "通过 ~/.dsh/storages/workspace.json 的 archivedSessionIds 与 DSH 客户端双向同步归档。"

    def _dsh_install_dirs(self) -> List[str]:
        dirs: List[str] = []
        env_d = (os.environ.get("DSH_INSTALL_DIR") or "").strip()
        if env_d:
            dirs.append(env_d)
        for cand in (
            r"%LOCALAPPDATA%\Programs\DeepSeek Harness",
            r"C:\Program Files\DeepSeek Harness",
            r"C:\Program Files (x86)\DeepSeek Harness",
        ):
            exp = os.path.expandvars(cand)
            if exp not in dirs:
                dirs.append(exp)
        exe_found = self.find_exe()
        if exe_found:
            parent = os.path.dirname(exe_found)
            if parent and parent not in dirs:
                dirs.insert(0, parent)
        return dirs

    def _dsh_cmd(self) -> str:
        for base in self._dsh_install_dirs():
            c = os.path.join(base, "resources", "runtime", "cli", "bin", "dsh.cmd")
            if os.path.isfile(c):
                return c
        return ""

    def _dsh_electron_cli(self) -> Tuple[str, str]:
        for base in self._dsh_install_dirs():
            exe = os.path.join(base, "DeepSeek Harness.exe")
            cli_js = os.path.join(base, "resources", "app.asar", "dsh", "node_modules", "@deepseek-ai", "dsh-desktop-host", "lib", "cli.js")
            if os.path.isfile(exe):
                return exe, cli_js
        return "", ""

    def _resolve_session_cwd(self, session_id: str) -> str:
        sid = str(session_id or "").strip()
        if not sid:
            return ""
        for mtime, fsid, fp in self._iter_session_files():
            if fsid == sid:
                meta = self._batch_read_meta([(mtime, fsid, fp)]).get(fsid) or {}
                cwd = str(meta.get("cwd") or "").strip()
                if cwd and os.path.isdir(cwd):
                    return cwd
                break
        return ""

    def _extract_llm_pi_ai_block(self) -> Tuple[str, List[str]]:
        """从 desktop/cordis.patch.yml 仅提取 llm-pi-ai 配置段（过滤 UI 插件与桌面依赖），绝不读取密钥。"""
        cp = os.path.join(self._dsh_home(), "profiles", "desktop", "cordis.patch.yml")
        if not os.path.isfile(cp):
            return "", []
        try:
            lines = open(cp, "r", encoding="utf-8", errors="replace").read().splitlines()
        except Exception:
            return "", []
        start = -1
        for i, ln in enumerate(lines):
            if re.match(r"^- id:\s*llm-pi-ai\s*$", ln):
                start = i
                break
        if start < 0:
            return "", []
        block: List[str] = [lines[start]]
        for ln in lines[start + 1 :]:
            if re.match(r"^- id:\s*", ln):
                break
            block.append(ln)
        block_txt = "\n".join(block).rstrip()
        pi_models = [
            m for m in re.findall(r"^\s*-\s*id:\s*([a-zA-Z0-9._-]+)\s*$", "\n".join(block[1:]), re.M)
            if m != "llm-pi-ai"
        ]
        return block_txt, pi_models

    def _extract_custom_provider_meta(self, block_txt: str) -> Tuple[str, str]:
        """从 llm-pi-ai 配置段动态提取自定义 provider 名称与 apiKeyEnv 环境变量名（不读取密钥值）。"""
        prov = ""
        key_env = ""
        if not block_txt:
            return prov, key_env
        m_prov = re.search(r"providers:\s*\n\s+([a-zA-Z0-9._-]+):\s*$", block_txt, re.M)
        if m_prov:
            prov = m_prov.group(1).strip()
        m_env = re.search(r"apiKeyEnv:\s*([A-Za-z0-9_]+)", block_txt)
        if m_env:
            key_env = m_env.group(1).strip()
        return prov, key_env

    def _read_our_free_model_forward(self, probe_http: bool = False) -> Dict[str, Any]:
        """仅读取 Our Free Model 本地转发非敏感状态（enabled/host/port 与公开模型 ID），绝不读取其内部密钥。"""
        ofm_dir = os.path.join(self._dsh_home(), "our-free-model")
        sp = os.path.join(ofm_dir, "settings.json")
        cp = os.path.join(ofm_dir, "catalog.json")
        enabled = False
        host = "127.0.0.1"
        port = 18899
        models: List[str] = []
        if os.path.isfile(sp):
            try:
                raw_s = json.load(open(sp, "r", encoding="utf-8-sig"))
                fwd = raw_s.get("forward") if isinstance(raw_s, dict) else {}
                if isinstance(fwd, dict):
                    enabled = bool(fwd.get("enabled"))
                    host = str(fwd.get("host") or "127.0.0.1").strip() or "127.0.0.1"
                    port = int(fwd.get("port") or 18899)
            except Exception:
                pass
        if os.path.isfile(cp):
            try:
                raw_c = json.load(open(cp, "r", encoding="utf-8-sig"))
                entries = raw_c.get("entries") if isinstance(raw_c, dict) else []
                for it in entries or []:
                    mid = str(it.get("id") if isinstance(it, dict) else it or "").strip()
                    if mid and mid not in models:
                        models.append(mid)
            except Exception:
                pass
        base_url = f"http://{host}:{port}/v1" if port > 0 else ""
        ofm_key = str((self.config or {}).get("ourFreeModelApiKey") or "").strip()
        reachable = False
        if probe_http and enabled and base_url and ofm_key:
            try:
                req = urllib.request.Request(
                    f"{base_url}/models",
                    headers={"Authorization": f"Bearer {ofm_key}", "Accept-Encoding": "identity"},
                    method="GET",
                )
                with LOCAL_OPENER.open(req, timeout=1.5) as resp:
                    if 200 <= resp.status < 300:
                        reachable = True
                        data = json.loads(resp.read().decode("utf-8", "replace"))
                        live_ids = [
                            str(m.get("id") or "").strip()
                            for m in (data.get("data") or [])
                            if isinstance(m, dict) and m.get("id")
                        ]
                        if live_ids:
                            models = live_ids
            except Exception:
                reachable = False
        return {
            "enabled": enabled,
            "host": host,
            "port": port,
            "baseUrl": base_url,
            "models": models,
            "modelCount": len(models),
            "keySet": bool(ofm_key),
            "reachable": reachable,
        }

    def _build_headless_model_patch(self, model_id: str) -> str:
        raw_m = str(model_id or "").strip()
        clean_m = _extract_id(raw_m)
        ofm = self._read_our_free_model_forward(probe_http=False)
        pi_block, pi_models = self._extract_llm_pi_ai_block()
        prov_name, _ = self._extract_custom_provider_meta(pi_block)
        ds_key = str((self.config or {}).get("deepseekApiKey") or "").strip()
        custom_key = str((self.config or {}).get("customApiKey") or "").strip()
        parts: List[str] = []

        def _append_account_patch(target_model: str):
            parts.append(
                "- id: authorization\n"
                "  name: \"@deepseek-ai/dsh-authorization\"\n"
                "  disabled: false\n"
                "- id: deepseek-account\n"
                "  name: \"@deepseek-ai/dsh-deepseek-account\"\n"
                "  disabled: false\n"
                "- id: credentials\n"
                "  name: \"@deepseek-ai/dsh-credentials-local\"\n"
                "  disabled: false\n"
                "- id: agent-default-model\n"
                "  name: \"@deepseek-ai/dsh-agent-default-model\"\n"
                "  config:\n"
                "    provider: deepseek-account\n"
                f"    model: {target_model}"
            )

        is_ofm = ("Our Free Model" in raw_m) or (
            ofm["enabled"] and ofm["baseUrl"] and ofm["keySet"] and clean_m in ofm["models"]
            and "官方账号" not in raw_m and "外接" not in raw_m
        )
        is_account = (
            "官方账号" in raw_m
            or (clean_m in DSH_ACCOUNT_MODELS and "外接" not in raw_m and (not prov_name or prov_name.lower() not in raw_m.lower()))
        )
        if is_ofm and ofm["enabled"] and ofm["baseUrl"] and ofm["keySet"] and clean_m in ofm["models"]:
            parts.append(
                "- id: agent-default-model\n"
                "  name: \"@deepseek-ai/dsh-agent-default-model\"\n"
                "  config:\n"
                "    provider: our-free-model-local\n"
                f"    model: {clean_m}"
            )
            parts.append(
                "- id: llm-pi-ai\n"
                "  name: \"@deepseek-ai/dsh-llm-pi-ai\"\n"
                "  config:\n"
                "    providers:\n"
                "      our-free-model-local:\n"
                "        apiKeyEnv: OUR_FREE_MODEL_API_KEY\n"
                "        api: openai-completions\n"
                f"        baseURL: {ofm['baseUrl']}\n"
                "        models:\n"
                f"          - id: {clean_m}\n"
                f"            name: {clean_m}"
            )
        elif is_account:
            _append_account_patch(clean_m if clean_m in DSH_ACCOUNT_MODELS else DSH_ACCOUNT_MODELS[0])
        elif pi_block and pi_models and prov_name and clean_m in pi_models:
            parts.append(
                "- id: agent-default-model\n"
                "  name: \"@deepseek-ai/dsh-agent-default-model\"\n"
                "  config:\n"
                f"    provider: {prov_name}\n"
                f"    model: {clean_m}"
            )
            parts.append(pi_block)
        elif clean_m in ("deepseek-chat", "deepseek-reasoner") and ds_key:
            parts.append(
                "- id: agent-default-model\n"
                "  name: \"@deepseek-ai/dsh-agent-default-model\"\n"
                "  config:\n"
                "    provider: deepseek-official\n"
                f"    model: {clean_m}"
            )
        elif not custom_key and not raw_m:
            _append_account_patch(DSH_ACCOUNT_MODELS[0])
        elif pi_block and pi_models and prov_name:
            fallback_m = pi_models[0]
            parts.append(
                "- id: agent-default-model\n"
                "  name: \"@deepseek-ai/dsh-agent-default-model\"\n"
                "  config:\n"
                f"    provider: {prov_name}\n"
                f"    model: {fallback_m}"
            )
            parts.append(pi_block)
        else:
            _append_account_patch(DSH_ACCOUNT_MODELS[0])
        patch_path = os.path.join(tempfile.gettempdir(), f"wb_dsh_patch_{uuid.uuid4().hex[:8]}.yml")
        try:
            with open(patch_path, "w", encoding="utf-8") as f:
                f.write("\n".join(parts) + "\n")
            return patch_path
        except Exception:
            return ""

    def _dsh_home(self) -> str:
        return os.path.expanduser(r"~\.dsh")

    def _workspace_json(self) -> str:
        return os.path.join(self._dsh_home(), "storages", "workspace.json")

    def _sessions_root(self) -> str:
        return os.path.join(self._dsh_home(), "sessions")

    def _read_workspace(self) -> Dict[str, Any]:
        p = self._workspace_json()
        if not os.path.isfile(p):
            return {}
        try:
            return json.load(open(p, "r", encoding="utf-8-sig"))
        except Exception:
            return {}

    def probe(self) -> Dict[str, Any]:
        exe = self.find_exe()
        running = self.is_process_running()
        cmd = self._dsh_cmd()
        ws_ok = os.path.isfile(self._workspace_json())
        ofm = self._read_our_free_model_forward(probe_http=False)
        if cmd and running:
            st = "共享会话就绪 · 客户端在线"
        elif cmd:
            st = "CLI 共享会话就绪"
        elif running:
            st = "客户端在线"
        else:
            st = "未安装"
        detail = f"CLI: dsh.cmd ({'就绪' if cmd else '未找到'}) · workspace.json: {'正常' if ws_ok else '未找到'} · 官方账号额度已接入"
        if ofm["enabled"] and ofm["keySet"]:
            detail += " · 本地转发已就绪"
        return {
            "installed": bool(exe or cmd),
            "exePath": exe,
            "online": bool(cmd or running),
            "apiConnected": bool(cmd),
            "statusText": st,
            "statusDetail": detail,
            "ourFreeModel": ofm,
            "implemented": True,
        }

    def list_models_and_modes(self) -> Dict[str, Any]:
        models: List[str] = []
        seen = set()
        # 1. 置顶 DSH 官方账号额度模型（直连桌面端登录态，无需外接 API Key）
        for acct_m in DSH_ACCOUNT_MODELS:
            lbl = f"{acct_m} (DSH官方账号额度)"
            models.append(lbl)
            seen.add(lbl)

        # 2. 保留 cordis.patch.yml 中的自定义 provider 模型（同名时明确标注来源）
        pi_block, pi_models = self._extract_llm_pi_ai_block()
        prov_name, _ = self._extract_custom_provider_meta(pi_block)
        desktop_default = ""
        cp = os.path.join(self._dsh_home(), "profiles", "desktop", "cordis.patch.yml")
        if os.path.isfile(cp):
            try:
                txt = open(cp, "r", encoding="utf-8", errors="replace").read()
                dm = re.search(r"id:\s*agent-default-model[\s\S]{0,220}?model:\s*([a-zA-Z0-9._-]+)", txt)
                if dm:
                    cand = dm.group(1).strip()
                    if not pi_models or cand in pi_models:
                        desktop_default = cand
            except Exception:
                pass
        ordered_pi: List[str] = []
        if desktop_default:
            ordered_pi.append(desktop_default)
        for mid in pi_models:
            if mid and mid not in ordered_pi:
                ordered_pi.append(mid)
        ext_tag = f"外接 {prov_name}" if prov_name else "外接自定义"
        for mid in ordered_pi:
            lbl = f"{mid} ({ext_tag})" if mid in DSH_ACCOUNT_MODELS else mid
            if lbl not in seen:
                seen.add(lbl)
                models.append(lbl)

        # 3. Our Free Model 本地转发模型
        ofm = self._read_our_free_model_forward(probe_http=False)
        if ofm["enabled"] and ofm["models"]:
            suffix = "Our Free Model · 本地转发" if ofm["keySet"] else "Our Free Model · 需填转发 Key"
            for mid in ofm["models"]:
                lbl = f"{mid} ({suffix})"
                if mid and lbl not in seen:
                    seen.add(lbl)
                    models.append(lbl)

        # 4. 可选 DeepSeek 官方 API Key 兜底
        ds_key = str((self.config or {}).get("deepseekApiKey") or "").strip()
        if ds_key:
            for mid in ("deepseek-chat", "deepseek-reasoner"):
                if mid not in seen:
                    seen.add(mid)
                    models.append(mid)

        default_model = f"{DSH_ACCOUNT_MODELS[0]} (DSH官方账号额度)"
        return {
            "models": models,
            "defaultModel": default_model,
            "modes": list(DSH_MODES),
            "defaultMode": DSH_MODES[0],
            "source": "deepseek-account + cordis.patch.yml" if pi_models else "deepseek-account",
        }

    def list_permissions(self) -> Dict[str, Any]:
        return {
            "permissions": list(DSH_PERMISSIONS),
            "defaultPerm": DSH_PERMISSIONS[0],
            "source": "dsh-cli",
        }

    def list_projects(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen = set()
        ws = self._read_workspace()
        tables = ws.get("tables") or {}
        envs = tables.get("environments") or {}
        for wid, wobj in (tables.get("workspaces") or {}).items():
            if not isinstance(wobj, dict):
                continue
            eid = wobj.get("defaultEnvironmentId") or ""
            env_obj = envs.get(eid) or {}
            path = ""
            for res in env_obj.get("resources") or []:
                if isinstance(res, dict) and res.get("kind") == "dir" and res.get("path"):
                    path = str(res["path"])
                    break
            if path and path.lower().rstrip("\\/") in seen:
                continue
            if path:
                seen.add(path.lower().rstrip("\\/"))
            out.append({
                "name": str(wobj.get("title") or os.path.basename(path.rstrip("\\/")) or wid[:8]),
                "path": path,
                "dshWorkspaceId": str(wid),
                "source": "dsh",
            })
        return out

    def _iter_session_files(self) -> List[Tuple[float, str, str]]:
        """返回 [(mtime, session_id, zstd_path), ...] 按时间倒序。"""
        sroot = self._sessions_root()
        if not os.path.isdir(sroot):
            return []
        found = []
        for ws_dir in os.listdir(sroot):
            wp = os.path.join(sroot, ws_dir)
            if not os.path.isdir(wp):
                continue
            for sid in os.listdir(wp):
                fp = os.path.join(wp, sid, "session.v4.jsonl.zstd")
                if os.path.isfile(fp):
                    try:
                        found.append((os.path.getmtime(fp), sid, fp))
                    except OSError:
                        pass
        found.sort(key=lambda x: x[0], reverse=True)
        return found

    def _batch_read_meta(self, items: List[Tuple[float, str, str]]) -> Dict[str, Dict[str, Any]]:
        need = []
        result: Dict[str, Dict[str, Any]] = {}
        for mtime, sid, fp in items:
            cached = _META_CACHE.get(fp)
            if cached and abs(cached[0] - mtime) < 0.01:
                result[sid] = cached[1]
            else:
                need.append((mtime, sid, fp))
        if not need:
            return result

        paths = [fp for _, _, fp in need]
        js = (
            "const fs=require('fs'),zlib=require('zlib');"
            "const paths=" + json.dumps(paths) + ";"
            "const out={};"
            "for(const p of paths){try{"
            "const buf=zlib.zstdDecompressSync(fs.readFileSync(p));"
            "const ls=buf.toString('utf8').split(/\\r?\\n/).filter(Boolean);"
            "let title='',cwd='',id='';"
            "for(const l of ls){const o=JSON.parse(l);"
            "if(o.type==='session'){id=o.id||'';cwd=o.cwd||'';}"
            "else if(o.type==='session/title'&&o.data&&o.data.title){title=String(o.data.title);}"
            "else if(!title&&o.type==='user/message'&&o.data&&(!o.data.source||o.data.source.kind!=='user-approval')){"
            "const c=o.data.content;if(Array.isArray(c)){const t=c.find(x=>x&&x.text);if(t&&t.text)title=String(t.text).slice(0,60);}}}"
            "out[p]={id,cwd,title};"
            "}catch(e){out[p]={id:'',cwd:'',title:''};}}"
            "console.log(JSON.stringify(out));"
        )
        kw: Dict[str, Any] = {"capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace", "timeout": 12}
        if os.name == "nt":
            kw["creationflags"] = 0x08000000
        try:
            r = subprocess.run(["node", "-e", js], **kw)
            if r.returncode == 0 and (r.stdout or "").strip():
                parsed = json.loads(r.stdout.strip())
                for mtime, sid, fp in need:
                    meta = parsed.get(fp) or {}
                    _META_CACHE[fp] = (mtime, meta)
                    result[sid] = meta
        except Exception:
            pass
        return result

    def list_sessions(self, project_id: str = "", include_archived: bool = False) -> List[Dict[str, Any]]:
        ws = self._read_workspace()
        archived_set = set(((ws.get("global") or {}).get("archivedSessionIds")) or [])
        items = self._iter_session_files()[:30]
        metas = self._batch_read_meta(items)
        out = []
        for mtime, sid, _ in items:
            is_arch = sid in archived_set
            if is_arch and not include_archived:
                continue
            meta = metas.get(sid) or {}
            title = str(meta.get("title") or sid[:16]).replace("\n", " ").strip()[:80]
            out.append({
                "id": sid,
                "title": title,
                "cwd": str(meta.get("cwd") or ""),
                "status": "RUN_STATE_IDLE",
                "archived": is_arch,
                "updatedAt": time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime)),
                "source": "dsh-zstd",
            })
        return out

    def _read_session_messages(self, fp: str) -> List[Dict[str, Any]]:
        js = (
            "const fs=require('fs'),zlib=require('zlib');"
            "const buf=zlib.zstdDecompressSync(fs.readFileSync(" + json.dumps(fp) + "));"
            "const ls=buf.toString('utf8').split(/\\r?\\n/).filter(Boolean);"
            "const msgs=[];let model='';"
            "for(const l of ls){try{const o=JSON.parse(l);"
            "if(o.type==='request/context'&&o.data&&o.data.model){model=String(o.data.model);}"
            "else if(o.type==='user/message'&&o.data){"
            "if(o.data.source&&o.data.source.kind==='user-approval')continue;"
            "const c=o.data.content||[];const txt=Array.isArray(c)?c.filter(x=>x&&x.text).map(x=>x.text).join('\\n'):String(c);"
            "if(txt.trim())msgs.push({role:'user',text:txt.slice(0,2600),createdAt:o.time?new Date(o.time).toISOString():''});}"
            "else if(o.type==='assistant/message'&&o.data&&o.data.message){"
            "const c=o.data.message.content||[];let th=[],tx=[],st=[];"
            "for(const b of c){if(!b)continue;if(b.type==='reasoning'&&b.text)th.push(b.text);else if(b.type==='text'&&b.text)tx.push(b.text);else if(b.type==='tool-call'||b.type==='tool_use')st.push({label:String(b.name||'tool'),status:'ok'});}"
            "if(th.length||tx.length||st.length)msgs.push({role:'assistant',harness:'dsh',model,thinking:th.join('\\n').slice(0,4500),cotSource:th.length?'session.v4.jsonl.zstd reasoning':'',steps:st.slice(0,8),text:tx.join('\\n').slice(0,5000),status:'completed',createdAt:o.time?new Date(o.time).toISOString():''});}"
            "else if(o.type==='tool/call'&&o.data){"
            "const last=msgs[msgs.length-1];if(last&&last.role==='assistant'){last.steps=last.steps||[];if(last.steps.length<8)last.steps.push({label:String(o.data.name||o.data.toolName||'tool'),status:'ok'});}}"
            "}catch{}}"
            "console.log(JSON.stringify(msgs.slice(-40)));"
        )
        kw: Dict[str, Any] = {"capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace", "timeout": 12}
        if os.name == "nt":
            kw["creationflags"] = 0x08000000
        try:
            r = subprocess.run(["node", "-e", js], **kw)
            if r.returncode == 0 and (r.stdout or "").strip():
                return json.loads(r.stdout.strip())
        except Exception:
            pass
        return []

    def _register_session_in_workspace(
        self,
        session_id: str,
        project_name: str = "",
        cwd: str = "",
        dsh_workspace_id: str = "",
    ) -> str:
        """将 DSH headless 会话注册到 ~/.dsh/storages/workspace.json 的对应工作区（分组）。"""
        sid = str(session_id or "").strip()
        if not sid or not sid.startswith("session-"):
            return ""
        ws_path = self._workspace_json()
        if not os.path.isfile(ws_path):
            return ""
        with _WS_LOCK:
            try:
                bak = ws_path + ".hub.bak"
                if not os.path.exists(bak):
                    shutil.copy2(ws_path, bak)
                ws = json.load(open(ws_path, "r", encoding="utf-8-sig"))
                gl = ws.setdefault("global", {})
                tables = ws.setdefault("tables", {})
                workspaces = tables.setdefault("workspaces", {})
                environments = tables.setdefault("environments", {})
                ws_ids = list(gl.get("workspaceIds") or [])

                norm_cwd = os.path.normpath(cwd).rstrip("\\/").lower() if cwd else ""
                clean_name = str(project_name or "").strip()
                now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

                target_wid = ""
                # 1. 显式 dshWorkspaceId
                if dsh_workspace_id and dsh_workspace_id in workspaces:
                    target_wid = dsh_workspace_id
                # 2. 按 environment 目录路径匹配
                if not target_wid and norm_cwd:
                    for wid, wobj in workspaces.items():
                        if not isinstance(wobj, dict):
                            continue
                        eid = wobj.get("defaultEnvironmentId") or ""
                        env_obj = environments.get(eid) or {}
                        for res in env_obj.get("resources") or []:
                            if isinstance(res, dict) and res.get("kind") == "dir" and res.get("path"):
                                r_norm = os.path.normpath(str(res["path"])).rstrip("\\/").lower()
                                if r_norm == norm_cwd:
                                    target_wid = wid
                                    break
                        if target_wid:
                            break
                # 3. 按分组名称匹配
                if not target_wid and clean_name:
                    low_name = clean_name.lower()
                    for wid, wobj in workspaces.items():
                        if isinstance(wobj, dict) and str(wobj.get("title") or "").strip().lower() == low_name:
                            target_wid = wid
                            break
                # 4. 自动新建对应分组与环境
                if not target_wid and (clean_name or cwd):
                    eid = str(uuid.uuid4())
                    target_wid = str(uuid.uuid4())
                    res_list = [{"kind": "dir", "path": os.path.normpath(cwd)}] if cwd else []
                    environments[eid] = {
                        "resources": res_list,
                        "createdAt": now_iso,
                        "updatedAt": now_iso,
                    }
                    ws_title = clean_name or os.path.basename(os.path.normpath(cwd)) or "工作台分组"
                    workspaces[target_wid] = {
                        "title": ws_title,
                        "defaultEnvironmentId": eid,
                        "sessionIds": [],
                        "createdAt": now_iso,
                        "updatedAt": now_iso,
                    }
                    if target_wid not in ws_ids:
                        ws_ids.append(target_wid)
                    gl["workspaceIds"] = ws_ids
                # 5. 无分组信息时兜底默认工作区
                if not target_wid:
                    def_wid = str(gl.get("defaultWorkspaceId") or "")
                    if def_wid and def_wid in workspaces:
                        target_wid = def_wid
                if not target_wid or target_wid not in workspaces:
                    return ""

                if target_wid not in ws_ids:
                    ws_ids.append(target_wid)
                    gl["workspaceIds"] = ws_ids
                w_entry = workspaces[target_wid]
                sess_list = list(w_entry.get("sessionIds") or [])
                if sid not in sess_list:
                    sess_list.append(sid)
                    w_entry["sessionIds"] = sess_list
                w_entry["updatedAt"] = now_iso

                tmp = ws_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(ws, f, ensure_ascii=False, indent=2)
                os.replace(tmp, ws_path)
                return target_wid
            except Exception:
                return ""

    def _run_headless_async(
        self,
        run_key: str,
        prompt: str,
        cwd: str,
        model: str,
        mode: str,
        permission: str,
        resume_sid: str = "",
        extra_dirs: Optional[List[str]] = None,
        project_name: str = "",
        dsh_workspace_id: str = "",
    ) -> Dict[str, Any]:
        exe, cli_js = self._dsh_electron_cli()
        dsh_cmd = self._dsh_cmd()
        if not exe and not dsh_cmd:
            return {"ok": False, "error": "未找到 DeepSeek Harness 运行时（dsh.cmd / DeepSeek Harness.exe）"}

        work_cwd = str(cwd or "").strip()
        if not work_cwd or not os.path.isdir(work_cwd):
            if resume_sid:
                work_cwd = self._resolve_session_cwd(resume_sid)
        if not work_cwd or not os.path.isdir(work_cwd):
            work_cwd = os.path.expanduser(r"~\Documents\deepseek-harness\default-workspace")
            if not os.path.isdir(work_cwd):
                work_cwd = os.getcwd()

        perm = _extract_id(permission)
        if perm not in ("workspace-write", "read-only", "danger-full-access"):
            perm = "workspace-write"
        policy = _extract_id(mode)
        if policy not in ("ask", "never"):
            policy = "ask"

        if exe:
            args = [exe, "--expose-internals", cli_js, "--profile", "headless"]
        else:
            args = ["cmd", "/c", dsh_cmd, "--profile", "headless"]

        patch_path = self._build_headless_model_patch(model)
        if patch_path:
            args.extend(["--patch", patch_path])

        args.extend(["--json", "--permission-mode", perm, "--approval-policy", policy])
        added_dirs = set()
        for d in list(extra_dirs or []):
            ds = str(d or "").strip()
            if not ds or not os.path.isdir(ds):
                continue
            norm_d = os.path.normpath(os.path.abspath(ds))
            key_d = norm_d.lower()
            if key_d not in added_dirs:
                added_dirs.add(key_d)
                args.extend(["--add-dir", norm_d])
        if resume_sid and resume_sid.startswith("session-"):
            args.extend(["--session-id", resume_sid])
        args.append("-")

        # 仅向无头 CLI 子进程注入用户在「主 AI 与连接配置」中显式保存的凭据
        env = dict(os.environ)
        env["ELECTRON_RUN_AS_NODE"] = "1"
        custom_key = str((self.config or {}).get("customApiKey") or "").strip()
        ds_key = str((self.config or {}).get("deepseekApiKey") or "").strip()
        if custom_key:
            pi_blk_env, _ = self._extract_llm_pi_ai_block()
            _, api_key_env = self._extract_custom_provider_meta(pi_blk_env)
            if api_key_env:
                env[api_key_env] = custom_key
        if ds_key:
            env["DEEPSEEK_API_KEY"] = ds_key

        baseline_count = 0
        if resume_sid:
            for _, fsid, fp in self._iter_session_files():
                if fsid == resume_sid:
                    baseline_count = len(self._read_session_messages(fp))
                    break

        state: Dict[str, Any] = {
            "runKey": run_key,
            "sessionId": resume_sid or run_key,
            "status": "running",
            "prompt": prompt,
            "model": _extract_id(model),
            "outputText": "",
            "thinking": "",
            "error": "",
            "needConfig": False,
            "sessionLocked": False,
            "baselineMsgCount": baseline_count,
            "startedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
            "finishedAt": 0.0,
        }
        with _RUNS_LOCK:
            _ACTIVE_RUNS[run_key] = state
            if resume_sid:
                _ACTIVE_RUNS[resume_sid] = state

        def _capture_err(st_obj: Dict[str, Any], msg: str):
            txt = str(msg or "").strip()[:600]
            if not txt:
                return
            low = txt.lower()
            if "runs under agent preset" in low or "one-shot runner does not compose" in low:
                txt = (
                    "DSH 桌面端创建的会话使用 standard 预设，DSH 官方 headless CLI 不支持直接续接此类会话"
                    "（仅支持中台新建的 headless 会话续接；如需继续此会话，请点右上角「↗ 打开前端」在 DSH 客户端操作）。"
                )
            elif "active write handle" in low or "already owned" in low:
                st_obj["sessionLocked"] = True
                txt = "DSH 桌面端当前正打开着该会话（独占写锁），无头 CLI 无法同时写入；请在 DSH 桌面端切到其他会话后再试，或使用新建会话继续。"
            elif "account_sign_in_required" in low or "sign in to deepseek" in low:
                txt = "DSH 官方账号未登录或登录已过期，请在 DSH 桌面端登录 DeepSeek 官方账号后重试。"
            elif "credential" in low or "api key" in low or "api_key" in low or "missing_credential" in low:
                st_obj["needConfig"] = True
            st_obj["error"] = txt

        def _worker():
            kw: Dict[str, Any] = {
                "cwd": work_cwd,
                "env": env,
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
            }
            if os.name == "nt":
                kw["creationflags"] = 0x08000000
            proc = None
            stderr_chunks: List[str] = []
            try:
                proc = subprocess.Popen(args, **kw)
                def _drain_stderr():
                    try:
                        if proc and proc.stderr:
                            for eln in proc.stderr:
                                stderr_chunks.append(eln)
                    except Exception:
                        pass
                t_err = threading.Thread(target=_drain_stderr, daemon=True)
                t_err.start()
                try:
                    if proc.stdin:
                        proc.stdin.write(prompt)
                        proc.stdin.close()
                except Exception:
                    pass
                last_txt: List[str] = []
                last_th: List[str] = []
                hit_fatal = False
                for ln in proc.stdout:
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        o = json.loads(ln)
                    except Exception:
                        continue
                    with _RUNS_LOCK:
                        st = _ACTIVE_RUNS.get(run_key)
                        if not st:
                            continue
                        otype = o.get("type")
                        if otype == "session" and (o.get("sessionId") or o.get("id")):
                            real_id = str(o.get("sessionId") or o.get("id"))
                            st["sessionId"] = real_id
                            _ACTIVE_RUNS[real_id] = st
                            if not resume_sid:
                                self._register_session_in_workspace(
                                    real_id,
                                    project_name=project_name,
                                    cwd=work_cwd,
                                    dsh_workspace_id=dsh_workspace_id,
                                )
                        elif otype == "error":
                            _capture_err(st, o.get("message") or o.get("error") or str(o))
                            st["status"] = "error"
                            st["finishedAt"] = time.time()
                            hit_fatal = True
                        elif otype == "thinking" and o.get("text"):
                            last_th.append(str(o["text"]))
                            st["thinking"] = "\n".join(last_th)[-4500:]
                        elif otype == "text" and o.get("text"):
                            last_txt.append(str(o["text"]))
                            st["outputText"] = "\n".join(last_txt)[-5000:]
                        elif otype in ("status", "final"):
                            reason = o.get("reason") or {}
                            if isinstance(reason, dict) and reason.get("kind") == "error":
                                err_obj = reason.get("error") or {}
                                _capture_err(st, err_obj.get("message") if isinstance(err_obj, dict) else err_obj)
                                st["status"] = "error"
                                st["finishedAt"] = time.time()
                            elif otype == "final" and o.get("text") and not st.get("outputText"):
                                st["outputText"] = str(o["text"])[-5000:]
                        elif otype == "assistant/message" and o.get("data", {}).get("message"):
                            for b in o["data"]["message"].get("content") or []:
                                if isinstance(b, dict):
                                    if b.get("type") == "reasoning" and b.get("text"):
                                        last_th.append(str(b["text"]))
                                    elif b.get("type") == "text" and b.get("text"):
                                        last_txt.append(str(b["text"]))
                            st["outputText"] = "\n".join(last_txt)[-5000:]
                            st["thinking"] = "\n".join(last_th)[-4500:]
                    if hit_fatal:
                        break
                if hit_fatal and proc.poll() is None:
                    try:
                        proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                try:
                    rc = proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    rc = -1
                t_err.join(timeout=0.5)
                stderr_txt = "".join(stderr_chunks).strip()
                with _RUNS_LOCK:
                    st = _ACTIVE_RUNS.get(run_key)
                    final_sid = ""
                    if st:
                        final_sid = str(st.get("sessionId") or "")
                        if not st.get("finishedAt"):
                            st["finishedAt"] = time.time()
                        if rc == 0 and not st.get("error"):
                            st["status"] = "completed"
                        else:
                            st["status"] = "error"
                            if not st.get("error"):
                                _capture_err(st, stderr_txt or f"退出码 {rc}")
                if not resume_sid and final_sid.startswith("session-"):
                    self._register_session_in_workspace(
                        final_sid,
                        project_name=project_name,
                        cwd=work_cwd,
                        dsh_workspace_id=dsh_workspace_id,
                    )
            except Exception as e:
                if proc and proc.poll() is None:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                with _RUNS_LOCK:
                    st = _ACTIVE_RUNS.get(run_key)
                    if st:
                        st["finishedAt"] = time.time()
                        st["status"] = "error"
                        _capture_err(st, str(e))
            finally:
                if patch_path and os.path.isfile(patch_path):
                    try:
                        os.remove(patch_path)
                    except OSError:
                        pass

        threading.Thread(target=_worker, daemon=True).start()
        time.sleep(2.8)
        with _RUNS_LOCK:
            cur = dict(_ACTIVE_RUNS.get(run_key) or {})
        if cur.get("status") == "error":
            err_msg = cur.get("error") or "DSH CLI 启动失败"
            if cur.get("needConfig"):
                err_msg = f"DSH Headless 缺少 API 凭据：{err_msg}（请点击顶栏「主 AI：Antigravity」在 DSH Headless 配置区填入对应 API Key）"
            return {
                "ok": False,
                "error": err_msg,
                "needConfig": bool(cur.get("needConfig")),
                "sessionLocked": bool(cur.get("sessionLocked")),
            }
        return {
            "ok": True,
            "sessionId": cur.get("sessionId") or resume_sid or run_key,
            "syncedNative": True,
            "asyncRunning": cur.get("status") == "running",
        }

    def create_session(self, project, title, model, mode, permission, team_enabled, prompt, tags=None, extra_dirs=None) -> Dict[str, Any]:
        rk = f"dsh_{uuid.uuid4().hex[:10]}"
        proj = project or {}
        cwd = str(proj.get("path") or "")
        proj_name = str(proj.get("name") or "")
        dsh_wid = str(proj.get("dshWorkspaceId") or "")
        return self._run_headless_async(
            rk,
            prompt,
            cwd,
            model,
            mode,
            permission,
            resume_sid="",
            extra_dirs=extra_dirs,
            project_name=proj_name,
            dsh_workspace_id=dsh_wid,
        )

    def resume_session(self, session_id, prompt, model="", mode="", permission="", title="", extra_dirs=None) -> Dict[str, Any]:
        rk = f"dsh_res_{uuid.uuid4().hex[:8]}"
        return self._run_headless_async(rk, prompt, "", model, mode, permission, resume_sid=str(session_id or ""), extra_dirs=extra_dirs)

    def poll_status(self, session_id: str) -> Dict[str, Any]:
        sid = str(session_id or "").strip()
        if not sid:
            return {"ok": False, "error": "缺少 sessionId"}

        ws = self._read_workspace()
        is_arch = sid in set(((ws.get("global") or {}).get("archivedSessionIds")) or [])

        with _RUNS_LOCK:
            live = dict(_ACTIVE_RUNS.get(sid)) if sid in _ACTIVE_RUNS else None

        messages: List[Dict[str, Any]] = []
        for _, fsid, fp in self._iter_session_files():
            if fsid == sid:
                messages = self._read_session_messages(fp)
                break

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
                    "harness": "dsh",
                    "sessionId": live.get("sessionId") or sid,
                    "model": live.get("model") or "",
                    "thinking": live.get("thinking") or "",
                    "cotSource": "session.v4.jsonl.zstd reasoning" if live.get("thinking") else "",
                    "text": live.get("outputText") or "",
                    "status": "running",
                    "createdAt": live.get("startedAt") or "",
                })
            elif live.get("status") == "error" and recent_done:
                err_txt = str(live.get("error") or "未知错误")
                if live.get("needConfig"):
                    err_txt = f"缺少 API 凭据：{err_txt}\n\n请点击顶栏「主 AI：Antigravity」在 DSH Headless 配置区填入对应 API Key。"
                messages.append({
                    "role": "assistant",
                    "harness": "dsh",
                    "sessionId": live.get("sessionId") or sid,
                    "model": live.get("model") or "",
                    "text": f"执行失败：{err_txt}",
                    "status": "error",
                    "needConfig": bool(live.get("needConfig")),
                    "createdAt": live.get("startedAt") or "",
                })
            elif live.get("outputText") and not disk_grew:
                messages.append({
                    "role": "assistant",
                    "harness": "dsh",
                    "sessionId": live.get("sessionId") or sid,
                    "model": live.get("model") or "",
                    "thinking": live.get("thinking") or "",
                    "cotSource": "session.v4.jsonl.zstd reasoning" if live.get("thinking") else "",
                    "text": live["outputText"],
                    "status": "completed",
                    "createdAt": live.get("startedAt") or "",
                })
            return {
                "ok": True,
                "sessionId": live.get("sessionId") or sid,
                "runState": "RUN_STATE_RUNNING" if live.get("status") == "running" else "RUN_STATE_IDLE",
                "archived": is_arch,
                "messages": compact_turn_messages(messages, max_turns=120),
                "artifacts": [],
                "cotSource": self.cot_support,
                "source": "dsh-live",
            }

        return {
            "ok": True,
            "sessionId": sid,
            "runState": "RUN_STATE_IDLE",
            "archived": is_arch,
            "messages": compact_turn_messages(messages, max_turns=120),
            "artifacts": [],
            "cotSource": self.cot_support,
            "source": "dsh-zstd",
        }

    def archive_session(self, session_id: str, archived: bool = True) -> Dict[str, Any]:
        sid = str(session_id or "").strip()
        ws_path = self._workspace_json()
        if not os.path.isfile(ws_path):
            return {"ok": True, "syncedNative": False, "archived": bool(archived), "message": "仅中台归档（未找到 DSH workspace.json）"}
        try:
            with _WS_LOCK:
                bak = ws_path + ".hub.bak"
                if not os.path.exists(bak):
                    shutil.copy2(ws_path, bak)
                ws = json.load(open(ws_path, "r", encoding="utf-8-sig"))
                gl = ws.setdefault("global", {})
                arch_list = list(gl.get("archivedSessionIds") or [])
                if archived:
                    if sid not in arch_list:
                        arch_list.append(sid)
                else:
                    arch_list = [x for x in arch_list if x != sid]
                gl["archivedSessionIds"] = arch_list
                tmp = ws_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(ws, f, ensure_ascii=False, indent=2)
                os.replace(tmp, ws_path)
            return {
                "ok": True,
                "syncedNative": True,
                "archived": bool(archived),
                "message": "已双向同步归档至 DSH 客户端 workspace.json" if archived else "已在 DSH 客户端 workspace.json 取消归档",
            }
        except Exception as e:
            return {"ok": False, "syncedNative": False, "archived": bool(archived), "message": f"DSH 归档同步失败：{e}"}
